"""Breeze engine process supervisor with Windows Job Object and ring logs.

The desktop shell may either connect to an already running ``breeze-server``
instance or launch one itself.  This module owns that decision, the child
process lifecycle, and the bounded, secret-redacted log buffers exposed to the
UI.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import StudioConfig

logger = logging.getLogger(__name__)

REDACTED = "***"

# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------

_SECRET_KEY_NAMES = (
    "x-studio-token",
    "x-desktop-secret",
    "desktop_secret",
    "authorization",
    "llm_api_key",
    "compat_tts_api_key",
    "studio_token",
    "api_key",
)

# ``key: value`` / ``key=value`` with an optional quoted key.  The value is
# replaced separately for quoted and unquoted forms so the surrounding syntax
# stays intact.
_KEY_PREFIX = (
    r"(?i)(?P<prefix>[\"']?(?:"
    + "|".join(re.escape(name) for name in _SECRET_KEY_NAMES)
    + r")[\"']?\s*[:=]\s*)"
)
_QUOTED_SECRET_RE = re.compile(
    _KEY_PREFIX + r"(?:Bearer\s+)?(?P<quote>[\"'])(?P<value>.*?)(?P=quote)"
)
_UNQUOTED_SECRET_RE = re.compile(
    _KEY_PREFIX + r"(?:Bearer\s+)?(?P<value>[^\s,;\"'}\]]+)"
)
_SK_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")


def _mask_quoted_secret(match: re.Match[str]) -> str:
    quote = match.group("quote")
    return f"{match.group('prefix')}{quote}{REDACTED}{quote}"


def _mask_unquoted_secret(match: re.Match[str]) -> str:
    return f"{match.group('prefix')}{REDACTED}"


def redact_secrets(
    text: str, extra_secrets: Sequence[str] = ()
) -> str:
    """Return *text* with known and caller-supplied secrets masked.

    Caller-supplied secrets shorter than four characters are ignored so that
    ordinary words are not mangled.  Common ``sk-...`` tokens and
    ``key=value`` pairs for the desktop/LLM credentials are always masked.
    """
    if not isinstance(text, str):
        return text

    result = text
    secrets = {
        str(secret)
        for secret in extra_secrets
        if secret and len(str(secret)) >= 4
    }
    # Replace longer secrets first so one secret cannot partially shadow a
    # longer secret that contains it.
    for secret in sorted(secrets, key=len, reverse=True):
        result = result.replace(secret, REDACTED)

    result = _SK_SECRET_RE.sub(REDACTED, result)
    result = _QUOTED_SECRET_RE.sub(_mask_quoted_secret, result)
    result = _UNQUOTED_SECRET_RE.sub(_mask_unquoted_secret, result)
    return result


# ---------------------------------------------------------------------------
# Ring log buffers
# ---------------------------------------------------------------------------


class LogRingBuffer:
    """Thread-safe bounded log buffer with monotonically increasing sequence."""

    MAX_ENTRIES = 2000

    def __init__(
        self,
        secret_provider: Callable[[], Sequence[str]] | None = None,
    ) -> None:
        self._entries: deque[dict[str, Any]] = deque(maxlen=self.MAX_ENTRIES)
        self._lock = threading.Lock()
        self._seq = 0
        self._secret_provider = secret_provider

    def _current_secrets(self) -> list[str]:
        provider = self._secret_provider
        if provider is None:
            return []
        try:
            secrets = provider()
        except Exception:
            # Never log from here: a logging handler may route back into this
            # buffer and recurse.
            return []
        if secrets is None:
            return []
        return [str(secret) for secret in secrets if secret]

    def append(self, message: str, level: str = "INFO") -> dict[str, Any]:
        """Append one redacted entry and return it."""
        redacted = redact_secrets(str(message), self._current_secrets())
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": time.time(),
                "level": str(level),
                "message": redacted,
            }
            self._entries.append(entry)
            return dict(entry)

    def get_since(self, since: int = 0, limit: int = 500) -> dict[str, Any]:
        """Return entries newer than *since*, at most *limit* of them."""
        try:
            since_seq = int(since)
        except (TypeError, ValueError):
            since_seq = 0
        try:
            limit_count = int(limit)
        except (TypeError, ValueError):
            limit_count = 500
        with self._lock:
            entries = [
                dict(entry)
                for entry in self._entries
                if entry["seq"] > since_seq
            ]
            if limit_count >= 0:
                entries = entries[:limit_count]
            next_seq = entries[-1]["seq"] if entries else since_seq
        return {"entries": entries, "next_seq": next_seq}

    def clear(self) -> None:
        """Drop every buffered entry (the sequence counter keeps increasing)."""
        with self._lock:
            self._entries.clear()


class RingBufferHandler(logging.Handler):
    """Logging handler that mirrors formatted records into a ring buffer."""

    def __init__(self, buffer: LogRingBuffer) -> None:
        super().__init__()
        self.buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buffer.append(self.format(record), record.levelname)
        except Exception:  # pragma: no cover - logging must never raise
            self.handleError(record)


# ---------------------------------------------------------------------------
# Windows Job Object
# ---------------------------------------------------------------------------

JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _load_kernel32() -> Any:
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        api.CreateJobObjectW.restype = wintypes.HANDLE
        api.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        api.SetInformationJobObject.restype = wintypes.BOOL
        api.AssignProcessToJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
        ]
        api.AssignProcessToJobObject.restype = wintypes.BOOL
        api.OpenProcess.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_uint32,
        ]
        api.OpenProcess.restype = wintypes.HANDLE
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        api.CloseHandle.restype = wintypes.BOOL
        return api
    except Exception:  # pragma: no cover - exotic/non-Windows environments
        logger.warning("Win32 kernel32 API unavailable", exc_info=True)
        return None


kernel32 = _load_kernel32()


class WindowsJobObject:
    """Kill-on-close Job Object wrapper (safe no-op off Windows)."""

    def __init__(self) -> None:
        self._handle: Any = None
        api = kernel32
        if api is None:
            return
        handle = api.CreateJobObjectW(None, None)
        if not handle:
            return
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        configured = api.SetInformationJobObject(
            handle,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not configured:
            api.CloseHandle(handle)
            return
        self._handle = handle

    @property
    def is_active(self) -> bool:
        return self._handle is not None

    def assign_pid(self, pid: int) -> bool:
        api = kernel32
        if api is None or self._handle is None:
            return False
        try:
            process_handle = api.OpenProcess(
                PROCESS_SET_QUOTA | PROCESS_TERMINATE,
                False,
                int(pid),
            )
        except Exception:
            return False
        if not process_handle:
            return False
        try:
            return bool(
                api.AssignProcessToJobObject(self._handle, process_handle)
            )
        except Exception:
            return False
        finally:
            try:
                api.CloseHandle(process_handle)
            except Exception:  # pragma: no cover - best effort cleanup
                logger.debug("CloseHandle(process) failed", exc_info=True)

    def assign_process(self, proc: Any) -> bool:
        pid = getattr(proc, "pid", None)
        if pid is None:
            return False
        try:
            return self.assign_pid(int(pid))
        except (TypeError, ValueError):
            return False

    def close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        api = kernel32
        if api is None:
            return
        try:
            api.CloseHandle(handle)
        except Exception:  # pragma: no cover - best effort cleanup
            logger.debug("CloseHandle(job) failed", exc_info=True)


# ---------------------------------------------------------------------------
# Supervisor
# ---------------------------------------------------------------------------

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_WARMUP_EXIT_TEMPLATE = "breeze-server exited during warmup (exit code {code})"
_LATE_EXIT_TEMPLATE = "breeze-server exited unexpectedly (exit code {code})"


class BreezeServerSupervisor:
    """Own the optional ``breeze-server`` child process and its logs."""

    def __init__(
        self,
        config: StudioConfig,
        *,
        extra_secrets: Sequence[str] = (),
        warmup_timeout_sec: float = 300.0,
        poll_interval_sec: float = 1.0,
        probe_timeout_sec: float = 1.5,
        popen_factory: Callable[..., Any] | None = None,
        health_prober: Callable[[str, float], tuple[bool, str]] | None = None,
        port_checker: Callable[[str, int, float], bool] | None = None,
        job_object_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.config = config
        self._extra_secrets = tuple(extra_secrets)
        self.warmup_timeout_sec = float(warmup_timeout_sec)
        self.poll_interval_sec = float(poll_interval_sec)
        self.probe_timeout_sec = float(probe_timeout_sec)
        self._popen_factory = popen_factory
        self._health_prober = health_prober
        self._port_checker = port_checker
        self._job_object_factory = job_object_factory

        self.engine_logs = LogRingBuffer(secret_provider=self._current_secrets)
        self.studio_logs = LogRingBuffer(secret_provider=self._current_secrets)
        self.studio_log_handler = RingBufferHandler(self.studio_logs)

        self.state = "stopped"
        self.proc: Any = None
        self._job_object: Any = None
        self.started_at: float | None = None
        self.last_error = ""
        self.needs_restart_for_voices = False

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._warmup_event = threading.Event()
        self._threads: list[threading.Thread] = []

    # -- configuration --------------------------------------------------
    def _current_secrets(self) -> list[str]:
        values = [
            self.config.studio_token,
            self.config.llm_api_key,
            self.config.compat_tts_api_key,
            *self._extra_secrets,
        ]
        return [
            value
            for value in values
            if isinstance(value, str) and value
        ]

    def is_remote_mode(self) -> bool:
        """True when the engine is not the locally managed C++ process."""
        if self.config.tts_provider != "breeze-cpp":
            return True
        parsed = urlparse(self.config.breeze_server_url)
        return parsed.hostname not in _LOCAL_HOSTS

    def update_config(
        self,
        config: StudioConfig,
        extra_secrets: Sequence[str] = (),
    ) -> None:
        with self._lock:
            self.config = config
            self._extra_secrets = tuple(extra_secrets)
            if self.state == "stopped" and self.is_remote_mode():
                self.state = "remote"

    def _server_host_port(self) -> tuple[str, int]:
        parsed = urlparse(self.config.breeze_server_url)
        host = parsed.hostname or "127.0.0.1"
        if parsed.port is not None:
            port = parsed.port
        elif parsed.scheme == "https":
            port = 443
        else:
            port = 8080
        return host, port

    def build_command(self) -> list[str]:
        host, port = self._server_host_port()
        try:
            parallel_slots = max(1, int(self.config.tts_parallel_slots or 1))
        except (TypeError, ValueError):
            parallel_slots = 1
        return [
            str(self.config.breeze_server_bin),
            str(self.config.breeze_model_path),
            "--host",
            host,
            "--port",
            str(port),
            "--ws-port",
            str(self.config.breeze_ws_port),
            "--voices-dir",
            str(self.config.resolved_voices_dir()),
            "--parallel",
            str(parallel_slots),
        ]

    def build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["BREEZE_TE_EMBED_CPU"] = "1"
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
        return env

    # -- health / port probes ------------------------------------------
    def _health_url(self) -> str:
        return f"{self.config.breeze_server_url.rstrip('/')}/health"

    @staticmethod
    def _default_health_prober(url: str, timeout: float) -> tuple[bool, str]:
        try:
            response = httpx.get(url, timeout=timeout, trust_env=False)
        except Exception as exc:
            return False, str(exc)
        if response.status_code == 200:
            return True, ""
        return False, f"HTTP {response.status_code}"

    def _probe_health(self) -> tuple[bool, str]:
        prober = self._health_prober or self._default_health_prober
        try:
            result = prober(self._health_url(), self.probe_timeout_sec)
        except Exception as exc:
            return False, str(exc)
        if isinstance(result, tuple) and result:
            healthy = bool(result[0])
            detail = (
                str(result[1])
                if len(result) > 1 and result[1] is not None
                else ""
            )
            return healthy, detail
        return bool(result), ""

    @staticmethod
    def _default_port_checker(host: str, port: int, timeout: float) -> bool:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def _port_in_use(self) -> bool:
        host, port = self._server_host_port()
        checker = self._port_checker or self._default_port_checker
        try:
            return bool(checker(host, port, 0.5))
        except Exception:
            return False

    # -- process helpers ------------------------------------------------
    @staticmethod
    def _is_alive(proc: Any) -> bool:
        if proc is None:
            return False
        poll = getattr(proc, "poll", None)
        if poll is None:
            return True
        try:
            return poll() is None
        except Exception:
            return True

    @staticmethod
    def _poll_code(proc: Any) -> int | None:
        poll = getattr(proc, "poll", None)
        if poll is None:
            return None
        try:
            return poll()
        except Exception:
            return None

    @staticmethod
    def _terminate_process(proc: Any) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=5.0)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5.0)
        except Exception:
            pass

    def _pump_output(self, proc: Any) -> None:
        stream = getattr(proc, "stdout", None)
        if stream is None:
            return
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                if isinstance(line, bytes):
                    line = line.decode("utf-8", "replace")
                if not isinstance(line, str):
                    break
                message = line.rstrip("\r\n")
                if message:
                    self.engine_logs.append(message)
        except Exception:  # pragma: no cover - reader is best effort
            logger.debug("Engine stdout reader stopped", exc_info=True)
        finally:
            try:
                stream.close()
            except Exception:
                pass

    # -- state transitions ----------------------------------------------
    def _fail(self, message: str) -> None:
        with self._lock:
            self.state = "error"
            self.last_error = message
        self._warmup_event.set()
        self.studio_logs.append(message, "ERROR")

    def _handle_warmup_timeout(self, proc: Any) -> None:
        message = "breeze-server warmup timed out"
        with self._lock:
            if self._stop_event.is_set():
                return
            self.state = "error"
            self.last_error = message
            job = self._job_object
            self._job_object = None
        self._warmup_event.set()
        self.studio_logs.append(message, "ERROR")
        try:
            proc.terminate()
        except Exception:
            pass
        if job is not None:
            try:
                job.close()
            except Exception:  # pragma: no cover - best effort cleanup
                logger.debug("Job object close failed", exc_info=True)

    def _monitor_process(self, proc: Any) -> None:
        deadline = time.monotonic() + self.warmup_timeout_sec
        ready = False
        while not self._stop_event.is_set():
            code = self._poll_code(proc)
            if code is not None:
                if not self._stop_event.is_set():
                    template = _LATE_EXIT_TEMPLATE if ready else _WARMUP_EXIT_TEMPLATE
                    self._fail(template.format(code=code))
                return

            if not ready:
                healthy, _detail = self._probe_health()
                if self._stop_event.is_set():
                    return
                if healthy:
                    with self._lock:
                        if self._stop_event.is_set():
                            return
                        self.state = "ready"
                        self.last_error = ""
                    self._warmup_event.set()
                    self.engine_logs.append("breeze-server health check passed")
                    ready = True
                elif time.monotonic() >= deadline:
                    self._handle_warmup_timeout(proc)
                    return

            if self._stop_event.wait(self.poll_interval_sec):
                return

    def _start_locked(self) -> None:
        if self.is_remote_mode():
            self.state = "remote"
            self.last_error = ""
            self._warmup_event.set()
            return

        proc = self.proc
        if self.state in {"starting", "ready"} and self._is_alive(proc):
            if self.state == "ready":
                self._warmup_event.set()
            return

        healthy, _detail = self._probe_health()
        if healthy:
            self.state = "external"
            self.started_at = time.monotonic()
            self.last_error = ""
            self._warmup_event.set()
            self.studio_logs.append(
                f"Reusing running breeze-server at {self.config.breeze_server_url}"
            )
            return

        host, port = self._server_host_port()
        if self._port_in_use():
            self.state = "error"
            self.last_error = (
                f"Port {port} is occupied by a non-breeze-server process"
            )
            self._warmup_event.set()
            self.studio_logs.append(self.last_error, "ERROR")
            return

        bin_value = str(self.config.breeze_server_bin or "")
        model_value = str(self.config.breeze_model_path or "")
        if not bin_value.strip() or not model_value.strip():
            self.state = "stopped"
            self.last_error = (
                "breeze_server_bin or breeze_model_path is not configured"
            )
            self._warmup_event.set()
            self.studio_logs.append(self.last_error, "ERROR")
            return

        for path_value in (bin_value, model_value):
            if not Path(path_value).is_file():
                self.state = "error"
                self.last_error = f"File not found: {path_value}"
                self._warmup_event.set()
                self.studio_logs.append(self.last_error, "ERROR")
                return

        command = self.build_command()
        popen = self._popen_factory or subprocess.Popen
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": self.build_env(),
            "cwd": str(Path(bin_value).parent),
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
        try:
            proc = popen(command, **popen_kwargs)
        except Exception as exc:
            self.state = "error"
            self.last_error = str(exc)
            self._warmup_event.set()
            self.studio_logs.append(
                f"Failed to launch breeze-server: {exc}", "ERROR"
            )
            return

        try:
            job = (self._job_object_factory or WindowsJobObject)()
            self._job_object = job
            job.assign_process(proc)
        except Exception:  # pragma: no cover - assignment is best effort
            logger.warning("Could not assign engine to Job Object", exc_info=True)

        self.proc = proc
        self.state = "starting"
        self.needs_restart_for_voices = False
        self.started_at = time.monotonic()
        self.last_error = ""
        self._stop_event.clear()
        self._warmup_event.clear()
        self.engine_logs.append(
            "Launching breeze-server: " + " ".join(command)
        )

        reader = threading.Thread(
            target=self._pump_output,
            args=(proc,),
            name="breeze-server-stdout",
            daemon=True,
        )
        monitor = threading.Thread(
            target=self._monitor_process,
            args=(proc,),
            name="breeze-server-monitor",
            daemon=True,
        )
        self._threads = [reader, monitor]
        reader.start()
        monitor.start()

    def _warmup_wait_timeout(self) -> float:
        return max(
            1.0,
            self.warmup_timeout_sec
            + self.poll_interval_sec
            + self.probe_timeout_sec
            + 1.0,
        )

    # -- public lifecycle -----------------------------------------------
    def start(self, wait: bool = False) -> dict[str, Any]:
        with self._lock:
            self._start_locked()
        if wait:
            self._warmup_event.wait(timeout=self._warmup_wait_timeout())
        return self.status()

    def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        with self._lock:
            proc = self.proc
            job = self._job_object
        if proc is not None:
            self._terminate_process(proc)
        if job is not None:
            try:
                job.close()
            except Exception:  # pragma: no cover - best effort cleanup
                logger.debug("Job object close failed", exc_info=True)
        with self._lock:
            self.proc = None
            self._job_object = None
            self.started_at = None
            self.state = "remote" if self.is_remote_mode() else "stopped"
        self._warmup_event.set()
        return self.status()

    def restart(self, wait: bool = False) -> dict[str, Any]:
        self.stop()
        return self.start(wait=wait)

    def mark_voices_changed(self) -> None:
        with self._lock:
            self.needs_restart_for_voices = True

    def status(self) -> dict[str, Any]:
        with self._lock:
            proc = self.proc
            alive = self._is_alive(proc)
            started_at = self.started_at
            try:
                parallel_slots = max(
                    1, int(self.config.tts_parallel_slots or 1)
                )
            except (TypeError, ValueError):
                parallel_slots = 1
            return {
                "state": self.state,
                "pid": getattr(proc, "pid", None) if proc is not None else None,
                "parallel_slots": parallel_slots,
                "uptime_sec": (
                    max(0.0, time.monotonic() - started_at)
                    if started_at is not None
                    else 0.0
                ),
                "needs_restart_for_voices": bool(
                    self.needs_restart_for_voices
                ),
                "last_error": self.last_error,
                "breeze_server_url": self.config.breeze_server_url,
                "auto_start_engine": bool(self.config.auto_start_engine),
                "managed": bool(alive),
            }

    def get_logs(
        self,
        channel: str = "engine",
        since: int = 0,
        limit: int = 500,
    ) -> dict[str, Any]:
        buffer = self.studio_logs if channel == "studio" else self.engine_logs
        return buffer.get_since(since=since, limit=limit)

    def clear_logs(self, channel: str = "engine") -> None:
        buffer = self.studio_logs if channel == "studio" else self.engine_logs
        buffer.clear()

    def close(self) -> None:
        self.stop()


__all__ = [
    "BreezeServerSupervisor",
    "IO_COUNTERS",
    "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
    "JOBOBJECT_BASIC_LIMIT_INFORMATION",
    "JOBOBJECT_EXTENDED_LIMIT_INFORMATION",
    "JobObjectExtendedLimitInformation",
    "LogRingBuffer",
    "PROCESS_SET_QUOTA",
    "PROCESS_TERMINATE",
    "REDACTED",
    "RingBufferHandler",
    "WindowsJobObject",
    "redact_secrets",
]
