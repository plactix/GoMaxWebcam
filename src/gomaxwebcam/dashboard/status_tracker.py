"""
dashboard/status_tracker.py — Camera status aggregation for SSE events.

CameraStatusTracker aggregates state from the Transport and FramePipeline
into a single CameraStatus dataclass. It runs periodic polling and notifies
SSE subscribers whenever the status changes.

The tracker is decoupled from the Transport/Pipeline via a simple polling
interface — no subclassing or callbacks required. This makes it easy to
test with mocks.

Thread safety:
    - _current is protected by _lock (read from SSE endpoint, written by poll)
    - _subscribers is an asyncio.Queue per listener, safe for async iteration
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict, dataclass
from typing import Any, Optional

from gomaxwebcam.config import VideoSection

log = logging.getLogger("gomaxwebcam.dashboard.status")

#: Seconds without a frame before the dashboard says the picture is missing
NO_VIDEO_AFTER_S = 5.0


@dataclass(frozen=True)
class CameraStatus:
    """Snapshot of camera status for SSE broadcast.

    All fields are JSON-serializable primitives.
    """
    # Transport
    transport_type: str = "none"           # "USB", "COHN", "WiFi AP", "none"
    connection_state: str = "DISCONNECTED" # TransportState name
    camera_model: str = ""                 # e.g. "GoPro@172.20.10.1"
    camera_serial: str = ""

    # Battery (from camera status queries; -1 = unknown)
    battery_level: int = -1

    # Pipeline
    pipeline_state: str = "STOPPED"        # PipelineState name
    is_frozen: bool = False

    # Stats
    decoder_fps: float = 0.0
    vcam_fps: float = 0.0
    decoder_frames: int = 0
    vcam_frames: int = 0
    uptime_s: float = 0.0
    keepalives_sent: int = 0
    keepalives_failed: int = 0
    last_error: str = ""

    # Frame metrics (v1 parity: latency, jitter, drop rate, health)
    last_decode_ms: float = 0.0     # Most recent frame decode time
    avg_decode_ms: float = 0.0      # Rolling average decode time
    avg_jitter_ms: float = 0.0      # Average inter-frame jitter
    drop_rate: float = 0.0          # Fraction of frames dropped
    pipeline_health: str = "unknown" # HealthStatus: healthy/degraded/unhealthy/unknown

    # What the user should know beyond the raw states
    searching: bool = False              # Not connected, retrying by itself
    camera_present: Optional[bool] = None  # GoPro on USB (None = unknown)
    off: bool = False                    # The user turned the webcam off
    control_over: str = ""               # Connection used for commands while it is off
    switching: bool = False              # Another connection is taking over
    connection_note: str = ""            # About the other connection, while live
    paused: bool = False
    hidden: bool = False
    has_video: bool = True               # The stream has delivered a frame
    no_video: bool = False               # Frames have been missing for a while
    output_available: Optional[bool] = None  # A virtual camera is open
    output_device: str = ""              # Its name in other apps
    supported_resolutions: tuple[str, ...] = ()  # Empty = the camera did not say
    supported_fovs: tuple[str, ...] = ()

    # Timestamp (monotonic, for change detection)
    timestamp: float = 0.0

    def to_sse_data(self) -> str:
        """Serialize to JSON string for SSE data field.

        Includes computed ``state_label``, ``state_hint``, ``ui_state``, and
        ``camera_model_display`` fields so the frontend can display
        human-readable status text without additional translation logic.
        """
        return json.dumps(self.to_dict(), default=str)

    def to_dict(self) -> dict:
        """All fields plus the texts shown in the dashboard."""
        from gomaxwebcam.dashboard.status_labels import (
            compute_status_info,
            friendly_camera_model,
        )

        data = asdict(self)
        data.update(compute_status_info(
            self.connection_state,
            self.pipeline_state,
            self.last_error,
            self.is_frozen,
            camera_present=self.camera_present,
            searching=self.searching,
            off=self.off,
            paused=self.paused,
            hidden=self.hidden,
            has_video=self.has_video,
            no_video=self.no_video,
            output_available=self.output_available,
            output_device=self.output_device,
            switching=self.switching,
        ))
        if self.connection_note and data["ui_state"] == "streaming":
            data["state_hint"] = f"{data['state_hint']} {self.connection_note}".strip()
        data["camera_model_display"] = friendly_camera_model(self.camera_model)
        return data

    def has_changed(self, other: CameraStatus) -> bool:
        """Check if status has meaningfully changed (ignoring timestamp)."""
        # Compare all fields except timestamp
        d1 = asdict(self)
        d2 = asdict(other)
        d1.pop("timestamp", None)
        d2.pop("timestamp", None)
        return d1 != d2


def _names(codes: dict[str, int], transport: Any, attribute: str) -> tuple[str, ...]:
    """The setting names the camera supports; empty when it did not say."""
    supported = getattr(transport, attribute, None)
    if not isinstance(supported, list):
        return ()
    return tuple(name for name, code in codes.items() if code in supported)


def _connection_note(manager: Any) -> str:
    """What to say about the connection that is not in use."""
    if manager.active_transport_name == "USB":
        return {
            "ready": "Wi\u2011Fi is ready too, so you can unplug the cable.",
            "preparing": "Getting Wi\u2011Fi ready, so that you can unplug the cable.",
        }.get(getattr(manager, "wifi_standby", ""), "")
    if getattr(manager, "usb_silent", False) is True:
        return (
            "The USB cable is plugged in, but the camera does not answer over it, so Wi\u2011Fi stays in use. "
            "Unplug the cable, wait a few seconds and plug it in again."
        )
    return ""


class CameraStatusTracker:
    """Aggregates transport + pipeline status and broadcasts via SSE.

    Usage:
        tracker = CameraStatusTracker()
        tracker.set_transport(transport)
        tracker.set_pipeline(pipeline)

        # Start polling (call from asyncio loop)
        await tracker.start(poll_interval=1.0)

        # In SSE endpoint:
        async for status in tracker.subscribe():
            yield status.to_sse_data()

        # Shutdown
        await tracker.stop()

    For testing without real transport/pipeline, use update_status() directly.
    """

    def __init__(self) -> None:
        self._transport: Any = None
        self._pipeline: Any = None
        self._current = CameraStatus()
        self._lock = asyncio.Lock()
        self._subscribers: list[asyncio.Queue[CameraStatus]] = []
        self._poll_task: Optional[asyncio.Task] = None
        self._battery_level: int = -1
        self._running = False
        self._manager: Any = None
        self._camera_manager: Any = None

    # -- Configuration --

    def set_transport(self, transport: Any) -> None:
        """Set the active transport for status polling."""
        self._transport = transport

    def set_sources(self, transport_manager: Any, camera_manager: Any) -> None:
        """Follow the managers, so the status is right between connections too."""
        self._manager = transport_manager
        self._camera_manager = camera_manager

    def set_pipeline(self, pipeline: Any) -> None:
        """Set the active pipeline for status polling."""
        self._pipeline = pipeline

    def set_battery_level(self, level: int) -> None:
        """Update battery level from external source (e.g. BLE notification)."""
        self._battery_level = level

    # -- Current status --

    @property
    def current(self) -> CameraStatus:
        """Return the latest status snapshot (non-blocking read)."""
        return self._current

    async def update_status(self, status: CameraStatus) -> None:
        """Manually set the current status and notify subscribers.

        Useful for testing or when status comes from external sources.
        """
        old = self._current
        self._current = status

        if status.has_changed(old):
            await self._notify_subscribers(status)

    # -- Polling lifecycle --

    async def start(self, poll_interval: float = 1.0) -> None:
        """Start periodic status polling.

        Args:
            poll_interval: Seconds between polls (default 1.0).
        """
        if self._running:
            return
        self._running = True
        self._poll_task = asyncio.create_task(
            self._poll_loop(poll_interval),
            name="status-tracker-poll",
        )
        log.info("Status tracker started (poll_interval=%.1fs)", poll_interval)

    async def stop(self) -> None:
        """Stop polling and clean up subscribers."""
        self._running = False
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

        # Signal all subscribers to stop
        for q in self._subscribers:
            try:
                q.put_nowait(None)  # type: ignore[arg-type]
            except asyncio.QueueFull:
                pass
        self._subscribers.clear()
        log.info("Status tracker stopped")

    # -- SSE subscription --

    def subscribe(self) -> _StatusSubscription:
        """Create a new SSE subscription.

        Returns an async iterator that yields CameraStatus objects.
        The subscription is automatically cleaned up when the iterator exits.

        Usage:
            async for status in tracker.subscribe():
                yield f"data: {status.to_sse_data()}\\n\\n"
        """
        q: asyncio.Queue[CameraStatus | None] = asyncio.Queue(maxsize=16)
        self._subscribers.append(q)

        # Send current status immediately so the client doesn't start blank
        try:
            q.put_nowait(self._current)
        except asyncio.QueueFull:
            pass

        return _StatusSubscription(q, self._subscribers)

    @property
    def subscriber_count(self) -> int:
        """Number of active SSE subscribers."""
        return len(self._subscribers)

    # -- Internal --

    async def _poll_loop(self, interval: float) -> None:
        """Periodically poll transport/pipeline and broadcast changes."""
        while self._running:
            try:
                status = self._collect_status()
                old = self._current
                self._current = status

                if status.has_changed(old):
                    await self._notify_subscribers(status)

            except Exception:
                log.exception("Error in status poll")

            await asyncio.sleep(interval)

    def _collect_status(self) -> CameraStatus:
        """Build a CameraStatus from current transport + pipeline state."""
        transport_type = "none"
        connection_state = "DISCONNECTED"
        camera_model = ""
        camera_serial = ""
        keepalives_sent = 0
        keepalives_failed = 0
        last_error = ""

        searching = off = switching = False
        connection_note = control_over = ""
        camera_present = None
        resolutions: tuple[str, ...] = ()
        fovs: tuple[str, ...] = ()
        manager_state = getattr(getattr(self._manager, "state", None), "name", "")
        if manager_state:
            searching = manager_state in ("IDLE", "RECOVERING", "FAILING_OVER")
            camera_present = self._manager.camera_present
            off = getattr(self._manager, "suspended", False) is True
            if off:
                control_over = next(
                    (n for n, t in self._manager.registered_transports.items() if t.is_connected), "")
            active = self._manager.active_transport
            if active is not None:
                self._transport = active
                switching = manager_state == "FAILING_OVER"
                connection_note = _connection_note(self._manager)
            else:
                self._transport = None
                switching = getattr(self._manager, "wifi_standby", "") == "preparing"
                usb = self._manager.registered_transports.get("USB")
                if usb is not None:
                    if camera_present is None and getattr(usb, "camera_ip", None):
                        camera_present = True
                    last_error = usb.stats.last_error or "" if camera_present else ""

        if self._transport is not None:
            transport_type = getattr(self._transport, "name", "unknown")
            state = getattr(self._transport, "state", None)
            connection_state = state.name if state else "UNKNOWN"
            codes = getattr(self._transport, "supported_resolutions", None)
            names = getattr(self._transport, "resolution_names", None)
            resolutions = tuple(
                VideoSection.resolution_name(code, names.get(code, "") if isinstance(names, dict) else "")
                for code in codes
            ) if isinstance(codes, list) else ()
            fovs = _names(VideoSection._FOV_CODES, self._transport, "supported_fovs")
            stats = getattr(self._transport, "stats", None)
            if stats:
                camera_model = getattr(stats, "camera_model", "") or ""
                camera_serial = getattr(stats, "camera_serial", "") or ""
                keepalives_sent = getattr(stats, "keepalives_sent", 0)
                keepalives_failed = getattr(stats, "keepalives_failed", 0)
                last_error = getattr(stats, "last_error", "") or ""

        pipeline_state = "STOPPED"
        is_frozen = False
        decoder_fps = 0.0
        vcam_fps = 0.0
        decoder_frames = 0
        vcam_frames = 0
        uptime_s = 0.0
        last_decode_ms = 0.0
        avg_decode_ms = 0.0
        avg_jitter_ms = 0.0
        drop_rate = 0.0
        pipeline_health = "unknown"
        battery_level = self._battery_level
        if self._camera_manager is not None and self._transport is not None:
            level = getattr(self._camera_manager, "battery_level", -1)
            battery_level = level if isinstance(level, int) else -1
        paused = hidden = no_video = False
        has_video = True
        output_available: Optional[bool] = None
        output_device = ""

        if self._pipeline is not None:
            p_state = getattr(self._pipeline, "state", None)
            pipeline_state = p_state.name if p_state else "UNKNOWN"
            is_frozen = getattr(self._pipeline, "is_frozen", False)

            paused = getattr(self._pipeline, "is_paused", False) is True
            hidden = getattr(self._pipeline, "is_hidden", False) is True
            has_video = getattr(self._pipeline, "has_video", True) is not False
            silent = getattr(self._pipeline, "seconds_without_video", 0.0)
            if isinstance(silent, (int, float)):
                no_video = silent >= NO_VIDEO_AFTER_S
            problem = getattr(self._pipeline, "last_error", "")
            if no_video and isinstance(problem, str) and problem:
                last_error = problem
            available = getattr(self._pipeline, "output_available", None)
            output_available = available if isinstance(available, bool) else None
            device = getattr(self._pipeline, "output_device", "")
            output_device = device if isinstance(device, str) else ""

            get_stats = getattr(self._pipeline, "get_stats", None)
            if get_stats:
                try:
                    ps = get_stats()
                    decoder_fps = getattr(ps, "decoder_fps", 0.0)
                    vcam_fps = getattr(ps, "vcam_fps", 0.0)
                    decoder_frames = getattr(ps, "decoder_frames", 0)
                    vcam_frames = getattr(ps, "vcam_frames", 0)
                    uptime_s = getattr(ps, "uptime_s", 0.0)
                    # Frame metrics
                    last_decode_ms = getattr(ps, "last_decode_ms", 0.0)
                    avg_decode_ms = getattr(ps, "avg_decode_ms", 0.0)
                    avg_jitter_ms = getattr(ps, "avg_jitter_ms", 0.0)
                    drop_rate = getattr(ps, "drop_rate", 0.0)
                    pipeline_health = getattr(ps, "health", "unknown")
                except Exception:
                    pass

        return CameraStatus(
            transport_type=transport_type,
            connection_state=connection_state,
            camera_model=camera_model,
            camera_serial=camera_serial,
            battery_level=battery_level,
            pipeline_state=pipeline_state,
            is_frozen=is_frozen,
            decoder_fps=round(decoder_fps, 1),
            vcam_fps=round(vcam_fps, 1),
            decoder_frames=decoder_frames,
            vcam_frames=vcam_frames,
            uptime_s=round(uptime_s, 1),
            keepalives_sent=keepalives_sent,
            keepalives_failed=keepalives_failed,
            last_error=last_error,
            last_decode_ms=round(last_decode_ms, 2),
            avg_decode_ms=round(avg_decode_ms, 2),
            avg_jitter_ms=round(avg_jitter_ms, 2),
            drop_rate=round(drop_rate, 4),
            pipeline_health=pipeline_health,
            searching=searching,
            off=off,
            switching=switching,
            connection_note=connection_note,
            control_over=control_over,
            camera_present=camera_present,
            paused=paused,
            hidden=hidden,
            has_video=has_video,
            no_video=no_video,
            output_available=output_available,
            output_device=output_device,
            supported_resolutions=resolutions,
            supported_fovs=fovs,
            timestamp=time.monotonic(),
        )

    async def _notify_subscribers(self, status: CameraStatus) -> None:
        """Push status to all active subscriber queues."""
        dead: list[asyncio.Queue] = []
        for q in self._subscribers:
            try:
                # Non-blocking: drop oldest if full (backpressure)
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(status)
            except Exception:
                dead.append(q)

        for q in dead:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass


class _StatusSubscription:
    """Async iterator for SSE status events.

    Automatically removes itself from the subscriber list on exit.
    """

    def __init__(
        self,
        queue: asyncio.Queue[CameraStatus | None],
        subscribers: list[asyncio.Queue],
    ):
        self._queue = queue
        self._subscribers = subscribers

    def __aiter__(self):
        return self

    async def __anext__(self) -> CameraStatus:
        item = await self._queue.get()
        if item is None:
            # Sentinel: tracker stopped or subscription cancelled
            self._cleanup()
            raise StopAsyncIteration
        return item

    def _cleanup(self) -> None:
        try:
            self._subscribers.remove(self._queue)
        except ValueError:
            pass
