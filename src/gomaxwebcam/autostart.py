"""
autostart.py -- Start GoMaxWebcam when the user signs in (Windows).

Uses the per-user Run key, which needs no administrator rights and shows up in
Task Manager's Startup tab, where it can also be switched off.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from gomaxwebcam.paths import home_override

log = logging.getLogger("gomaxwebcam.autostart")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "GoMaxWebcam"


def is_supported() -> bool:
    """False off Windows, and for redirected copies, which must leave no trace."""
    return sys.platform == "win32" and home_override() is None


def launch_command() -> str:
    """Command line that starts this copy without opening the browser."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --no-browser'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    interpreter = pythonw if pythonw.exists() else Path(sys.executable)
    return f'"{interpreter}" -m gomaxwebcam --no-browser'


def is_enabled() -> bool:
    if not is_supported():
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, VALUE_NAME)
            return True
    except OSError:
        return False


def set_enabled(enabled: bool) -> bool:
    """Add or remove the startup entry. Returns False if it could not be done."""
    if not is_supported():
        return False
    import winreg
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            if enabled:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, launch_command())
            else:
                try:
                    winreg.DeleteValue(key, VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError as exc:
        log.warning("Could not change the startup entry: %s", exc)
        return False
