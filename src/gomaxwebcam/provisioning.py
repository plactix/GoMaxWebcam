"""
provisioning.py — One-time Wi-Fi setup of a camera over Bluetooth, with progress.

Finds the camera, connects over Bluetooth, and lets ble/cohn.py do the setup.
The credentials are saved, so later starts need no Bluetooth.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Any, Optional

from gomaxwebcam.ble.cohn import COHNCredentials, COHNProvisioner
from gomaxwebcam.ble.gatt_client import BluetoothError
from gomaxwebcam.ble.remote import connect_to, find_camera
from gomaxwebcam.transport.cohn_persistence import (
    CohnCredentialStore,
    StoredCOHNCredentials,
    get_default_db_path,
)

log = logging.getLogger("gomaxwebcam.provisioning")


class ProvisionPhase(Enum):
    """Phases of the setup."""
    IDLE = auto()
    BLE_SCANNING = auto()
    BLE_CONNECTING = auto()
    WIFI_CONNECTING = auto()
    COHN_PROVISIONING = auto()
    COMPLETE = auto()
    FAILED = auto()


@dataclass
class ProvisionProgress:
    """Progress update for the dashboard."""
    phase: ProvisionPhase = ProvisionPhase.IDLE
    progress_pct: int = 0
    message: str = ""
    error: str = ""
    camera_serial: str = ""

    def to_dict(self) -> dict:
        return {
            "phase": self.phase.name,
            "progress_pct": self.progress_pct,
            "message": self.message,
            "error": self.error,
            "camera_serial": self.camera_serial,
        }


ProgressCallback = Callable[[ProvisionProgress], None]


class BLEProvisioningService:
    """Runs the setup once.

    Args:
        cohn_db_path: Where the credentials are saved.
        connect: Connects to a Bluetooth address (replaced in tests).
    """

    def __init__(
        self, cohn_db_path: Optional[Path] = None, connect: Callable[[str], Any] = connect_to,
    ) -> None:
        self._cohn_db_path = cohn_db_path or get_default_db_path()
        self._connect = connect
        self._task: asyncio.Future[COHNCredentials] | None = None
        self._cancelled = False

    async def provision(
        self,
        wifi_ssid: str = "",
        wifi_password: str = "",
        ble_address: str | None = None,
        camera_serial: str = "",
        on_progress: ProgressCallback | None = None,
        provision_timeout: float = 60.0,
        renew: bool = False,
    ) -> COHNCredentials | None:
        """Set the camera up. Returns None on failure, after reporting it.

        Args:
            wifi_ssid: Network to join. Empty if the camera is on it already.
            wifi_password: Its password.
            ble_address: Bluetooth address. None for the nearest camera.
            camera_serial: Last four digits of the serial number, if known.
            on_progress: Gets every step.
            provision_timeout: Seconds for each slow step on the camera.
            renew: Replace access that the camera already has.
        """
        progress = 0

        def notify(phase: ProvisionPhase, percent: int, message: str, error: str = "") -> None:
            nonlocal progress
            progress = percent
            if on_progress:
                on_progress(ProvisionProgress(phase, percent, message, error, camera_serial))

        def step(name: str) -> None:
            if name == "wifi":
                notify(ProvisionPhase.WIFI_CONNECTING, 30, "The camera is connecting to your Wi\u2011Fi\u2026")
            else:
                notify(ProvisionPhase.COHN_PROVISIONING, 60, "Setting up secure access\u2026")

        async def run() -> COHNCredentials:
            nonlocal camera_serial
            address = ble_address
            if not address:
                notify(ProvisionPhase.BLE_SCANNING, 5, "Looking for the camera over Bluetooth\u2026")
                camera = await find_camera()
                address, camera_serial = camera.address, camera.serial_suffix
            notify(ProvisionPhase.BLE_CONNECTING, 15, "Connecting over Bluetooth\u2026")
            client = await self._connect(address)
            try:
                creds = await COHNProvisioner(client, timeout=provision_timeout).provision(
                    wifi_ssid, wifi_password, step, renew=renew,
                )
            finally:
                await client.disconnect()
            creds.camera_serial = camera_serial or "GoPro"
            return creds

        try:
            if self._cancelled:
                raise asyncio.CancelledError
            self._task = asyncio.ensure_future(run())
            creds = await self._task
        except asyncio.CancelledError:
            if not self._cancelled:
                raise  # The app is closing
            notify(ProvisionPhase.FAILED, progress, "Cancelled", "Cancelled")
            return None
        except BluetoothError as e:
            notify(ProvisionPhase.FAILED, progress, str(e), str(e))
            return None
        except Exception as e:
            log.error("Wi-Fi setup failed: %s", e, exc_info=True)
            notify(ProvisionPhase.FAILED, progress, "The setup failed unexpectedly.", f"{type(e).__name__}: {e}")
            return None
        finally:
            self._task = None

        saved = CohnCredentialStore(self._cohn_db_path).store_credentials(StoredCOHNCredentials(
            ip_address=creds.ip_address, username=creds.username, password=creds.password,
            certificate=creds.certificate, camera_serial=creds.camera_serial,
        ))
        if not saved:
            error = "The camera is set up, but this PC could not save its details. Is the disk full?"
            notify(ProvisionPhase.FAILED, progress, error, error)
            return None
        notify(ProvisionPhase.COMPLETE, 100, "The camera is set up")
        return creds

    def cancel(self) -> None:
        """Stop the setup and close the Bluetooth connection."""
        self._cancelled = True
        if self._task is not None:
            self._task.cancel()
