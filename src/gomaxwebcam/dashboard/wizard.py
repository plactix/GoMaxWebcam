"""
dashboard/wizard.py — Server side of the Wi-Fi setup wizard.

  Step 1: POST /api/wizard/scan       Search for cameras over Bluetooth
  Step 2: POST /api/wizard/select     Choose one
  Step 3: POST /api/wizard/provision  Set it up, in the background
  Step 4: POST /api/wizard/confirm    Start using it

  GET /api/wizard/progress (SSE) and /api/wizard/status report step 3, and
  POST /api/wizard/cancel stops it.

The work itself is done by transport/cohn_orchestrator.py.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, AsyncGenerator, Optional

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from gomaxwebcam.dashboard.wizard_models import (
    BLEScanRequest,
    BLEScanResponse,
    CameraSelectRequest,
    CameraSelectResponse,
    ConfirmResponse,
    DiscoveredCamera,
    ProvisionRequest,
    ProvisionResponse,
    WizardCancelResponse,
    WizardPhase,
    WizardStatus,
)
from gomaxwebcam.events import Event, EventBus, EventType

log = logging.getLogger("gomaxwebcam.dashboard.wizard")


# ---------------------------------------------------------------------------
# Wizard state (module-level singleton, attached to app state on include)
# ---------------------------------------------------------------------------


class WizardState:
    """Holds the current state of the setup wizard.

    Attached to app.state.wizard for access from endpoints.
    Manages the lifecycle of BLE scanning and COHN provisioning.
    Publishes wizard events to the system EventBus for other components.
    """

    def __init__(self, event_bus: Optional[EventBus] = None) -> None:
        self.status = WizardStatus()
        self.discovered_cameras: list[DiscoveredCamera] = []
        self.selected_camera: Optional[DiscoveredCamera] = None
        self._orchestrator: Any = None  # COHNOrchestrator
        self._provision_task: Optional[asyncio.Task] = None
        self._progress_queues: list[asyncio.Queue] = []
        self._lock = asyncio.Lock()
        self._event_bus: Optional[EventBus] = event_bus

    def set_event_bus(self, bus: EventBus) -> None:
        """Attach an EventBus for publishing wizard events system-wide."""
        self._event_bus = bus

    def _notify_progress(self, status: WizardStatus) -> None:
        """Push a status update to all progress SSE subscribers and EventBus."""
        self.status = status
        for q in list(self._progress_queues):
            try:
                q.put_nowait(status)
            except asyncio.QueueFull:
                # Drop oldest and retry
                try:
                    q.get_nowait()
                    q.put_nowait(status)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

        # Also publish to EventBus for system-wide visibility
        if self._event_bus is not None:
            try:
                self._event_bus.publish(Event(
                    type=EventType.CONNECTION,
                    data={
                        "source": "wizard",
                        "phase": status.phase if isinstance(status.phase, str) else status.phase.value,
                        "progress_pct": status.progress_pct,
                        "message": status.message,
                        "camera_name": status.camera_name,
                        "camera_ip": status.camera_ip,
                    },
                ))
            except Exception:
                log.debug("Failed to publish wizard event to EventBus", exc_info=True)

    def subscribe_progress(self) -> asyncio.Queue:
        """Create a new progress subscription queue."""
        q: asyncio.Queue = asyncio.Queue(maxsize=50)
        self._progress_queues.append(q)
        return q

    def unsubscribe_progress(self, q: asyncio.Queue) -> None:
        """Remove a progress subscription queue."""
        if q in self._progress_queues:
            self._progress_queues.remove(q)

    def reset(self) -> None:
        """Reset wizard to initial state."""
        self.status = WizardStatus()
        self.discovered_cameras = []
        self.selected_camera = None
        self._orchestrator = None


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------


def _use_stored_credentials(request: Request) -> Any:
    """Let the app use the credentials the setup just saved, and return them."""
    from gomaxwebcam.transport.cohn_persistence import CohnCredentialStore

    stored = [c for c in CohnCredentialStore().list_cameras() if c.is_valid]
    if not stored:
        return None
    orch = getattr(request.app.state, "orchestrator", None)
    if orch is not None and hasattr(orch, "use_cohn_credentials"):
        orch.use_cohn_credentials(stored[-1])
    return stored[-1]


def create_wizard_router() -> APIRouter:
    """Create the wizard API router.

    Returns an APIRouter with all wizard endpoints.
    The router expects app.state.wizard (WizardState) and
    app.state.auth_token to be set.
    """
    router = APIRouter(prefix="/api/wizard", tags=["wizard"])

    # -- Step 1: Scan endpoint --

    @router.post("/scan", response_model=BLEScanResponse)
    async def wizard_scan(
        request: Request,
        body: BLEScanRequest,
    ) -> BLEScanResponse:
        """Step 1: Search for GoPro cameras. Answers when the search is over."""
        wizard: WizardState = request.app.state.wizard
        start_time = time.monotonic()

        wizard._notify_progress(WizardStatus(
            phase=WizardPhase.SCANNING,
            progress_pct=5,
            message="Scanning for GoPro cameras via Bluetooth...",
        ))

        try:
            import bleak  # noqa: F401  (a clear error if it is missing)

            from gomaxwebcam.ble.scanner import BLEScanner
            from gomaxwebcam.dashboard.app import release_bluetooth

            await release_bluetooth(request.app)
            scanner = BLEScanner()
            found = await scanner.scan_once(timeout=body.timeout_s)
            if scanner.last_error:
                raise RuntimeError(scanner.last_error)
            elapsed = time.monotonic() - start_time
            cameras = [
                DiscoveredCamera(
                    address=camera.address, name=camera.name, rssi=camera.rssi,
                    serial_suffix=camera.serial_suffix, model_hint="",
                )
                for camera in found
            ]

            # Sort by signal strength (strongest first)
            cameras.sort(key=lambda c: c.rssi, reverse=True)

            wizard.discovered_cameras = cameras

            if cameras:
                phase = WizardPhase.SCAN_COMPLETE
                msg = f"Found {len(cameras)} GoPro camera(s)"
            else:
                phase = WizardPhase.SCAN_COMPLETE
                msg = "No GoPro cameras found. Make sure camera is on and nearby."

            wizard._notify_progress(WizardStatus(
                phase=phase,
                progress_pct=10,
                message=msg,
                elapsed_s=round(elapsed, 1),
            ))

            return BLEScanResponse(
                cameras=cameras,
                scan_duration_s=round(elapsed, 1),
            )

        except ImportError:
            error = "Bluetooth (bleak) not installed — BLE scanning unavailable"
            log.error(error)
            wizard._notify_progress(WizardStatus(
                phase=WizardPhase.FAILED,
                message=error,
                error=error,
            ))
            return BLEScanResponse(
                scan_duration_s=round(time.monotonic() - start_time, 1),
                error=error,
            )

        except Exception as e:
            error = f"BLE scan failed: {e}"
            log.error(error, exc_info=True)
            wizard._notify_progress(WizardStatus(
                phase=WizardPhase.FAILED,
                message=error,
                error=error,
            ))
            return BLEScanResponse(
                scan_duration_s=round(time.monotonic() - start_time, 1),
                error=error,
            )

    # -- Step 2: Select/pair endpoint --

    @router.post("/select", response_model=CameraSelectResponse)
    async def wizard_select(
        request: Request,
        body: CameraSelectRequest,
    ) -> CameraSelectResponse:
        """Step 2: Select a discovered camera for COHN provisioning.

        Pairs the wizard session with a specific camera by BLE address.
        Must be called after a successful scan, or with a known address.
        The selected camera will be used in the subsequent provision step.
        """
        wizard: WizardState = request.app.state.wizard

        # Validate camera was discovered
        matching = [
            c for c in wizard.discovered_cameras
            if c.address == body.address
        ]

        if not matching:
            # Allow selecting by address even without a prior scan
            # (e.g., user knows the BLE address)
            if body.address:
                camera = DiscoveredCamera(
                    address=body.address,
                    name=body.name or f"GoPro ({body.address[:8]}...)",
                )
                wizard.selected_camera = camera
                log.info("Selected camera by address: %s", body.address)

                wizard._notify_progress(WizardStatus(
                    phase=WizardPhase.SCAN_COMPLETE,
                    progress_pct=15,
                    message=f"Selected {camera.name}",
                    camera_name=camera.name,
                    camera_address=camera.address,
                ))

                return CameraSelectResponse(
                    selected=True,
                    address=camera.address,
                    name=camera.name,
                )
            else:
                return CameraSelectResponse(
                    selected=False,
                    error="No camera address provided",
                )

        camera = matching[0]
        wizard.selected_camera = camera
        log.info("Selected camera: %s (%s)", camera.name, camera.address)

        wizard._notify_progress(WizardStatus(
            phase=WizardPhase.SCAN_COMPLETE,
            progress_pct=15,
            message=f"Selected {camera.name}",
            camera_name=camera.name,
            camera_address=camera.address,
        ))

        return CameraSelectResponse(
            selected=True,
            address=camera.address,
            name=camera.name,
        )

    # -- Step 3: Provision endpoint --

    @router.post("/provision", response_model=ProvisionResponse)
    async def wizard_provision(
        request: Request,
        body: ProvisionRequest,
    ) -> ProvisionResponse:
        """Step 3: Set the selected camera up, in the background."""
        wizard: WizardState = request.app.state.wizard

        # Check if already provisioning
        if (
            wizard._provision_task is not None
            and not wizard._provision_task.done()
        ):
            return ProvisionResponse(
                started=False,
                phase=WizardPhase.PROVISIONING,
                message="Provisioning already in progress",
                error="Provisioning already in progress",
            )

        # Determine camera address
        camera_address = body.camera_address
        camera_name = body.camera_name

        if not camera_address and wizard.selected_camera:
            camera_address = wizard.selected_camera.address
            camera_name = camera_name or wizard.selected_camera.name

        if not camera_address:
            return ProvisionResponse(
                started=False,
                phase=WizardPhase.FAILED,
                error="No camera selected. Run scan and select first.",
            )

        # Start provisioning in background
        async def _do_provision() -> None:
            try:
                from gomaxwebcam.transport.cohn_orchestrator import (
                    COHNOrchestrator,
                    OrchestratorPhase,
                    OrchestratorStatus,
                )

                orchestrator = COHNOrchestrator()
                wizard._orchestrator = orchestrator

                # Map orchestrator phases to wizard phases
                phase_map = {
                    OrchestratorPhase.IDLE: WizardPhase.IDLE,
                    OrchestratorPhase.BLE_SCANNING: WizardPhase.PROVISIONING,
                    OrchestratorPhase.BLE_CONNECTING: WizardPhase.PROVISIONING,
                    OrchestratorPhase.PROVISIONING: WizardPhase.PROVISIONING,
                    OrchestratorPhase.COHN_DISCOVERING: WizardPhase.PROVISIONING,
                    OrchestratorPhase.COHN_CONNECTING: WizardPhase.PROVISIONING,
                    OrchestratorPhase.COHN_STREAMING: WizardPhase.PROVISIONING,
                    OrchestratorPhase.COMPLETE: WizardPhase.COMPLETE,
                    OrchestratorPhase.FAILED: WizardPhase.FAILED,
                    OrchestratorPhase.CANCELLED: WizardPhase.CANCELLED,
                }

                # Track the COHN username from orchestrator status
                _cohn_username = ""

                def _on_status(orch_status: OrchestratorStatus) -> None:
                    nonlocal _cohn_username
                    wizard_phase = phase_map.get(
                        orch_status.phase, WizardPhase.PROVISIONING,
                    )
                    # Extract username from the camera_ip / transport info
                    # (populated when COHN credentials are retrieved)
                    if hasattr(orch_status, "camera_ip") and orch_status.camera_ip:
                        _cohn_username = getattr(orch_status, "_cohn_username", _cohn_username)

                    wizard._notify_progress(WizardStatus(
                        phase=wizard_phase,
                        progress_pct=orch_status.progress_pct,
                        message=orch_status.message,
                        error=orch_status.error,
                        camera_name=orch_status.camera_name or camera_name,
                        camera_address=orch_status.camera_address or camera_address,
                        wifi_ssid=orch_status.wifi_ssid or body.wifi_ssid,
                        camera_ip=orch_status.camera_ip,
                        elapsed_s=round(orch_status.elapsed_s, 1),
                        cohn_provisioned=(
                            orch_status.phase == OrchestratorPhase.COMPLETE
                        ),
                        cohn_username=_cohn_username,
                    ))

                match = re.search(r"(\d{4})$", camera_name.strip()) if camera_name else None
                serial = match.group(1) if match else ""
                transport = await orchestrator.provision_and_connect(
                    wifi_ssid=body.wifi_ssid,
                    wifi_password=body.wifi_password,
                    camera_serial=serial,
                    ble_mac=camera_address,
                    on_status=_on_status,
                )

                if transport is not None:
                    # That was only the check. The app connects by itself from here on
                    await transport.disconnect()
                else:
                    log.warning("COHN provisioning did not produce a transport")

            except Exception as e:
                log.error("Wizard provisioning failed: %s", e, exc_info=True)
                wizard._notify_progress(WizardStatus(
                    phase=WizardPhase.FAILED,
                    message=f"Provisioning failed: {e}",
                    error=str(e),
                    camera_name=camera_name,
                    camera_address=camera_address,
                    wifi_ssid=body.wifi_ssid,
                ))

        wizard._provision_task = asyncio.create_task(_do_provision())

        wizard._notify_progress(WizardStatus(
            phase=WizardPhase.PROVISIONING,
            progress_pct=5,
            message="Starting COHN provisioning...",
            camera_name=camera_name,
            camera_address=camera_address,
            wifi_ssid=body.wifi_ssid,
        ))

        return ProvisionResponse(
            started=True,
            phase=WizardPhase.PROVISIONING,
            message=f"Provisioning started for {camera_name or camera_address}",
        )

    # -- Cancel endpoint --

    @router.post("/cancel", response_model=WizardCancelResponse)
    async def wizard_cancel(
        request: Request,
    ) -> WizardCancelResponse:
        """Cancel an in-progress provisioning operation.

        Signals the orchestrator to stop and cleans up BLE resources.
        """
        wizard: WizardState = request.app.state.wizard

        if wizard._orchestrator is not None and hasattr(wizard._orchestrator, "cancel"):
            wizard._orchestrator.cancel()
            log.info("Wizard provisioning cancelled by user")

            wizard._notify_progress(WizardStatus(
                phase=WizardPhase.CANCELLED,
                message="Provisioning cancelled by user",
                camera_name=wizard.status.camera_name,
                camera_address=wizard.status.camera_address,
            ))

            return WizardCancelResponse(
                cancelled=True,
                message="Provisioning cancelled",
            )

        if (
            wizard._provision_task is not None
            and not wizard._provision_task.done()
        ):
            wizard._provision_task.cancel()
            log.info("Wizard provision task cancelled")

            wizard._notify_progress(WizardStatus(
                phase=WizardPhase.CANCELLED,
                message="Provisioning cancelled by user",
            ))

            return WizardCancelResponse(
                cancelled=True,
                message="Provisioning task cancelled",
            )

        return WizardCancelResponse(
            cancelled=False,
            message="No provisioning in progress to cancel",
        )

    # -- Step 4: Confirm and persist credentials --

    @router.post("/confirm", response_model=ConfirmResponse)
    async def wizard_confirm(
        request: Request,
    ) -> ConfirmResponse:
        """Step 4: Start using the camera that was just set up."""
        wizard: WizardState = request.app.state.wizard

        # Check if provisioning actually completed
        phase = wizard.status.phase
        if isinstance(phase, WizardPhase):
            phase = phase.value
        if phase != WizardPhase.COMPLETE and phase != "complete":
            return ConfirmResponse(
                confirmed=False,
                error="Provisioning has not completed yet. Current phase: " + str(phase),
                message="Run provisioning first (Step 3).",
            )

        creds = _use_stored_credentials(request)
        if creds is None:
            return ConfirmResponse(
                confirmed=False,
                error="The setup could not be saved on this PC. Try again.",
            )
        return ConfirmResponse(
            confirmed=True,
            camera_ip=creds.ip_address,
            cohn_username=creds.username,
            camera_serial=creds.camera_serial,
            message="The camera is ready for use over Wi\u2011Fi",
        )

    # -- Status snapshot endpoint --

    @router.get("/status", response_model=WizardStatus)
    async def wizard_status(
        request: Request,
    ) -> WizardStatus:
        """Return current wizard status as JSON.

        Single snapshot — use /api/wizard/progress for live SSE updates.
        """
        wizard: WizardState = request.app.state.wizard
        return wizard.status

    # -- Progress SSE endpoint --

    @router.get("/progress")
    async def wizard_progress(
        request: Request,
    ) -> StreamingResponse:
        """Server-Sent Events stream of wizard progress.

        Streams WizardStatus updates as SSE events in real-time.
        Each event is a complete status snapshot.

        SSE format:
            event: wizard_progress
            data: {"phase": "provisioning", "progress_pct": 45, ...}
        """
        wizard: WizardState = request.app.state.wizard

        async def event_generator() -> AsyncGenerator[str, None]:
            q = wizard.subscribe_progress()
            try:
                # Send current status immediately
                import json
                current = wizard.status.model_dump()
                yield f"event: wizard_progress\ndata: {json.dumps(current)}\n\n"

                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        status = await asyncio.wait_for(q.get(), timeout=30.0)
                        data = status.model_dump()
                        yield f"event: wizard_progress\ndata: {json.dumps(data)}\n\n"

                        # Stop streaming after terminal states
                        if status.phase in (
                            WizardPhase.COMPLETE,
                            WizardPhase.FAILED,
                            WizardPhase.CANCELLED,
                        ):
                            break
                    except asyncio.TimeoutError:
                        # Send keepalive
                        yield ": keepalive\n\n"
            except Exception:
                log.debug("Wizard progress SSE client disconnected")
            finally:
                wizard.unsubscribe_progress(q)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router
