"""
tray.py -- System tray icon for GoMaxWebcam v2.

  - Left-click: open the dashboard in the default browser
  - Right-click menu: status, Open Dashboard, Quit
  - Colour: green = live, yellow = connecting, red = needs attention, grey = idle
  - Tooltip: the same status text the dashboard shows

The status is polled once a second from the status tracker, whose snapshots
are immutable and therefore safe to read from this thread.
"""

from __future__ import annotations

import logging
import threading
import webbrowser
from typing import Callable

from PIL import Image, ImageDraw

log = logging.getLogger("gomaxwebcam.tray")

# Icon size (pixels)
_ICON_SIZE = 64

# Colour per ui_state (see dashboard/status_labels.py)
_STATE_COLORS: dict[str, str] = {
    "streaming": "#22c55e",     # green
    "connecting": "#eab308",    # yellow
    "freeze_frame": "#eab308",  # yellow
    "error": "#ef4444",         # red
    "paused": "#9ca3af",        # grey
}

_DEFAULT_COLOR = "#9ca3af"  # grey

_POLL_S = 1.0


def _make_icon(color: str) -> Image.Image:
    """Draw a coloured circle on a transparent background."""
    img = Image.new("RGBA", (_ICON_SIZE, _ICON_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    margin = 4
    draw.ellipse(
        [margin, margin, _ICON_SIZE - margin, _ICON_SIZE - margin],
        fill=color,
    )
    return img


def run_tray(
    dashboard_url: str,
    get_status: Callable[[], dict],
    on_quit: Callable[[], None],
) -> None:
    """Show the tray icon. Blocks until the user chooses Quit.

    Args:
        dashboard_url: Full URL including auth token for the dashboard.
        get_status: Returns the current ``state_label`` and ``ui_state``.
        on_quit: Called when the user selects Quit.
    """
    import pystray
    from pystray import Menu, MenuItem

    stopped = threading.Event()

    def _quit() -> None:
        stopped.set()
        icon.stop()
        on_quit()

    icon = pystray.Icon(
        name="GoMaxWebcam",
        icon=_make_icon(_DEFAULT_COLOR),
        title="GoMaxWebcam",
        menu=Menu(
            MenuItem(lambda _item: get_status()["state_label"], action=None, enabled=False),
            Menu.SEPARATOR,
            # default=True makes this the left-click action
            MenuItem("Open Dashboard", lambda: webbrowser.open(dashboard_url), default=True),
            Menu.SEPARATOR,
            MenuItem("Quit", lambda: _quit()),
        ),
    )

    def _follow_status() -> None:
        shown = None
        while not stopped.wait(_POLL_S):
            try:
                status = get_status()
                current = (status["ui_state"], status["state_label"])
                if current != shown:
                    icon.icon = _make_icon(_STATE_COLORS.get(current[0], _DEFAULT_COLOR))
                    icon.title = f"GoMaxWebcam: {current[1]}"
                    icon.update_menu()
                    shown = current
            except Exception:
                log.debug("Updating the tray icon failed", exc_info=True)

    threading.Thread(target=_follow_status, name="tray-status", daemon=True).start()

    log.info("System tray started")
    try:
        icon.run()
    finally:
        stopped.set()
    log.info("System tray stopped")
