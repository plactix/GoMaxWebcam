"""
privacy.py -- Removes personal details from text that may leave this PC.

Two levels:
  redact_identity()  For the log file: camera serials, Wi-Fi names, passwords
                     and access tokens. Addresses stay, they help debugging.
  scrub()            For test reports people send: additionally network
                     addresses, file paths, and the user's and PC's names.

Values that no pattern can recognise (a Wi-Fi name, say) are registered with
remember_secret() as soon as the app learns them.
"""

from __future__ import annotations

import getpass
import logging
import os
import re
import socket
from pathlib import Path
from typing import Any, Iterable

_secrets: set[str] = set()

#: Keys of camera responses whose values identify the camera or its owner
_SECRET_KEYS = ("serial", "ssid", "mac_addr", "password")

_IDENTITY = [
    (re.compile(r"-----BEGIN [^-]+-----.*?(?:-----END [^-]+-----|\Z)", re.S), "[certificate]"),
    # Windows device IDs end in the serial number: keep only vendor and product
    (re.compile(r"(VID_[0-9A-F]{4}&PID_[0-9A-F]{4}(?:&MI_\w+)?)(?:[\\#]+[^\s\"'\\#]+)+", re.I), r"\1"),
    (re.compile(r"(?<![0-9A-Za-z])C[0-9A-Z]{3}\d{10}(?![0-9A-Za-z])"), "[serial]"),
    (re.compile(r"(?<![0-9A-Za-z])GP\d{8}(?![0-9A-Za-z])"), "[wifi name]"),
    (re.compile(r"\b(GoPro) \d{4}\b"), r"\1 [serial]"),  # Bluetooth name
    (re.compile(r"\b(token|password|passwd|pwd|ssid|serial(?:_number)?)(\"?\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|(?!\[|any\b)[^\s,;&)}\]]+)", re.I),  # noqa: E501
     r"\1\2[removed]"),
    (re.compile(r"\b(Basic|Bearer) [A-Za-z0-9+/=._-]{6,}"), r"\1 [removed]"),
]

_LOCATION = [
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]*\w"), "[email]"),
    (re.compile(r"(?:file:/+)?\b[A-Za-z]:[\\/]+(?:[^\\/:*?\"<>|\r\n]+[\\/]+)*[^\\/:*?\"<>|\r\n\s,;)]*"), "[path]"),
    (re.compile(r"\\\\[^\s\\]+\\[^\s\"']+"), "[path]"),
    (re.compile(r"(?<![\w/.])/(?:home|Users|root|tmp|var|opt|mnt|media)/[^\s\"',;)]*"), "[path]"),
    (re.compile(r"(?<![0-9A-Fa-f:-])[0-9A-F]{2}(?:[:-][0-9A-F]{2}){5}(?![0-9A-Fa-f:-])", re.I), "[mac]"),
    (re.compile(r"(?<![0-9A-Za-z])(?=[0-9A-F]*[A-F])(?=[0-9A-F]*\d)[0-9A-F]{12}(?![0-9A-Za-z])", re.I), "[mac]"),
    # IPv6: eight groups or a "::", so that clock times stay readable
    (re.compile(r"(?<![\w:])(?=[0-9A-F:]*::|(?:[0-9A-F]+:){7})(?:[0-9A-F]{0,4}:){2,7}[0-9A-F]{0,4}(?:%\w+)?(?![\w:])", re.I), "[ip]"),  # noqa: E501
    # Not preceded or followed by more digits: firmware versions stay readable
    (re.compile(r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?!\.?\d|\w)"), "[ip]"),
]


def remember_secret(value: Any) -> None:
    """Never let this value into a log or report again."""
    text = str(value or "").strip()
    if len(text) >= 4:
        _secrets.add(text)


def remember_camera_info(data: Any) -> None:
    """Pick the identifying values out of a camera's info response."""
    if isinstance(data, dict):
        for key, value in data.items():
            if any(word in str(key).lower() for word in _SECRET_KEYS):
                remember_secret(value)
            else:
                remember_camera_info(value)


def redact_identity(text: str) -> str:
    text = _replace_words(text, _secrets)
    for pattern, replacement in _IDENTITY:
        text = pattern.sub(replacement, text)
    return text


def scrub(text: str, extra: Iterable[str] = ()) -> str:
    """Remove everything that identifies the camera, the PC or its user."""
    text = redact_identity(text)
    for pattern, replacement in _LOCATION:
        text = pattern.sub(replacement, text)
    return _replace_words(text, {*_machine_names(), *extra})


def _replace_words(text: str, words: Iterable[str]) -> str:
    for word in sorted(filter(None, words), key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)", "[removed]", text, flags=re.I)
    return text


def _machine_names() -> set[str]:
    names = {os.environ.get(key, "") for key in ("USERNAME", "USER", "COMPUTERNAME", "HOSTNAME", "USERDOMAIN")}
    for read in (getpass.getuser, socket.gethostname, lambda: Path.home().name):
        try:
            names.add(read())
        except Exception:
            continue
    return {name for name in names if len(name) >= 2}


class RedactingFormatter(logging.Formatter):
    """Log formatter that applies redact_identity() to the finished line."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_identity(super().format(record))
