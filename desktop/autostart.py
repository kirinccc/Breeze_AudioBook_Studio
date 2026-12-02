"""Windows autostart helpers backed by the per-user ``Run`` registry key."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

try:  # pragma: no cover - exercised on Windows
    import winreg
except ImportError:  # pragma: no cover - non-Windows platforms
    winreg = None  # type: ignore[assignment]

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "InkPaperStudio"


def build_launch_command(
    executable: str | None = None, frozen: bool | None = None
) -> str:
    """Return the command line that should be stored in the ``Run`` key."""
    exe = executable or sys.executable
    if frozen is None:
        frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        return f'"{exe}"'
    py_exe = Path(exe)
    pythonw = py_exe.with_name("pythonw.exe")
    if pythonw.is_file():
        py_exe = pythonw
    return f'"{py_exe}" -m desktop.launcher'


def get_autostart(
    value_name: str = APP_VALUE_NAME, reg_backend: Any = None
) -> bool:
    """Report whether autostart is registered for ``value_name``."""
    backend = reg_backend if reg_backend is not None else winreg
    if backend is None:
        return False
    try:
        with backend.OpenKey(
            backend.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, backend.KEY_READ
        ) as key:
            value, _ = backend.QueryValueEx(key, value_name)
    except FileNotFoundError:
        return False
    except OSError:
        return False
    except Exception:
        return False
    return isinstance(value, str) and value != ""


def set_autostart(
    enabled: bool,
    command: str | None = None,
    value_name: str = APP_VALUE_NAME,
    reg_backend: Any = None,
) -> bool:
    """Enable or disable autostart and return the resulting enabled state."""
    backend = reg_backend if reg_backend is not None else winreg
    if backend is None:
        return False
    try:
        if enabled:
            with backend.CreateKeyEx(
                backend.HKEY_CURRENT_USER,
                RUN_KEY_PATH,
                0,
                backend.KEY_SET_VALUE,
            ) as key:
                backend.SetValueEx(
                    key,
                    value_name,
                    0,
                    backend.REG_SZ,
                    command or build_launch_command(),
                )
            return True
        with backend.OpenKey(
            backend.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, backend.KEY_SET_VALUE
        ) as key:
            backend.DeleteValue(key, value_name)
    except FileNotFoundError:
        return False
    except OSError:
        return False
    except Exception:
        return False
    return False


__all__ = [
    "APP_VALUE_NAME",
    "RUN_KEY_PATH",
    "build_launch_command",
    "get_autostart",
    "set_autostart",
]
