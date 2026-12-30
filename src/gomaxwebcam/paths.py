"""
paths.py -- Where GoMaxWebcam keeps its files, and the overrides used for testing.

By default everything lives in the per-user folders chosen by platformdirs.
Two environment variables redirect that, so a second copy (a portable install,
a test run) never touches the real settings:

  GOMAXWEBCAM_HOME         Put config, logs and runtime files under this
                           folder instead of the per-user folders.
  GOMAXWEBCAM_CAMERA_HOST  Talk to a camera at this ``host[:port]`` instead of
                           looking for one on USB. ``tools/fake_gopro.py`` uses it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import platformdirs

APP_NAME = "GoMaxWebcam-v2"

ENV_HOME = "GOMAXWEBCAM_HOME"
ENV_CAMERA_HOST = "GOMAXWEBCAM_CAMERA_HOST"

DEFAULT_CAMERA_PORT = 8080


def home_override() -> Optional[Path]:
    """Return the GOMAXWEBCAM_HOME folder, or None when it is not set."""
    value = os.environ.get(ENV_HOME, "").strip()
    return Path(value) if value else None


def _resolve(name: str, default: str) -> Path:
    home = home_override()
    return home / name if home is not None else Path(default)


def config_dir() -> Path:
    """Folder holding config.toml and cohn_db.json."""
    return _resolve("config", platformdirs.user_config_dir(APP_NAME))


def log_dir() -> Path:
    """Folder holding gomaxwebcam.log."""
    return _resolve("logs", platformdirs.user_log_dir(APP_NAME))


def runtime_dir() -> Path:
    """Folder holding the single-instance lock."""
    return _resolve("run", platformdirs.user_runtime_dir(APP_NAME))


def camera_host_override() -> Optional[tuple[str, int]]:
    """Return ``(host, port)`` from GOMAXWEBCAM_CAMERA_HOST, or None."""
    value = os.environ.get(ENV_CAMERA_HOST, "").strip()
    if not value:
        return None
    host, _, port = value.partition(":")
    try:
        return host, int(port) if port else DEFAULT_CAMERA_PORT
    except ValueError:
        return None
