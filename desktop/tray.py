"""pystray system tray integration for InkPaper Studio."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pystray
from PIL import Image, ImageDraw

from desktop import APP_NAME

_PAPER = "#F7F6F3"
_INK = "#1B1B18"


def create_tray_icon_image(size: int = 64) -> Image.Image:
    """Draw the monochrome paper-ink tray icon in memory."""
    size = max(8, int(size))
    image = Image.new("RGB", (size, size), _PAPER)
    draw = ImageDraw.Draw(image)

    stroke = max(1, size // 32)
    inset = max(2, size // 16)
    radius = max(2, size // 6)
    draw.rounded_rectangle(
        (inset, inset, size - inset - 1, size - inset - 1),
        radius=radius,
        outline=_INK,
        width=stroke,
    )

    # Minimalist open book: two mirrored pages around a central spine.
    left = size * 0.24
    right = size * 0.76
    middle = size * 0.5
    top = size * 0.34
    bottom = size * 0.64
    sag = size * 0.04
    line_width = max(1, size // 28)

    draw.line([(left, top), (middle, top + sag)], fill=_INK, width=line_width)
    draw.line([(middle, top + sag), (right, top)], fill=_INK, width=line_width)
    draw.line(
        [(left, top), (left, bottom), (middle, bottom + sag)],
        fill=_INK,
        width=line_width,
    )
    draw.line(
        [(right, top), (right, bottom), (middle, bottom + sag)],
        fill=_INK,
        width=line_width,
    )
    draw.line(
        [(middle, top + sag), (middle, bottom + sag)],
        fill=_INK,
        width=line_width,
    )
    # A short ink stroke beneath the book.
    draw.line(
        [(size * 0.36, size * 0.76), (size * 0.64, size * 0.76)],
        fill=_INK,
        width=line_width,
    )
    return image


class StudioTray:
    """Own the tray icon and route its menu actions to callbacks."""

    def __init__(
        self,
        *,
        on_show: Callable[[], None],
        on_toggle_queue: Callable[[], None],
        is_queue_paused: Callable[[], bool],
        on_restart_engine: Callable[[], None],
        on_quit: Callable[[], None],
        title: str = APP_NAME,
    ) -> None:
        self._on_show = on_show
        self._on_toggle_queue = on_toggle_queue
        self._is_queue_paused = is_queue_paused
        self._on_restart_engine = on_restart_engine
        self._on_quit = on_quit
        self._title = title
        self._icon: pystray.Icon | None = None
        self._menu = pystray.Menu(
            pystray.MenuItem("打开工作台", self._show_clicked, default=True),
            pystray.MenuItem(self._queue_label, self._toggle_clicked),
            pystray.MenuItem("重启推理引擎", self._restart_clicked),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出 InkPaper Studio", self._quit_clicked),
        )

    # -- menu plumbing --------------------------------------------------
    def _queue_label(self, _item: Any = None) -> str:
        try:
            paused = bool(self._is_queue_paused())
        except Exception:
            paused = False
        return "恢复合成队列" if paused else "暂停合成队列"

    def _show_clicked(self, *_args: Any) -> None:
        self._on_show()

    def _toggle_clicked(self, *_args: Any) -> None:
        self._on_toggle_queue()

    def _restart_clicked(self, *_args: Any) -> None:
        self._on_restart_engine()

    def _quit_clicked(self, *_args: Any) -> None:
        self._on_quit()

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._icon is not None:
            return
        icon = pystray.Icon(
            "InkPaperStudio",
            create_tray_icon_image(),
            self._title,
            self._menu,
        )
        self._icon = icon
        run_detached = getattr(icon, "run_detached", None)
        if callable(run_detached):
            run_detached()
        else:  # pragma: no cover - older pystray releases
            threading.Thread(
                target=icon.run,
                name="studio-tray",
                daemon=True,
            ).start()

    def stop(self) -> None:
        icon = self._icon
        self._icon = None
        if icon is None:
            return
        try:
            icon.stop()
        except Exception:
            pass


__all__ = ["StudioTray", "create_tray_icon_image"]
