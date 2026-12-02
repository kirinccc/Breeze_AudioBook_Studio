"""pywebview JavaScript bridge for the InkPaper Studio desktop shell."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import webview

from desktop import autostart


class DesktopBridge:
    """Small, explicit API surface exposed to the local web UI."""

    def __init__(
        self,
        desktop_secret: str,
        window_getter: Callable[[], Any] | None = None,
    ) -> None:
        self._desktop_secret = desktop_secret
        self._window_getter = window_getter

    # -- helpers --------------------------------------------------------
    def _window(self) -> Any:
        getter = self._window_getter
        if getter is None:
            return None
        try:
            return getter()
        except Exception:
            return None

    @staticmethod
    def _dialog_type(name: str) -> Any:
        """Resolve a dialog enum across pywebview 5 and 6."""
        file_dialog = getattr(webview, "FileDialog", None)
        if file_dialog is not None:
            value = getattr(file_dialog, name, None)
            if value is not None:
                return value
        return getattr(webview, f"{name}_DIALOG", None)

    @staticmethod
    def _first_path(result: Any) -> str | None:
        if not result:
            return None
        if isinstance(result, (str, os.PathLike)):
            return str(result)
        try:
            first = result[0]
        except (IndexError, KeyError, TypeError):
            return None
        return str(first) if first is not None else None

    # -- bridge methods -------------------------------------------------
    def get_desktop_secret(self) -> str:
        """Return the in-memory secret used for desktop-internal requests."""
        return self._desktop_secret

    def pick_file(
        self,
        title: str = "选择文件",
        file_types: list[str] | tuple[str, ...] | None = None,
    ) -> str | None:
        window = self._window()
        if window is None:
            return None
        dialog_type = self._dialog_type("OPEN")
        try:
            result = window.create_file_dialog(
                dialog_type,
                allow_multiple=False,
                file_types=tuple(file_types or ()),
            )
        except Exception:
            return None
        return self._first_path(result)

    def pick_directory(self, title: str = "选择目录") -> str | None:
        window = self._window()
        if window is None:
            return None
        dialog_type = self._dialog_type("FOLDER")
        try:
            result = window.create_file_dialog(
                dialog_type,
                allow_multiple=False,
            )
        except Exception:
            return None
        return self._first_path(result)

    def open_in_explorer(self, path: str) -> bool:
        try:
            target = Path(path).expanduser().resolve()
            if not target.exists():
                return False
            if sys.platform != "win32":
                return False
            if target.is_dir():
                os.startfile(str(target))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["explorer", "/select,", str(target)])
            return True
        except Exception:
            return False

    def get_autostart(self) -> bool:
        return bool(autostart.get_autostart())

    def set_autostart(self, enabled: bool) -> bool:
        return bool(autostart.set_autostart(bool(enabled)))


__all__ = ["DesktopBridge"]
