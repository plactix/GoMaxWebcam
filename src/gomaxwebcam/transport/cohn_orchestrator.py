"""
transport/cohn_orchestrator.py — Wi-Fi setup from start to finish.

  1. BLEProvisioningService puts the camera on the home network over Bluetooth
  2. A first HTTPS connection checks that this PC can reach it there

Status callbacks report every step, for the setup wizard. They run on the
asyncio event loop, like everything else here.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Callable

log = logging.getLogger("gomaxwebcam.transport.cohn_orchestrator")


# ---------------------------------------------------------------------------
# Orchestration types
# ---------------------------------------------------------------------------


class OrchestratorPhase(Enum):
    """High-level phases of the COHN orchestration."""
    IDLE = auto()
    BLE_SCANNING = auto()
    BLE_CONNECTING = auto()
    PROVISIONING = auto()
    COHN_DISCOVERING = auto()
    COHN_CONNECTING = auto()
    COHN_STREAMING = auto()
    COMPLETE = auto()
    FAILED = auto()
    CANCELLED = auto()


@dataclass
class OrchestratorStatus:
    """Full status of the COHN orchestration process.

    Published via callbacks for dashboard SSE consumption.
    """
    phase: OrchestratorPhase = OrchestratorPhase.IDLE
    progress_pct: int = 0           # 0-100 across all phases
    message: str = ""               # Human-readable status
    error: str = ""                 # Error detail if phase == FAILED
    camera_name: str = ""           # BLE name of the camera
    camera_address: str = ""        # BLE address
    wifi_ssid: str = ""             # Target WiFi SSID
    camera_ip: str = ""             # Camera IP after provisioning
    transport_state: str = ""       # COHNTransport state name
    elapsed_s: float = 0.0          # Total elapsed seconds

    def to_dict(self) -> dict:
        """Serialize to dict for JSON/SSE."""
        return {
            "phase": self.phase.name,
            "progress_pct": self.progress_pct,
            "message": self.message,
            "error": self.error,
            "camera_name": self.camera_name,
            "camera_address": self.camera_address,
            "wifi_ssid": self.wifi_ssid,
            "camera_ip": self.camera_ip,
            "transport_state": self.transport_state,
            "elapsed_s": round(self.elapsed_s, 1),
        }


# Callback type: called with OrchestratorStatus on each phase/progress change
StatusCallback = Callable[[OrchestratorStatus], None]


# ---------------------------------------------------------------------------
# Timeouts and retry config
# ---------------------------------------------------------------------------

PROVISION_TIMEOUT_S = 60.0

MAX_COHN_CONNECT_RETRIES = 3
RETRY_DELAY_S = 2.0


# ---------------------------------------------------------------------------
# COHNOrchestrator
# ---------------------------------------------------------------------------


class COHNOrchestrator:
    """Sets a camera up over Bluetooth, then checks that it is reachable over Wi-Fi."""

    def __init__(self) -> None:
        self._status = OrchestratorStatus()
        self._callbacks: list[StatusCallback] = []
        self._cancelled = False
        self._start_time: float = 0.0
        self._provisioning_service: Any = None
        self._transport: Any = None  # COHNTransport
        self._access_refused = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def provision_and_connect(
        self,
        wifi_ssid: str,
        wifi_password: str,
        camera_serial: str = "",
        ble_mac: str | None = None,
        on_status: StatusCallback | None = None,
    ) -> Any:
        """Set the camera up over Bluetooth, then connect to it over Wi-Fi.

        Args:
            wifi_ssid: Home WiFi network SSID.
            wifi_password: Home WiFi network password.
            camera_serial: Last four digits of the serial number, if known.
            ble_mac: Bluetooth address. None for the nearest camera.
            on_status: Callback for status updates (for dashboard SSE).

        Returns:
            COHNTransport instance in CONNECTED state, or None on failure.
        """
        if on_status:
            self._callbacks.append(on_status)

        self._cancelled = False
        self._start_time = time.monotonic()

        try:
            transport = None
            for renew in (False, True):
                credentials = await self._phase_provision(
                    wifi_ssid=wifi_ssid,
                    wifi_password=wifi_password,
                    camera_serial=camera_serial,
                    ble_mac=ble_mac,
                    renew=renew,
                )

                if credentials is None:
                    if self._cancelled:
                        return self._fail_cancelled()
                    if self._status.phase != OrchestratorPhase.FAILED:
                        self._fail("The setup failed")
                    return None

                if self._cancelled:
                    return self._fail_cancelled()

                self._access_refused = False
                transport = await self._phase_cohn_connect(credentials, last=renew)
                if transport is not None or not self._access_refused:
                    break
                log.info("The camera's existing access does not work, asking for a new one")

            if transport is None:
                if self._status.phase not in (OrchestratorPhase.FAILED, OrchestratorPhase.CANCELLED):
                    self._fail("Failed to connect via COHN")
                return None

            # Done!
            self._update_status(
                OrchestratorPhase.COMPLETE, 100,
                "The camera is set up and reachable over Wi\u2011Fi",
            )
            self._transport = transport
            return transport

        except asyncio.CancelledError:
            return self._fail_cancelled()
        except Exception as e:
            log.error("COHN orchestration failed: %s", e, exc_info=True)
            self._fail(f"Unexpected error: {e}")
            return None
        finally:
            self._provisioning_service = None
            if on_status and on_status in self._callbacks:
                self._callbacks.remove(on_status)

    async def connect_with_credentials(
        self,
        credentials: Any,
        on_status: StatusCallback | None = None,
    ) -> Any:
        """Connect to COHN using previously stored credentials.

        Skips BLE provisioning entirely — goes straight to COHN transport.
        Used when credentials are already saved in open-gopro's cohn_db.

        Args:
            credentials: COHNCredentials or CohnInfo from previous provisioning.
            on_status: Callback for status updates.

        Returns:
            COHNTransport instance in CONNECTED state, or None on failure.
        """
        if on_status:
            self._callbacks.append(on_status)

        self._cancelled = False
        self._start_time = time.monotonic()

        try:
            self._status.camera_ip = getattr(credentials, "ip_address", "")
            self._status.wifi_ssid = getattr(credentials, "ssid", "")

            transport = await self._phase_cohn_connect(credentials)
            if transport is None:
                if self._status.phase != OrchestratorPhase.FAILED:
                    self._fail("Failed to connect via COHN")
                return None

            self._update_status(
                OrchestratorPhase.COMPLETE, 100,
                f"COHN connected at {self._status.camera_ip}",
            )
            self._transport = transport
            return transport

        except Exception as e:
            log.error("COHN connect with credentials failed: %s", e, exc_info=True)
            self._fail(f"Connection failed: {e}")
            return None
        finally:
            if on_status and on_status in self._callbacks:
                self._callbacks.remove(on_status)

    def cancel(self) -> None:
        """Request cancellation of the orchestration."""
        self._cancelled = True
        log.info("COHN orchestration cancellation requested")

        # Cancel provisioning service if active
        if self._provisioning_service is not None:
            self._provisioning_service.cancel()

    @property
    def status(self) -> OrchestratorStatus:
        """Current orchestration status."""
        return self._status

    @property
    def transport(self) -> Any:
        """The COHN transport after successful orchestration (or None)."""
        return self._transport

    @property
    def is_active(self) -> bool:
        """True if orchestration is currently in progress."""
        return self._status.phase not in (
            OrchestratorPhase.IDLE,
            OrchestratorPhase.COMPLETE,
            OrchestratorPhase.FAILED,
            OrchestratorPhase.CANCELLED,
        )

    # ------------------------------------------------------------------
    # Phases
    # ------------------------------------------------------------------

    async def _phase_provision(
        self, wifi_ssid: str, wifi_password: str, camera_serial: str = "", ble_mac: str | None = None,
        renew: bool = False,
    ) -> Any:
        """Set the camera up over Bluetooth. Returns COHNCredentials or None."""
        from gomaxwebcam.provisioning import (
            BLEProvisioningService,
            ProvisionPhase,
            ProvisionProgress,
        )

        service = self._provisioning_service = BLEProvisioningService()
        self._status.wifi_ssid = wifi_ssid
        phases = {
            ProvisionPhase.BLE_SCANNING: OrchestratorPhase.BLE_SCANNING,
            ProvisionPhase.BLE_CONNECTING: OrchestratorPhase.BLE_CONNECTING,
        }

        def _on_progress(progress: ProvisionProgress) -> None:
            if progress.camera_serial:
                self._status.camera_name = f"GoPro {progress.camera_serial}"
            if progress.phase == ProvisionPhase.FAILED:
                if not self._cancelled:
                    self._fail(progress.error or progress.message)
                return
            self._update_status(
                phases.get(progress.phase, OrchestratorPhase.PROVISIONING),
                int(progress.progress_pct * 0.6),
                progress.message,
            )

        credentials = await service.provision(
            wifi_ssid=wifi_ssid, wifi_password=wifi_password, ble_address=ble_mac,
            camera_serial=camera_serial, on_progress=_on_progress,
            provision_timeout=PROVISION_TIMEOUT_S, renew=renew,
        )
        if credentials is not None:
            self._status.camera_ip = credentials.ip_address
        return credentials

    async def _phase_cohn_connect(self, credentials: Any, last: bool = True) -> Any:
        """Connect over Wi-Fi. Returns a connected COHNTransport or None.

        The camera announces its address a moment before it answers there, so
        the first attempts may fail. Unless this is the last try, refused access
        is not reported as a failure but left in _access_refused.
        """
        from gomaxwebcam.transport.cohn import COHNTransport

        self._status.camera_ip = credentials.ip_address
        self._status.wifi_ssid = getattr(credentials, "ssid", "") or self._status.wifi_ssid
        transport = COHNTransport(
            ip_address=credentials.ip_address,
            username=credentials.username,
            password=credentials.password,
            certificate=credentials.certificate,
        )
        for attempt in range(1, MAX_COHN_CONNECT_RETRIES + 1):
            self._update_status(
                OrchestratorPhase.COHN_CONNECTING, 65 + 10 * (attempt - 1),
                "Connecting to the camera over Wi\u2011Fi\u2026",
            )
            connected = await transport.discover() and await transport.connect()
            if self._cancelled:
                break
            if connected:
                self._status.transport_state = "CONNECTED"
                return transport
            if transport.credentials_invalid is True and not last:
                self._access_refused = True
                await transport.disconnect()
                return None
            if attempt < MAX_COHN_CONNECT_RETRIES:
                await asyncio.sleep(RETRY_DELAY_S * attempt)
        await transport.disconnect()
        if self._cancelled:
            return self._fail_cancelled()
        self._fail(
            "The camera is on your Wi\u2011Fi, but this PC cannot reach it. Is the PC on the same network? "
            f"({transport.stats.last_error or 'no answer'})"
        )
        return None

    # ------------------------------------------------------------------
    # Status management
    # ------------------------------------------------------------------

    def _update_status(
        self,
        phase: OrchestratorPhase,
        progress_pct: int,
        message: str,
    ) -> None:
        """Update status and notify all callbacks."""
        elapsed = time.monotonic() - self._start_time if self._start_time else 0.0

        self._status = OrchestratorStatus(
            phase=phase,
            progress_pct=progress_pct,
            message=message,
            camera_name=self._status.camera_name,
            camera_address=self._status.camera_address,
            wifi_ssid=self._status.wifi_ssid,
            camera_ip=self._status.camera_ip,
            transport_state=self._status.transport_state,
            elapsed_s=elapsed,
        )

        log.info("[COHN Orchestrator] %d%% - %s (%.1fs)", progress_pct, message, elapsed)
        self._notify_callbacks()

    def _fail(self, error_msg: str) -> None:
        """Set orchestration to FAILED and notify callbacks."""
        elapsed = time.monotonic() - self._start_time if self._start_time else 0.0

        self._status = OrchestratorStatus(
            phase=OrchestratorPhase.FAILED,
            progress_pct=self._status.progress_pct,
            message=f"Failed: {error_msg}",
            error=error_msg,
            camera_name=self._status.camera_name,
            camera_address=self._status.camera_address,
            wifi_ssid=self._status.wifi_ssid,
            camera_ip=self._status.camera_ip,
            transport_state=self._status.transport_state,
            elapsed_s=elapsed,
        )

        log.error("[COHN Orchestrator] FAILED: %s", error_msg)
        self._notify_callbacks()

    def _fail_cancelled(self) -> None:
        """Set orchestration to CANCELLED and notify callbacks."""
        elapsed = time.monotonic() - self._start_time if self._start_time else 0.0

        self._status = OrchestratorStatus(
            phase=OrchestratorPhase.CANCELLED,
            progress_pct=self._status.progress_pct,
            message="Provisioning cancelled by user",
            camera_name=self._status.camera_name,
            camera_address=self._status.camera_address,
            wifi_ssid=self._status.wifi_ssid,
            camera_ip=self._status.camera_ip,
            elapsed_s=elapsed,
        )

        log.info("[COHN Orchestrator] Cancelled by user")
        self._notify_callbacks()
        return None

    def _notify_callbacks(self) -> None:
        """Fire all registered status callbacks."""
        for cb in self._callbacks:
            try:
                cb(self._status)
            except Exception:
                log.exception("Error in orchestrator status callback")
