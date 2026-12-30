"""
test_tray.py — Tests for the system tray icon.
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from gomaxwebcam import tray
from gomaxwebcam.dashboard import status_labels

from gomaxwebcam.tray import _ICON_SIZE, _STATE_COLORS, _make_icon

# All tests in this module are pure unit tests with mocks — no GoPro needed.
pytestmark = pytest.mark.no_gopro_needed


# ---------------------------------------------------------------------------
# _make_icon tests
# ---------------------------------------------------------------------------

class TestMakeIcon:
    """Tests for the _make_icon() icon generator."""

    def test_returns_rgba_image(self):
        """Icon should be an RGBA PIL Image."""
        img = _make_icon("#22c55e")
        assert img.mode == "RGBA"

    def test_correct_size(self):
        """Icon should be _ICON_SIZE x _ICON_SIZE pixels."""
        img = _make_icon("#22c55e")
        assert img.size == (_ICON_SIZE, _ICON_SIZE)

    def test_transparent_corners(self):
        """Corners should be transparent (circle on transparent background)."""
        img = _make_icon("#ff0000")
        # Top-left corner (0,0) should be transparent
        pixel = img.getpixel((0, 0))
        assert pixel[3] == 0, f"Expected transparent corner, got alpha={pixel[3]}"

    def test_center_has_color(self):
        """Center of the icon should have the fill color."""
        img = _make_icon("#ff0000")
        cx, cy = _ICON_SIZE // 2, _ICON_SIZE // 2
        pixel = img.getpixel((cx, cy))
        assert pixel[0] == 255, f"Expected red center, got R={pixel[0]}"
        assert pixel[3] > 0, "Center should be opaque"

    def test_different_colors_produce_different_icons(self):
        """Different color inputs produce visually different icons."""
        green_img = _make_icon("#00ff00")
        red_img = _make_icon("#ff0000")
        cx, cy = _ICON_SIZE // 2, _ICON_SIZE // 2
        assert green_img.getpixel((cx, cy)) != red_img.getpixel((cx, cy))


class FakeTray:
    """Stands in for pystray: records the menu and ends run() on stop()."""

    SEPARATOR = object()

    def __init__(self, monkeypatch):
        self.items = {}
        self.stopped = False
        self.while_running = lambda: None
        module = MagicMock(MenuItem=self._item, Icon=self._icon)
        module.Menu.SEPARATOR = self.SEPARATOR
        monkeypatch.setitem(sys.modules, "pystray", module)
        monkeypatch.setattr(tray, "_POLL_S", 0.01)

    def _item(self, text, action=None, default=False, enabled=True):
        self.items[text if isinstance(text, str) else "status"] = (text, action, default)

    def _icon(self, name, icon, title, menu):
        self.icon, self.title = icon, title
        return self

    def update_menu(self):
        pass

    def stop(self):
        self.stopped = True

    def run(self):
        self.while_running()

    def wait_for_title(self, title):
        deadline = time.monotonic() + 5
        while self.title != title and time.monotonic() < deadline:
            time.sleep(0.01)
        assert self.title == title

    def colour(self):
        return "#%02x%02x%02x" % self.icon.getpixel((_ICON_SIZE // 2, _ICON_SIZE // 2))[:3]


LIVE = {"state_label": "Live", "ui_state": "streaming"}


def test_every_ui_state_has_a_colour():
    source = Path(status_labels.__file__).read_text(encoding="utf-8")
    used = set(re.findall(r'"(streaming|connecting|freeze_frame|error|paused)",\s*\)', source))
    assert used and used <= set(_STATE_COLORS)


def test_follows_the_status(monkeypatch):
    fake = FakeTray(monkeypatch)
    status = dict(LIVE)

    def scenario():
        fake.wait_for_title("GoMaxWebcam: Live")
        assert fake.colour() == _STATE_COLORS["streaming"]
        assert fake.items["status"][0](None) == "Live"
        status.update(state_label="Camera lost", ui_state="error")
        fake.wait_for_title("GoMaxWebcam: Camera lost")
        assert fake.colour() == _STATE_COLORS["error"]

    fake.while_running = scenario
    tray.run_tray("http://x/", lambda: dict(status), MagicMock())


def test_a_left_click_opens_the_dashboard(monkeypatch):
    fake = FakeTray(monkeypatch)
    opened = MagicMock()
    monkeypatch.setattr(tray.webbrowser, "open", opened)
    tray.run_tray("http://x/?token=t", lambda: LIVE, MagicMock())
    _, action, is_default = fake.items["Open Dashboard"]
    assert is_default
    action()
    opened.assert_called_once_with("http://x/?token=t")


def test_quit_stops_the_icon_and_the_app(monkeypatch):
    fake = FakeTray(monkeypatch)
    on_quit = MagicMock()
    tray.run_tray("http://x/", lambda: LIVE, on_quit)
    fake.items["Quit"][1]()
    assert fake.stopped
    on_quit.assert_called_once()
