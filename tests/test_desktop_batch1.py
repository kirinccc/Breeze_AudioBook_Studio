"""Unit tests for the Batch 1 desktop shell and process supervision modules.

The tests are intentionally hermetic: no real registry writes, no real GUI
windows, and no real ``breeze-server`` executable launches.  The only real
subprocesses are the lightweight ``time.sleep`` child used to exercise the
Windows Job Object and the short-lived uvicorn server used for HTTP checks.
"""

from __future__ import annotations

import io
import json
import logging
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from PIL import Image

from app.config import StudioConfig
from app.main import create_app
from desktop import autostart as autostart_module
from desktop import bridge as bridge_module
from desktop import launcher as launcher_module
from desktop import tray as tray_module
from desktop.autostart import build_launch_command, get_autostart, set_autostart
from desktop.bridge import DesktopBridge
from desktop.launcher import (
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    SingleInstanceGuard,
    UvicornThreadServer,
    load_window_state,
    save_window_state,
)
from desktop.supervisor import (
    REDACTED,
    BreezeServerSupervisor,
    LogRingBuffer,
    RingBufferHandler,
    WindowsJobObject,
    redact_secrets,
)
from desktop.tray import StudioTray, create_tray_icon_image


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.01) -> bool:
    """Poll *predicate* until it is truthy or *timeout* expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _write_engine_files(tmp_path: Path) -> tuple[str, str]:
    """Create stand-in engine/model files so path checks pass."""
    engine = tmp_path / "breeze-server.exe"
    model = tmp_path / "breeze-model.bin"
    engine.write_bytes(b"fake engine")
    model.write_bytes(b"fake model")
    return str(engine), str(model)


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakeProcess:
    """Minimal ``subprocess.Popen`` stand-in for supervisor tests."""

    def __init__(self, stdout_text: str = "", returncode: int | None = None) -> None:
        self.pid = 424242
        self.stdout = io.StringIO(stdout_text)
        self.returncode = returncode
        self.terminated = False
        self.killed = False
        self.wait_timeouts: list[float | None] = []

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int | None:
        self.wait_timeouts.append(timeout)
        return self.returncode


class _FakeJobObject:
    def __init__(self) -> None:
        self.assigned: list[object] = []
        self.closed = False

    def assign_process(self, proc: object) -> bool:
        self.assigned.append(proc)
        return True

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 1. Config & app hooks
# ---------------------------------------------------------------------------


def test_studio_config_desktop_fields_are_parsed() -> None:
    cfg = StudioConfig.from_mapping(
        {
            "breeze_server_bin": r"C:\Breeze\breeze-server.exe",
            "breeze_model_path": r"C:\Models\breeze-model.bin",
            "breeze_ws_port": "9091",
            "auto_start_engine": "false",
            "minimize_to_tray": 0,
            "theme": "ink-night",
        }
    )

    assert cfg.breeze_server_bin == r"C:\Breeze\breeze-server.exe"
    assert cfg.breeze_model_path == r"C:\Models\breeze-model.bin"
    assert cfg.breeze_ws_port == 9091
    assert cfg.auto_start_engine is False
    assert cfg.minimize_to_tray is False
    assert cfg.theme == "ink-night"


def test_studio_config_desktop_defaults_and_clamping() -> None:
    defaults = StudioConfig.from_mapping({})
    assert defaults.breeze_ws_port == 8090
    assert defaults.theme == "system"
    assert defaults.auto_start_engine is True
    assert defaults.minimize_to_tray is True

    invalid = StudioConfig.from_mapping(
        {"breeze_ws_port": "not-a-port", "theme": "neon", "auto_start_engine": "yes"}
    )
    assert invalid.breeze_ws_port == 8090
    assert invalid.theme == "system"
    assert invalid.auto_start_engine is True

    low = StudioConfig.from_mapping({"breeze_ws_port": 0})
    high = StudioConfig.from_mapping({"breeze_ws_port": 70000})
    assert low.breeze_ws_port == 1
    assert high.breeze_ws_port == 65535

    for valid_theme in ("paper", "ink-night", "system", "PAPER"):
        assert StudioConfig.from_mapping({"theme": valid_theme}).theme == (
            "paper" if valid_theme == "PAPER" else valid_theme
        )


def test_create_app_stores_desktop_hooks(tmp_path: Path) -> None:
    cfg = StudioConfig(
        voices_dir=str(tmp_path / "voices"),
        seed_wavs_dir=str(tmp_path / "seed_wavs"),
        data_dir=str(tmp_path / "data"),
    )
    dummy_supervisor = object()

    app = create_app(
        config=cfg,
        provider=object(),
        start_worker=False,
        desktop_secret="sec",
        supervisor=dummy_supervisor,
    )

    assert app.state.desktop_secret == "sec"
    assert app.state.supervisor is dummy_supervisor


# ---------------------------------------------------------------------------
# 2. Windows Job Object
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform != "win32", reason="Windows Job Objects only exist on Windows"
)
def test_windows_job_object_kills_child_on_close() -> None:
    job = WindowsJobObject()
    if not job.is_active:
        pytest.skip("Windows Job Object is unavailable in this environment")

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert proc.poll() is None, "child should be running after spawn"
        assert job.assign_process(proc) is True
        assert proc.poll() is None, "child should still be running after assignment"

        job.close()

        # ``wait`` raises TimeoutExpired if the Job Object does not kill it.
        assert proc.wait(timeout=5) is not None
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        job.close()


# ---------------------------------------------------------------------------
# 3. Secret redaction and the log ring buffer
# ---------------------------------------------------------------------------


def test_redact_secrets_masks_explicit_and_pattern_secrets() -> None:
    text = (
        'llm_api_key="abcdef123456" '
        "Authorization: Bearer tok-value-1234 "
        "token=sk-abcdefgh12345678 "
        "and the explicit topsecretvalue"
    )

    result = redact_secrets(text, ["topsecretvalue"])

    assert 'llm_api_key="***"' in result
    assert "Authorization: ***" in result
    assert "sk-abcdefgh12345678" not in result
    assert "topsecretvalue" not in result
    assert result.count(REDACTED) >= 4


def test_redact_secrets_ignores_short_explicit_secrets() -> None:
    assert redact_secrets("an abc word", ["abc"]) == "an abc word"


def test_log_ring_buffer_increments_and_slices() -> None:
    ring = LogRingBuffer()
    first = ring.append("one", "INFO")
    second = ring.append("two", "WARNING")

    assert first["seq"] == 1
    assert second["seq"] == 2

    page = ring.get_since(0)
    assert [entry["seq"] for entry in page["entries"]] == [1, 2]
    assert page["next_seq"] == 2

    incremental = ring.get_since(1)
    assert [entry["seq"] for entry in incremental["entries"]] == [2]
    assert incremental["next_seq"] == 2

    assert ring.get_since(2)["entries"] == []
    assert ring.get_since(2)["next_seq"] == 2


def test_log_ring_buffer_wraps_and_clear_keeps_sequence_monotonic() -> None:
    ring = LogRingBuffer()
    for index in range(2005):
        ring.append(f"line {index}")

    wrapped = ring.get_since(0, limit=5000)["entries"]
    assert len(wrapped) == ring.MAX_ENTRIES == 2000
    assert wrapped[0]["seq"] == 6
    assert wrapped[-1]["seq"] == 2005
    assert wrapped[-1]["message"] == "line 2004"

    tail = ring.get_since(2000)
    assert [entry["seq"] for entry in tail["entries"]] == [
        2001,
        2002,
        2003,
        2004,
        2005,
    ]
    assert tail["next_seq"] == 2005

    ring.clear()
    assert ring.get_since(0)["entries"] == []

    after_clear = ring.append("after clear")
    assert after_clear["seq"] == 2006
    assert ring.get_since(2005)["entries"][0]["seq"] == 2006


def test_ring_buffer_handler_captures_and_redacts() -> None:
    ring = LogRingBuffer(secret_provider=lambda: ["supersecret"])
    handler = RingBufferHandler(ring)
    handler.setFormatter(logging.Formatter("%(levelname)s:%(message)s"))
    test_logger = logging.getLogger(f"test_desktop_batch1.{uuid.uuid4().hex}")
    test_logger.setLevel(logging.DEBUG)
    test_logger.propagate = False
    test_logger.addHandler(handler)
    try:
        test_logger.info("hello supersecret")
        test_logger.warning("token=sk-abcdefgh12345678")
    finally:
        test_logger.removeHandler(handler)

    entries = ring.get_since(0)["entries"]
    assert [entry["level"] for entry in entries] == ["INFO", "WARNING"]
    assert entries[0]["message"] == "INFO:hello ***"
    assert "sk-abcdefgh12345678" not in entries[1]["message"]
    assert entries[1]["message"].startswith("WARNING:")


# ---------------------------------------------------------------------------
# 4. BreezeServerSupervisor state machine
# ---------------------------------------------------------------------------


def _local_config(tmp_path: Path, **overrides: object) -> StudioConfig:
    engine, model = _write_engine_files(tmp_path)
    values: dict[str, object] = {
        "breeze_server_bin": engine,
        "breeze_model_path": model,
        "breeze_server_url": "http://127.0.0.1:8080",
        "breeze_ws_port": 8090,
        "voices_dir": str(tmp_path / "voices"),
    }
    values.update(overrides)
    return StudioConfig(**values)  # type: ignore[arg-type]


def test_supervisor_build_env_forces_local_flags() -> None:
    sup = BreezeServerSupervisor(StudioConfig())
    env = sup.build_env()

    assert env["BREEZE_TE_EMBED_CPU"] == "1"
    assert "127.0.0.1" in env["NO_PROXY"]
    assert "localhost" in env["NO_PROXY"]
    assert env["no_proxy"] == env["NO_PROXY"]


def test_supervisor_build_command_includes_expected_flags(tmp_path: Path) -> None:
    cfg = _local_config(
        tmp_path,
        breeze_server_url="http://127.0.0.1:8123",
        breeze_ws_port=9099,
        tts_parallel_slots=3,
    )
    sup = BreezeServerSupervisor(cfg)

    command = sup.build_command()

    assert command == [
        cfg.breeze_server_bin,
        cfg.breeze_model_path,
        "--host",
        "127.0.0.1",
        "--port",
        "8123",
        "--ws-port",
        "9099",
        "--voices-dir",
        str(cfg.resolved_voices_dir()),
        "--parallel",
        "3",
    ]
    for flag in ("--host", "--port", "--ws-port", "--voices-dir", "--parallel"):
        assert flag in command


@pytest.mark.parametrize(
    "overrides",
    [
        {"tts_provider": "openai-compat"},
        {"breeze_server_url": "http://10.20.30.40:8080"},
    ],
)
def test_supervisor_remote_mode_detection(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    cfg = _local_config(tmp_path, **overrides)

    def forbidden_popen(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("remote mode must not spawn a subprocess")

    sup = BreezeServerSupervisor(cfg, popen_factory=forbidden_popen)
    status = sup.start(wait=True)

    assert status["state"] == "remote"
    assert sup.is_remote_mode() is True


def test_supervisor_reuses_external_server(tmp_path: Path) -> None:
    cfg = _local_config(tmp_path)

    def forbidden_popen(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("external server must not spawn a subprocess")

    sup = BreezeServerSupervisor(
        cfg,
        popen_factory=forbidden_popen,
        health_prober=lambda _url, _timeout: (True, ""),
    )

    status = sup.start(wait=True)

    assert status["state"] == "external"
    assert sup.proc is None


def test_supervisor_reports_port_conflict_without_spawning(tmp_path: Path) -> None:
    cfg = _local_config(tmp_path)

    def forbidden_popen(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("port conflict must not spawn a subprocess")

    sup = BreezeServerSupervisor(
        cfg,
        popen_factory=forbidden_popen,
        health_prober=lambda _url, _timeout: (False, "connection refused"),
        port_checker=lambda _host, _port, _timeout: True,
    )

    status = sup.start(wait=True)

    assert status["state"] == "error"
    assert "Port 8080" in status["last_error"]
    assert sup.proc is None


def test_supervisor_missing_config_paths_stops_with_error(tmp_path: Path) -> None:
    cfg = _local_config(tmp_path, breeze_server_bin="", breeze_model_path="")
    sup = BreezeServerSupervisor(
        cfg,
        health_prober=lambda _url, _timeout: (False, "refused"),
        port_checker=lambda _host, _port, _timeout: False,
    )

    status = sup.start(wait=True)

    assert status["state"] == "stopped"
    assert "breeze_server_bin" in status["last_error"]
    assert "breeze_model_path" in status["last_error"]


def test_supervisor_happy_path_warmup_and_stop(tmp_path: Path) -> None:
    cfg = _local_config(tmp_path)
    job = _FakeJobObject()
    proc = _FakeProcess(stdout_text="engine booting\nlistening on 8080\n")
    popen_calls: list[tuple[list[str], dict[str, object]]] = []
    health_calls = 0

    def popen_factory(command: list[str], **kwargs: object) -> _FakeProcess:
        popen_calls.append((command, kwargs))
        return proc

    def health_prober(_url: str, _timeout: float) -> tuple[bool, str]:
        nonlocal health_calls
        health_calls += 1
        if health_calls <= 2:
            return False, "still warming up"
        return True, ""

    sup = BreezeServerSupervisor(
        cfg,
        warmup_timeout_sec=2.0,
        poll_interval_sec=0.02,
        probe_timeout_sec=0.1,
        popen_factory=popen_factory,
        health_prober=health_prober,
        port_checker=lambda _host, _port, _timeout: False,
        job_object_factory=lambda: job,
    )

    try:
        starting = sup.start(wait=False)
        assert starting["state"] == "starting"

        assert _wait_until(lambda: sup.state == "ready")
        status = sup.status()
        assert status["state"] == "ready"
        assert len(popen_calls) == 1
        assert popen_calls[0][0][0] == cfg.breeze_server_bin
        assert job.assigned == [proc]
        assert health_calls >= 3

        assert _wait_until(
            lambda: {"engine booting", "listening on 8080"}.issubset(
                {
                    entry["message"]
                    for entry in sup.get_logs("engine", 0, 100)["entries"]
                }
            )
        ), "supervisor should capture child stdout"

        sup.mark_voices_changed()
        assert sup.status()["needs_restart_for_voices"] is True

        stopped = sup.stop()
        assert stopped["state"] == "stopped"
        assert proc.terminated is True
        assert job.closed is True
        assert sup.proc is None
    finally:
        sup.stop()


def test_supervisor_premature_crash_during_warmup(tmp_path: Path) -> None:
    cfg = _local_config(tmp_path)
    job = _FakeJobObject()
    proc = _FakeProcess(returncode=1)

    sup = BreezeServerSupervisor(
        cfg,
        warmup_timeout_sec=2.0,
        poll_interval_sec=0.02,
        probe_timeout_sec=0.1,
        popen_factory=lambda *_args, **_kwargs: proc,
        health_prober=lambda _url, _timeout: (False, "refused"),
        port_checker=lambda _host, _port, _timeout: False,
        job_object_factory=lambda: job,
    )

    try:
        sup.start(wait=True)
        assert _wait_until(lambda: sup.state == "error")
        assert "exited during warmup" in sup.last_error
        assert "exit code 1" in sup.last_error
    finally:
        sup.stop()


# ---------------------------------------------------------------------------
# 5. desktop/autostart.py
# ---------------------------------------------------------------------------


class _FakeRegistryKey:
    def __init__(self, backend: "_FakeRegistry", path: str) -> None:
        self.backend = backend
        self.path = path

    def __enter__(self) -> "_FakeRegistryKey":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


class _FakeRegistry:
    """In-memory stand-in for the subset of ``winreg`` that autostart uses."""

    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 0x20019
    KEY_SET_VALUE = 0x0002
    REG_SZ = 1

    def __init__(self) -> None:
        self.keys: set[str] = set()
        self.values: dict[tuple[str, str], str] = {}

    def OpenKey(
        self,
        _root: object,
        path: str,
        _reserved: int = 0,
        _access: int = 0,
    ) -> _FakeRegistryKey:
        if path not in self.keys:
            raise FileNotFoundError(path)
        return _FakeRegistryKey(self, path)

    def CreateKeyEx(
        self,
        _root: object,
        path: str,
        _reserved: int = 0,
        _access: int = 0,
    ) -> _FakeRegistryKey:
        self.keys.add(path)
        return _FakeRegistryKey(self, path)

    def QueryValueEx(self, key: _FakeRegistryKey, name: str) -> tuple[str, int]:
        try:
            value = self.values[(key.path, name)]
        except KeyError as exc:
            raise FileNotFoundError(name) from exc
        return value, self.REG_SZ

    def SetValueEx(
        self,
        key: _FakeRegistryKey,
        name: str,
        _reserved: int,
        _value_type: int,
        value: str,
    ) -> None:
        self.values[(key.path, name)] = value

    def DeleteValue(self, key: _FakeRegistryKey, name: str) -> None:
        try:
            del self.values[(key.path, name)]
        except KeyError as exc:
            raise FileNotFoundError(name) from exc


def test_build_launch_command_frozen_and_dev_modes() -> None:
    frozen = r"C:\App\InkPaperStudio.exe"
    assert build_launch_command(frozen, frozen=True) == f'"{frozen}"'

    dev = build_launch_command(sys.executable, frozen=False)
    expected_python = Path(sys.executable)
    pythonw = expected_python.with_name("pythonw.exe")
    if pythonw.is_file():
        expected_python = pythonw
    assert dev == f'"{expected_python}" -m desktop.launcher'
    assert "desktop.launcher" in dev


def test_autostart_enable_disable_with_fake_registry() -> None:
    backend = _FakeRegistry()

    assert get_autostart(reg_backend=backend) is False

    assert set_autostart(True, reg_backend=backend) is True
    assert get_autostart(reg_backend=backend) is True
    stored = backend.values[
        (autostart_module.RUN_KEY_PATH, autostart_module.APP_VALUE_NAME)
    ]
    assert "desktop.launcher" in stored

    assert set_autostart(False, reg_backend=backend) is False
    assert get_autostart(reg_backend=backend) is False
    assert (
        autostart_module.RUN_KEY_PATH,
        autostart_module.APP_VALUE_NAME,
    ) not in backend.values


def test_autostart_explicit_command_round_trip() -> None:
    backend = _FakeRegistry()
    command = r'"C:\App\InkPaperStudio.exe"'

    assert set_autostart(True, command=command, reg_backend=backend) is True
    assert (
        backend.values[(autostart_module.RUN_KEY_PATH, autostart_module.APP_VALUE_NAME)]
        == command
    )


# ---------------------------------------------------------------------------
# 6. desktop/bridge.py
# ---------------------------------------------------------------------------


class _FakeWindow:
    def __init__(self, result: object) -> None:
        self.result = result
        self.calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def create_file_dialog(self, *args: object, **kwargs: object) -> object:
        self.calls.append((args, kwargs))
        return self.result


def test_bridge_returns_desktop_secret() -> None:
    bridge = DesktopBridge("exact-secret-value")
    assert bridge.get_desktop_secret() == "exact-secret-value"


def test_bridge_pick_file_delegates_to_window() -> None:
    window = _FakeWindow([r"C:\tmp\book.txt"])
    bridge = DesktopBridge("secret", window_getter=lambda: window)

    assert bridge.pick_file(file_types=["Text", "*.txt"]) == r"C:\tmp\book.txt"
    assert len(window.calls) == 1
    _args, kwargs = window.calls[0]
    assert kwargs["allow_multiple"] is False
    assert kwargs["file_types"] == ("Text", "*.txt")


def test_bridge_pick_directory_delegates_and_handles_cancel() -> None:
    window = _FakeWindow([r"C:\tmp\books"])
    bridge = DesktopBridge("secret", window_getter=lambda: window)
    assert bridge.pick_directory() == r"C:\tmp\books"
    assert window.calls[0][1]["allow_multiple"] is False

    assert DesktopBridge(
        "secret", window_getter=lambda: _FakeWindow(None)
    ).pick_file() is None
    assert DesktopBridge(
        "secret", window_getter=lambda: _FakeWindow([])
    ).pick_directory() is None
    assert DesktopBridge("secret").pick_file() is None


def test_bridge_open_in_explorer_missing_path_returns_false(tmp_path: Path) -> None:
    bridge = DesktopBridge("secret")
    assert bridge.open_in_explorer(str(tmp_path / "does-not-exist")) is False


# ---------------------------------------------------------------------------
# 7. desktop/tray.py
# ---------------------------------------------------------------------------


def test_create_tray_icon_image_is_valid_64x64() -> None:
    image = create_tray_icon_image()

    assert isinstance(image, Image.Image)
    assert image.size == (64, 64)
    assert image.mode == "RGB"
    assert image.getbbox() is not None


def test_studio_tray_wires_menu_callbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    created_icons: list[object] = []

    class _FakeIcon:
        def __init__(self, name: str, image: object, title: str, menu: object) -> None:
            self.name = name
            self.image = image
            self.title = title
            self.menu = menu
            self.run_detached_called = False
            self.stopped = False
            created_icons.append(self)

        def run_detached(self) -> None:
            self.run_detached_called = True

        def stop(self) -> None:
            self.stopped = True

    monkeypatch.setattr(tray_module.pystray, "Icon", _FakeIcon)
    paused = {"value": False}
    calls: list[str] = []
    tray = StudioTray(
        on_show=lambda: calls.append("show"),
        on_toggle_queue=lambda: calls.append("toggle"),
        is_queue_paused=lambda: paused["value"],
        on_restart_engine=lambda: calls.append("restart"),
        on_quit=lambda: calls.append("quit"),
        title="Test Studio",
    )

    items = tray._menu.items
    assert len(items) == 5
    assert items[0].text == "打开工作台"
    assert items[1].text == "暂停合成队列"
    assert items[2].text == "重启推理引擎"
    assert items[4].text == "退出 InkPaper Studio"

    items[0]._action(items[0])
    items[1]._action(items[1])
    items[2]._action(items[2])
    items[4]._action(items[4])
    assert calls == ["show", "toggle", "restart", "quit"]

    paused["value"] = True
    assert items[1].text == "恢复合成队列"

    tray.start()
    tray.start()
    assert len(created_icons) == 1
    icon = created_icons[0]
    assert icon.name == "InkPaperStudio"
    assert icon.title == "Test Studio"
    assert icon.menu is tray._menu
    assert icon.run_detached_called is True

    tray.stop()
    assert icon.stopped is True
    assert tray._icon is None
    tray.stop()  # idempotent


# ---------------------------------------------------------------------------
# 8. desktop/launcher.py
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform != "win32", reason="named mutexes only exist on Windows"
)
def test_single_instance_guard_acquire_release_cycle() -> None:
    mutex_name = rf"Local\InkPaperStudioTest-{uuid.uuid4().hex}"
    first = SingleInstanceGuard(mutex_name)
    second = SingleInstanceGuard(mutex_name)
    third = SingleInstanceGuard(mutex_name)

    try:
        assert first.acquire() is True
        assert second.acquire() is False

        first.release()
        assert third.acquire() is True
    finally:
        first.release()
        second.release()
        third.release()


def test_window_state_round_trip_and_clamping(tmp_path: Path) -> None:
    state_path = tmp_path / "nested" / "window_state.json"

    save_window_state(state_path, 1600, 900)
    assert load_window_state(state_path) == {"width": 1600, "height": 900}

    save_window_state(state_path, 640, 480)
    assert load_window_state(state_path) == {
        "width": MIN_WINDOW_WIDTH,
        "height": MIN_WINDOW_HEIGHT,
    }
    assert load_window_state(state_path) == {"width": 1100, "height": 700}

    state_path.write_text(
        json.dumps({"width": 200, "height": 5000}), encoding="utf-8"
    )
    assert load_window_state(state_path) == {
        "width": MIN_WINDOW_WIDTH,
        "height": 5000,
    }

    missing = tmp_path / "missing.json"
    assert load_window_state(missing) == {
        "width": DEFAULT_WINDOW_WIDTH,
        "height": DEFAULT_WINDOW_HEIGHT,
    }


def test_uvicorn_thread_server_serves_health_and_stops() -> None:
    app = FastAPI()

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    port = _free_tcp_port()
    server = UvicornThreadServer(app, host="127.0.0.1", port=port)
    try:
        server.start()

        assert server.wait_ready(
            f"http://127.0.0.1:{port}/health", timeout_sec=10.0
        ), "uvicorn thread should serve /health"
        assert server._thread is not None
        assert server._thread.is_alive()
    finally:
        server.stop(timeout_sec=5.0)

    assert server._thread is None or not server._thread.is_alive()
    assert not any(
        thread.name == "studio-uvicorn" and thread.is_alive()
        for thread in threading.enumerate()
    )
