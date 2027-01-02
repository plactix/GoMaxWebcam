"""
transport/cohn_persistence.py — Remembers the Wi-Fi access of cameras that were set up.

One JSON file, cohn_db.json, next to config.toml. Its layout is the one that
earlier versions wrote (through TinyDB), so an existing file keeps working.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from gomaxwebcam.paths import config_dir

log = logging.getLogger("gomaxwebcam.transport.cohn_persistence")

TABLE = "_default"
FIELDS = ("ip_address", "username", "password", "certificate")


def get_default_db_path() -> Path:
    """Return the path of the credential file, next to config.toml."""
    folder = config_dir()
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "cohn_db.json"


@dataclass
class StoredCOHNCredentials:
    """What is needed to reach a camera over the home network.

    Attributes:
        ip_address: Camera IP on the home network.
        username: HTTP Basic Auth username (typically 'gopro').
        password: HTTP Basic Auth password (device-generated).
        certificate: PEM-encoded TLS certificate for the camera.
        camera_serial: Last four digits of the serial number.
    """
    ip_address: str
    username: str
    password: str
    certificate: str
    camera_serial: str

    @property
    def is_valid(self) -> bool:
        """True if nothing needed for a connection is missing."""
        return bool(self.ip_address and self.username and self.password and self.certificate)

    def to_dict(self) -> dict:
        """Serialize to dict for JSON/API responses."""
        return {**asdict(self), "is_valid": self.is_valid}


class CohnCredentialStore:
    """Reads and writes the credential file. Errors are logged, not raised.

    Args:
        db_path: Path of the JSON file. Defaults to get_default_db_path().
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._db_path = db_path or get_default_db_path()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def load_credentials(self, camera_serial: str) -> Optional[StoredCOHNCredentials]:
        """Return the complete credentials of a camera, or None."""
        for creds in self.list_cameras():
            if creds.camera_serial == camera_serial and creds.is_valid:
                return creds
        return None

    def has_valid_credentials(self, camera_serial: str) -> bool:
        return self.load_credentials(camera_serial) is not None

    def list_cameras(self) -> list[StoredCOHNCredentials]:
        """Return all stored cameras, the one set up last at the end."""
        try:
            return [creds for entry in self._read() if (creds := self._parse(entry)).camera_serial]
        except (OSError, ValueError) as e:
            log.warning("Could not read the saved Wi-Fi setup: %s", e)
            return []

    def store_credentials(self, credentials: StoredCOHNCredentials) -> bool:
        """Save a camera, replacing what was stored for it. Returns False on error."""
        if not credentials.camera_serial:
            log.error("Cannot store credentials without camera_serial")
            return False
        entry = {
            "serial": credentials.camera_serial,
            "credentials": {name: getattr(credentials, name) for name in FIELDS},
        }
        try:
            try:
                entries = self._read()
            except ValueError as e:
                log.warning("Replacing the unreadable Wi-Fi setup file: %s", e)
                entries = []
            others = [e for e in entries if self._serial(e) != credentials.camera_serial]
            self._write([*others, entry])
        except OSError as e:
            log.error("Could not save the Wi-Fi setup: %s", e)
            return False
        log.info("Saved the Wi-Fi setup of a camera")
        return True

    def remove_credentials(self, camera_serial: str) -> bool:
        """Forget a camera. Returns True if it was stored."""
        if not camera_serial:
            return False
        try:
            entries = self._read()
            kept = [e for e in entries if self._serial(e) != camera_serial]
            if len(kept) == len(entries):
                return False
            self._write(kept)
        except (OSError, ValueError) as e:
            log.warning("Could not remove the saved Wi-Fi setup: %s", e)
            return False
        log.info("Removed the saved Wi-Fi setup of a camera")
        return True

    def invalidate_credentials(self, camera_serial: str) -> bool:
        """Forget credentials that the camera no longer accepts."""
        return self.remove_credentials(camera_serial)

    # -- File -----------------------------------------------------------

    def _read(self) -> list[dict[str, Any]]:
        """Return the entries, oldest first. Raises ValueError if the file is damaged."""
        if not self._db_path.is_file():
            return []
        text = self._db_path.read_text(encoding="utf-8")
        if not text.strip():
            return []
        data = json.loads(text)
        table = data.get(TABLE, {}) if isinstance(data, dict) else None
        if not isinstance(table, dict):
            raise ValueError("unexpected content")
        return [entry for entry in table.values() if isinstance(entry, dict)]

    def _write(self, entries: list[dict[str, Any]]) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        data = {TABLE: {str(i): entry for i, entry in enumerate(entries, 1)}}
        # Written next to it first, so that a crash cannot leave half a file
        temporary = self._db_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=4), encoding="utf-8")
        os.replace(temporary, self._db_path)

    @staticmethod
    def _serial(entry: dict[str, Any]) -> str:
        return str(entry.get("serial") or entry.get("camera_serial") or "")

    @classmethod
    def _parse(cls, entry: dict[str, Any]) -> StoredCOHNCredentials:
        # Older entries had the fields at the top
        nested = entry.get("credentials")
        fields = nested if isinstance(nested, dict) else entry
        return StoredCOHNCredentials(
            **{name: str(fields.get(name) or "") for name in FIELDS}, camera_serial=cls._serial(entry),
        )
