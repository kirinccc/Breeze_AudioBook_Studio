"""Single-instance Windows launcher for the InkPaper Studio desktop shell."""

from __future__ import annotations

import atexit
import ctypes
import json
import logging
import os
import secrets
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import webview

from app.config import (
    CONFIG_ENV_VAR,
    StudioConfig,
    default_config_path,
    load_config,
)
from app.main import create_app
from desktop import APP_NAME, MUTEX_NAME
from desktop.bridge import DesktopBridge
from desktop.supervisor import BreezeServerSupervisor
from desktop.tray import StudioTray

logger = logging.getLogger("breeze_studio")

DEFAULT_WINDOW_WIDTH = 1360
DEFAULT_WINDOW_HEIGHT = 840
MIN_WINDOW_WIDTH = 1100
MIN_WINDOW_HEIGHT = 700

ERROR_ALREADY_EXISTS = 183


# ---------------------------------------------------------------------------
# Win32 helpers
# ---------------------------------------------------------------------------
def _load_kernel32() -> Any:
    if sys.platform != "win32":
        return None
    try:
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateMutexW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        api.CreateMutexW.restype = wintypes.HANDLE
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        api.CloseHandle.restype = wintypes.BOOL
        api.GetLastError.argtypes = []
        api.GetLastError.restype = wintypes.DWORD
        return api
    except Exception:  # pragma: no cover - exotic Windows environments
        logger.debug("kernel32 unavailable", exc_info=True)
        return None


def _load_user32() -> Any:
    if sys.platform != "win32":
        return None
    try:
        api = ctypes.WinDLL("user32", use_last_error=True)
        api.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        api.FindWindowW.restype = wintypes.HWND
        api.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        api.ShowWindow.restype = wintypes.BOOL
        api.SetForegroundWindow.argtypes = [wintypes.HWND]
        api.SetForegroundWindow.restype = wintypes.BOOL
        return api
    except Exception:  # pragma: no cover - exotic Windows environments
        logger.debug("user32 unavailable", exc_info=True)
        return None


kernel32 = _load_kernel32()
user32 = _load_user32()


def _close_handle(api: Any, handle: Any) -> None:
    if not handle or api is None:
        return
    close = getattr(api, "CloseHandle", None)
    if callable(close):
        try:
            close(handle)
        except Exception:
            pass


def _last_error(api: Any) -> int:
    getter = getattr(api, "GetLastError", None)
    if callable(getter):
        try:
            return int(getter())
        except Exception:
            pass
    try:
        return int(ctypes.get_last_error())
    except Exception:
        return 0


class SingleInstanceGuard:
    """Hold a named Win32 mutex for the lifetime of the studio process."""

    def __init__(self, mutex_name: str = MUTEX_NAME) -> None:
        self._mutex_name = mutex_name
        self._handle: Any = None
        self._lock = threading.Lock()

    def acquire(self) -> bool:
        with self._lock:
            if self._handle is not None:
                return True
            api = kernel32
            if sys.platform != "win32" or api is None:
                return True
            try:
                handle = api.CreateMutexW(None, False, self._mutex_name)
                already_exists = _last_error(api) == ERROR_ALREADY_EXISTS
            except Exception:
                return False
            if already_exists:
                _close_handle(api, handle)
                return False
            if not handle:
                return False
            self._handle = handle
            return True

    def release(self) -> None:
        with self._lock:
            handle = self._handle
            self._handle = None
            if handle is not None:
                _close_handle(kernel32, handle)


def focus_existing_window(title: str = APP_NAME) -> bool:
    """Bring the already-running studio window to the foreground."""
    api = user32
    if sys.platform != "win32" or api is None:
        return False
    try:
        hwnd = api.FindWindowW(None, title)
        if not hwnd:
            return False
        api.ShowWindow(hwnd, 9)
        api.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Window geometry persistence
# ---------------------------------------------------------------------------
def _default_window_state() -> dict[str, int]:
    return {"width": DEFAULT_WINDOW_WIDTH, "height": DEFAULT_WINDOW_HEIGHT}


def _clamp_dimension(
    value: Any, minimum: int, default: int
) -> int:
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def load_window_state(state_path: Path) -> dict[str, int]:
    """Load saved window dimensions, falling back to safe defaults."""
    try:
        raw = json.loads(Path(state_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return _default_window_state()
    if not isinstance(raw, dict):
        return _default_window_state()
    return {
        "width": _clamp_dimension(
            raw.get("width", DEFAULT_WINDOW_WIDTH),
            MIN_WINDOW_WIDTH,
            DEFAULT_WINDOW_WIDTH,
        ),
        "height": _clamp_dimension(
            raw.get("height", DEFAULT_WINDOW_HEIGHT),
            MIN_WINDOW_HEIGHT,
            DEFAULT_WINDOW_HEIGHT,
        ),
    }


def save_window_state(state_path: Path, width: int, height: int) -> None:
    """Persist clamped window dimensions, creating the parent directory."""
    path = Path(state_path)
    payload = {
        "width": _clamp_dimension(width, MIN_WINDOW_WIDTH, DEFAULT_WINDOW_WIDTH),
        "height": _clamp_dimension(
            height, MIN_WINDOW_HEIGHT, DEFAULT_WINDOW_HEIGHT
        ),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


# ---------------------------------------------------------------------------
# Uvicorn on a daemon thread
# ---------------------------------------------------------------------------
class UvicornThreadServer:
    """Run the FastAPI app in uvicorn on a daemon thread."""

    def __init__(
        self,
        app: Any,
        host: str = "127.0.0.1",
        port: int = 8081,
    ) -> None:
        self.app = app
        self.host = host
        self.port = port
        # ``console=False`` PyInstaller builds have no usable stderr stream,
        # and uvicorn's default logging config calls ``sys.stderr.isatty()``.
        # Disabling the log config avoids that fatal AttributeError; the
        # desktop log handler is attached to the uvicorn logger instead.
        uvicorn_kwargs: dict[str, Any] = {}
        if sys.stderr is None or not hasattr(sys.stderr, "isatty"):
            uvicorn_kwargs["log_config"] = None
        self._config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="info",
            access_log=False,
            **uvicorn_kwargs,
        )
        self._server = uvicorn.Server(self._config)
        self._thread: threading.Thread | None = None

    @property
    def config(self) -> uvicorn.Config:
        return self._config

    @property
    def server(self) -> uvicorn.Server:
        return self._server

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._server.run,
            name="studio-uvicorn",
            daemon=True,
        )
        self._thread.start()

    def wait_ready(self, url: str, timeout_sec: float = 10.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        while True:
            try:
                response = httpx.get(url, timeout=1.0, trust_env=False)
                if response.status_code == 200:
                    return True
            except Exception:
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    def stop(self, timeout_sec: float = 5.0) -> None:
        try:
            self._server.should_exit = True
        except Exception:
            pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, float(timeout_sec)))


# ---------------------------------------------------------------------------
# Desktop application
# ---------------------------------------------------------------------------
class DesktopApplication:
    """Wire the web UI, tray, engine supervisor and window lifecycle together."""

    def __init__(
        self,
        config: StudioConfig | None = None,
        config_path: Path | str | None = None,
    ) -> None:
        self.desktop_secret = secrets.token_urlsafe(32)
        self.config = config or load_config()
        self.config_path = (
            Path(config_path)
            if config_path
            else (
                Path(os.environ[CONFIG_ENV_VAR]).expanduser()
                if os.environ.get(CONFIG_ENV_VAR)
                else default_config_path()
            )
        )
        self.supervisor = BreezeServerSupervisor(
            self.config,
            extra_secrets=[self.desktop_secret],
        )
        logger.setLevel(logging.INFO)
        self._log_handler = self.supervisor.studio_log_handler
        for target_logger in (logger, logging.getLogger("uvicorn")):
            if self._log_handler not in target_logger.handlers:
                target_logger.addHandler(self._log_handler)
        self.app = create_app(
            config=self.config,
            start_worker=True,
            desktop_secret=self.desktop_secret,
            supervisor=self.supervisor,
            config_path=self.config_path,
        )
        self.window_state_path = (
            self.config.resolved_data_dir() / "window_state.json"
        )
        self._guard = SingleInstanceGuard()
        self._server: UvicornThreadServer | None = None
        self._window: Any = None
        self._tray: StudioTray | None = None
        self._quitting = False
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False

    # -- engine ---------------------------------------------------------
    def _maybe_start_engine(self) -> None:
        if not (
            self.config.auto_start_engine
            and not self.supervisor.is_remote_mode()
            and self.config.breeze_server_bin
            and self.config.breeze_model_path
        ):
            return
        threading.Thread(
            target=self.supervisor.start,
            kwargs={"wait": False},
            name="studio-engine-start",
            daemon=True,
        ).start()

    def _restart_engine(self) -> None:
        try:
            self.supervisor.restart(wait=False)
        except Exception:
            logger.warning("Failed to restart breeze-server", exc_info=True)

    # -- tray callbacks -------------------------------------------------
    def _show_window(self) -> None:
        window = self._window
        if window is None:
            return
        try:
            window.show()
            restore = getattr(window, "restore", None)
            if callable(restore):
                restore()
        except Exception:
            logger.debug("Failed to show window", exc_info=True)

    def _is_queue_paused(self) -> bool:
        worker = getattr(getattr(self.app, "state", None), "worker", None)
        if worker is None:
            return False
        value = getattr(worker, "is_user_paused", None)
        if value is None:
            value = getattr(worker, "is_paused", False)
        if callable(value):
            try:
                value = value()
            except Exception:
                return False
        return bool(value)

    def _toggle_queue(self) -> None:
        worker = getattr(getattr(self.app, "state", None), "worker", None)
        if worker is None:
            return
        paused = self._is_queue_paused()
        action = getattr(worker, "resume" if paused else "pause", None)
        if callable(action):
            try:
                action()
            except Exception:
                logger.debug("Failed to toggle queue", exc_info=True)

    def _request_quit(self) -> None:
        self._quitting = True
        self.shutdown()

    # -- window lifecycle ----------------------------------------------
    def _on_closing(self, *_args: Any) -> bool:
        window = self._window
        if window is None:
            return True
        try:
            save_window_state(
                self.window_state_path,
                window.width,
                window.height,
            )
        except Exception:
            logger.debug("Failed to save window state", exc_info=True)
        if self.config.minimize_to_tray and not self._quitting:
            try:
                window.hide()
            except Exception:
                logger.debug("Failed to hide window", exc_info=True)
            return False
        return True

    def run(self) -> int:
        if not self._guard.acquire():
            focus_existing_window(APP_NAME)
            return 0
        try:
            state = load_window_state(self.window_state_path)
            self._server = UvicornThreadServer(
                self.app,
                self.config.host,
                self.config.port,
            )
            self._server.start()
            health_url = f"http://127.0.0.1:{self.config.port}/health"
            if not self._server.wait_ready(health_url):
                logger.warning("Studio health endpoint did not become ready")

            self._maybe_start_engine()

            bridge = DesktopBridge(
                self.desktop_secret,
                window_getter=lambda: self._window,
            )
            self._window = webview.create_window(
                APP_NAME,
                url=f"http://127.0.0.1:{self.config.port}/",
                js_api=bridge,
                width=state["width"],
                height=state["height"],
                min_size=(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT),
            )
            self._window.events.closing += self._on_closing

            self._tray = StudioTray(
                on_show=self._show_window,
                on_toggle_queue=self._toggle_queue,
                is_queue_paused=self._is_queue_paused,
                on_restart_engine=self._restart_engine,
                on_quit=self._request_quit,
            )
            self._tray.start()
            atexit.register(self.shutdown)
            webview.start()
            return 0
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        self._quitting = True

        worker = getattr(getattr(self.app, "state", None), "worker", None)
        if worker is not None:
            pause = getattr(worker, "pause", None)
            if callable(pause):
                try:
                    pause()
                except Exception:
                    logger.debug("Failed to pause worker", exc_info=True)

        window = self._window
        self._window = None
        if window is not None:
            destroy = getattr(window, "destroy", None)
            if callable(destroy):
                try:
                    destroy()
                except Exception:
                    logger.debug("Failed to destroy window", exc_info=True)

        server = self._server
        self._server = None
        if server is not None:
            try:
                server.stop()
            except Exception:
                logger.debug("Failed to stop uvicorn", exc_info=True)

        try:
            self.supervisor.close()
        except Exception:
            logger.debug("Failed to close supervisor", exc_info=True)

        tray = self._tray
        self._tray = None
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                logger.debug("Failed to stop tray", exc_info=True)

        try:
            self._guard.release()
        except Exception:
            logger.debug("Failed to release instance guard", exc_info=True)


def main() -> int:
    return DesktopApplication().run()


if __name__ == "__main__":
    sys.exit(main())
