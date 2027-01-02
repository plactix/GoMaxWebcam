"""
http_transport.py -- What the USB and COHN transports have in common.

Once a camera's address is known, both transports drive it the same way:
start the webcam stream, keep it alive, notice when the camera goes away, and
stop cleanly. Subclasses only differ in how they find and connect to a camera.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Optional

from gomaxwebcam.transport.base import StreamInfo, Transport, TransportState
from gomaxwebcam.transport.camera_http import CameraHttpClient, CameraHttpError, describe_webcam_error

log = logging.getLogger("gomaxwebcam.transport.http")

NO_ANSWER = "The camera stopped responding."

# Default ports
GOPRO_UDP_PORT = 8554

# Webcam resolution codes (matches open_gopro.models.streaming.WebcamResolution)
RES_480 = 4
RES_720 = 7
RES_1080 = 12

# Webcam FOV codes (matches open_gopro.models.streaming.WebcamFOV)
FOV_WIDE = 0
FOV_NARROW = 2
FOV_SUPERVIEW = 3
FOV_LINEAR = 4

# The documented codes. A camera that lists others can use those too.
ALLOWED_RESOLUTIONS = {RES_1080, RES_720, RES_480}
ALLOWED_FOVS = {FOV_WIDE, FOV_NARROW, FOV_SUPERVIEW, FOV_LINEAR}

# Resolution → (width, height) mapping
_RES_DIMENSIONS: dict[int, tuple[int, int]] = {
    RES_1080: (1920, 1080),
    RES_720: (1280, 720),
    RES_480: (854, 480),
}


def resolution_size(code: int, name: str = "") -> tuple[int, int]:
    """Picture size of a resolution code, from the camera's own name for an unknown one."""
    if code in _RES_DIMENSIONS:
        return _RES_DIMENSIONS[code]
    match = re.match(r"(\d+(?:\.\d+)?)\s*(k?)", name.lower())
    if match is None:
        return 1920, 1080
    number = float(match[1])
    if match[2]:
        return {2.7: (2704, 1520), 4.0: (3840, 2160), 5.3: (5312, 2988)}.get(
            number, (round(number * 480) * 2, round(number * 270) * 2))
    return round(number * 8 / 9) * 2, round(number / 2) * 2


# Timeouts
CONNECT_TIMEOUT_S = 15
STREAM_START_TIMEOUT_S = 20
HEALTH_CHECK_TIMEOUT_S = 5
KEEPALIVE_INTERVAL_S = 2.5

# Disconnect detection
MAX_CONSECUTIVE_FAILURES = 3  # Consecutive failed health checks before disconnect

# Status polling
WEBCAM_STATUS_POLL_INTERVAL_S = 0.5
WEBCAM_STATUS_POLL_MAX_S = 8.0


#: webcam/start errors that can be caused by the chosen resolution or view
SETTINGS_ERRORS = (2, 3, 6)

#: A camera that just left webcam mode refuses to start for a moment
RESTART_PAUSE_S = 0.5


def _is_sending(resp: Any) -> bool:
    """True when a webcam_status response says video is being sent."""
    status = getattr(getattr(resp, "data", None), "status", None)
    # HIGH_POWER_PREVIEW = 2, LOW_POWER_PREVIEW = 3
    return bool(resp.ok) and getattr(status, "value", status) in (2, 3)


class HttpTransport(Transport):
    """Shared behaviour of transports that control the camera over HTTP.

    Args:
        name: Transport name ("USB" or "COHN").
        udp_port: Local UDP port for the MPEG-TS stream.
        resolution: Webcam resolution code.
        fov: Webcam field-of-view code.
        keepalive_interval: Seconds between keep-alive pings.
        max_consecutive_failures: Failed pings before the camera counts as gone.
    """

    def __init__(
        self,
        name: str,
        udp_port: int = GOPRO_UDP_PORT,
        resolution: int = RES_1080,
        fov: int = FOV_WIDE,
        keepalive_interval: float = KEEPALIVE_INTERVAL_S,
        max_consecutive_failures: int = MAX_CONSECUTIVE_FAILURES,
    ) -> None:
        super().__init__(name=name)
        self._udp_port = udp_port
        self._resolution = resolution
        self._fov = fov
        self._keepalive_interval = keepalive_interval
        self._max_consecutive_failures = max_consecutive_failures

        # Camera connection: set while connected, cleared by disconnect()
        self._gopro: Any = None  # CameraHttpClient
        self._connected_at: float = 0.0
        self._keepalive_task: asyncio.Task | None = None
        self._consecutive_failures: int = 0

        #: Codes the connected camera offers; empty means unknown
        self.supported_resolutions: list[int] = []
        self.supported_fovs: list[int] = []
        #: What the camera calls its resolutions
        self.resolution_names: dict[int, str] = {}
        #: Resolution and view the camera really uses, which can differ from
        #: the chosen ones when it does not have those
        self.active_settings: tuple[int, int] = (resolution, fov)
        self._start_error: int = 0

    def configure_stream(self, resolution: int | None = None, fov: int | None = None) -> None:
        """Set the video settings used the next time the stream starts."""
        if resolution is not None:
            self._resolution = resolution
        if fov is not None:
            self._fov = fov

    async def _camera_is_gone(self) -> bool:
        """Quick check for a camera known to be gone, without waiting for pings.

        Subclasses override this when they have a faster signal than HTTP.
        """
        return False

    def _on_request_error(self, exc: Exception) -> None:
        """Hook called when a health check raises."""

    async def start_stream(self) -> Optional[StreamInfo]:
        """Start the MPEG-TS preview stream over HTTP.

        Sends webcam/start with the resolution and field of view, then polls
        until the camera reports that it is sending video. A failed start is
        retried once after resetting the camera's webcam mode.

        Returns StreamInfo on success, None on failure.
        """
        if self._state != TransportState.CONNECTED:
            log.error("Cannot start stream: not connected (state=%s)", self._state.name)
            return None

        if self._gopro is None:
            log.error("Cannot start stream: no camera connection")
            return None

        # Validate and clamp FOV
        if self._fov not in ALLOWED_FOVS:
            log.warning("FOV %d not in allowed set, defaulting to WIDE", self._fov)
            self._fov = FOV_WIDE

        log.info(
            "Starting webcam stream (res=%d, fov=%d, port=%d)",
            self._resolution, self._fov, self._udp_port,
        )

        try:
            if isinstance(self._gopro, CameraHttpClient):
                # Right after another connection let go of it, the camera refuses
                try:
                    await self._gopro.wait_until_ready()
                except CameraHttpError as e:
                    log.debug("Starting anyway: %s", e)
            await self._leave_active_webcam_session()
            await self._read_supported_settings()
            resolution, fov = self._usable_settings()

            error = await self._start_webcam(resolution, fov)
            if error:
                # A camera left in a stale webcam state recovers after a full exit.
                log.warning("Webcam start failed (%s); resetting and retrying once", error)
                await self._reset_webcam()
                await asyncio.sleep(RESTART_PAUSE_S)
                error = await self._start_webcam(resolution, fov)
            if error and self._start_error in SETTINGS_ERRORS:
                fallback = await self._start_with_other_settings(resolution, fov)
                if fallback is not None:
                    (resolution, fov), error = fallback, None
            if error:
                log.error("Could not start the webcam stream: %s", error)
                self._stats.last_error = error
                await self._reset_webcam()
                return None

            # Build stream info from resolution
            w, h = resolution_size(resolution, self.resolution_names.get(resolution, ""))
            info = StreamInfo(
                protocol="udp",
                host=self._bind_host(),
                port=self._udp_port,
                width=w,
                height=h,
                fps=30,
                codec="h264",
            )
            self._stream_info = info
            self.active_settings = (resolution, fov)
            self._stats.last_error = None
            self._set_state(TransportState.STREAMING)

            # Start keep-alive background task
            self._start_keepalive_task()

            log.info("Webcam stream started: udp port %d (%dx%d)", self._udp_port, w, h)
            return info

        except asyncio.TimeoutError:
            log.error("Stream start timed out after %ds", STREAM_START_TIMEOUT_S)
            self._stats.last_error = "Stream start timeout"
            return None
        except Exception as e:
            log.error("Failed to start stream: %s", e, exc_info=True)
            self._stats.last_error = str(e)
            return None

    async def _read_supported_settings(self) -> None:
        """Learn once per connection which settings the camera offers."""
        if self.supported_resolutions or self.supported_fovs:
            return
        try:
            command = self._gopro.http_command
            self.supported_resolutions, fovs = await command.supported_settings()
            self.resolution_names = dict(getattr(command, "resolution_names", {}))
            self.supported_fovs = [f for f in fovs if f in ALLOWED_FOVS]
        except Exception as e:
            log.debug("Reading supported settings failed (continuing): %r", e)

    def _usable_settings(self) -> tuple[int, int]:
        """The chosen settings, replaced where this camera lacks them.

        The user's choice is kept for the next camera that does have it.
        """
        resolution, fov = self._resolution, self._fov
        options = self.supported_resolutions or sorted(ALLOWED_RESOLUTIONS)
        if resolution not in options:
            resolution = (
                min(options, key=lambda r: abs(r - resolution))
                if resolution in ALLOWED_RESOLUTIONS or RES_1080 not in options else RES_1080
            )
            log.info("Camera has no resolution %d, using %d", self._resolution, resolution)
        if self.supported_fovs and fov not in self.supported_fovs:
            fov = FOV_WIDE if FOV_WIDE in self.supported_fovs else self.supported_fovs[0]
            log.info("Camera has no field of view %d, using %d", self._fov, fov)
        return resolution, fov

    async def _start_with_other_settings(self, resolution: int, fov: int) -> tuple[int, int] | None:
        """Find settings the camera does accept, so that a choice it cannot
        handle never leaves the user without a picture.

        Returns them once the stream runs, or None. The refused value counts as
        unsupported until the next connection.
        """
        for other in ((resolution, FOV_WIDE), (RES_1080, FOV_WIDE)):
            if other == (resolution, fov):
                continue
            await self._reset_webcam()
            await asyncio.sleep(RESTART_PAUSE_S)
            if await self._start_webcam(*other) is None:
                log.warning("The camera refused resolution %d with view %d; using %d and %d",
                            resolution, fov, *other)
                if other[0] == resolution:
                    options = self.supported_fovs or sorted(ALLOWED_FOVS)
                    self.supported_fovs = [f for f in options if f != fov]
                else:
                    options = self.supported_resolutions or sorted(ALLOWED_RESOLUTIONS)
                    self.supported_resolutions = [r for r in options if r != resolution]
                return other
        return None

    async def _start_webcam(self, resolution: int, fov: int) -> str | None:
        """Ask for the stream and wait until the camera is sending it.

        Returns None on success, otherwise a message describing the problem.
        """
        cmd = self._gopro.http_command
        resp = await cmd.webcam_start(
            resolution=resolution, fov=fov, port=self._udp_port, protocol="TS",
        )
        # Refusals come as HTTP 400 or 500 with the reason in the body
        code = getattr(resp.data, "error", None)
        value = getattr(code, "value", code)
        self._start_error = value if isinstance(value, int) else 0
        if value:
            return describe_webcam_error(code)
        if not resp.ok:
            return "The camera refused to start webcam mode."
        if _is_sending(resp):
            return None  # Current cameras answer only once video is running

        deadline = time.monotonic() + WEBCAM_STATUS_POLL_MAX_S
        while time.monotonic() < deadline:
            await asyncio.sleep(WEBCAM_STATUS_POLL_INTERVAL_S)
            try:
                if _is_sending(await cmd.webcam_status()):
                    return None
            except Exception as e:
                log.debug("Status poll error: %s", e)
        return "The camera did not start sending video in time."

    async def _leave_active_webcam_session(self) -> None:
        """End a stream left running by a previous session.

        The camera ignores a new port or resolution while it is streaming.
        """
        cmd = self._gopro.http_command
        try:
            if _is_sending(await cmd.webcam_status()):
                log.info("Camera is already streaming; stopping that stream first")
                await cmd.webcam_stop()
                await asyncio.sleep(WEBCAM_STATUS_POLL_INTERVAL_S)
        except Exception as e:
            log.debug("Webcam status before start failed (continuing): %s", e)

    async def _reset_webcam(self) -> None:
        """Stop the stream and leave webcam mode, ignoring failures."""
        for command in (self._gopro.http_command.webcam_stop, self._gopro.http_command.webcam_exit):
            try:
                await command()
            except Exception as e:
                log.debug("Webcam reset step failed: %s", e)

    def _bind_host(self) -> str:
        """Address to receive video on: every interface, or loopback only when
        the camera is a simulator on this PC."""
        host = getattr(self._gopro, "ip_address", None)
        return "127.0.0.1" if host in ("127.0.0.1", "localhost") else "0.0.0.0"

    async def stop_stream(self) -> None:
        """Stop the MPEG-TS preview stream over HTTP.

        The camera stays in webcam mode until disconnect(): right after leaving
        it, real cameras refuse to start again.
        """
        if self._state != TransportState.STREAMING:
            return

        log.info("Stopping webcam stream")
        self._stop_keepalive_task()

        if self._gopro is not None:
            try:
                await self._gopro.http_command.webcam_stop()
            except Exception as e:
                log.warning("Error stopping webcam: %s", e)

        self._stream_info = None
        self._set_state(TransportState.CONNECTED)
        log.info("Webcam stream stopped")

    async def disconnect(self) -> None:
        """Disconnect from the GoPro camera.

        Stops any active stream, cancels keep-alive, closes the
        connection, and resets all internal state.
        """
        if self._state == TransportState.STREAMING:
            await self.stop_stream()

        if self._gopro is not None:
            try:
                await self._gopro.http_command.webcam_exit()
            except Exception as e:
                log.debug("Leaving webcam mode failed: %r", e)
        await self.release()

    async def release(self) -> None:
        self._stop_keepalive_task()
        if self._gopro is not None:
            try:
                await self._gopro.close()
            except Exception as e:
                log.warning("Error closing the camera connection: %s", e)

        self._gopro = None
        self.supported_resolutions = []
        self.supported_fovs = []
        self._stream_info = None
        self._consecutive_failures = 0
        self._update_uptime()
        self._set_state(TransportState.DISCONNECTED)
        log.info("%s transport disconnected", self._name)

    async def keep_alive(self) -> bool:
        """Send a keep-alive ping using webcam/status.

        Returns True if the camera responded successfully.
        """
        if not self.is_connected or self._gopro is None:
            return False

        try:
            resp = await self._gopro.http_command.webcam_status()
            self._stats.keepalives_sent += 1
            if resp.ok:
                if self._stats.last_error == NO_ANSWER:
                    self._stats.last_error = ""
                return True
            else:
                self._stats.keepalives_failed += 1
                return False
        except Exception as e:
            log.warning("Keep-alive failed: %r", e)
            self._stats.keepalives_failed += 1
            self._stats.last_error = NO_ANSWER
            return False

    async def health_check(self) -> bool:
        """Check if the camera connection is healthy.

        When streaming, also verifies the webcam status matches
        expected streaming state (HIGH_POWER_PREVIEW or LOW_POWER_PREVIEW).
        """
        if not self.is_connected or self._gopro is None:
            return False

        try:
            resp = await self._gopro.http_command.webcam_status()
            if not resp.ok:
                return False

            if self._state == TransportState.STREAMING:
                if hasattr(resp.data, "status"):
                    st = resp.data.status
                    st_val = getattr(st, "value", st)
                    if st_val not in (2, 3):
                        log.warning(
                            "Health check: expected streaming but got status %s", st
                        )
                        return False
            return True
        except Exception as e:
            log.warning("Health check failed: %r", e)
            self._on_request_error(e)
            return False

    # ------------------------------------------------------------------
    # Public configuration
    # ------------------------------------------------------------------

    @property
    def gopro_handle(self) -> Any:
        return self._gopro

    @property
    def udp_port(self) -> int:
        return self._udp_port

    @udp_port.setter
    def udp_port(self, value: int) -> None:
        self._udp_port = value  # Used the next time the stream starts

    @property
    def resolution(self) -> int:
        return self._resolution

    @resolution.setter
    def resolution(self, value: int) -> None:
        if value not in ALLOWED_RESOLUTIONS:
            raise ValueError(f"Resolution {value} not allowed. Use one of {ALLOWED_RESOLUTIONS}")
        self._resolution = value

    @property
    def fov(self) -> int:
        return self._fov

    @fov.setter
    def fov(self, value: int) -> None:
        if value not in ALLOWED_FOVS:
            raise ValueError(f"FOV {value} not allowed. Use one of {ALLOWED_FOVS}")
        self._fov = value

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _start_keepalive_task(self) -> None:
        """Start background keep-alive + health-check loop.

        The loop sends periodic keep-alive pings and tracks consecutive
        failures. After ``max_consecutive_failures`` consecutive failures,
        it runs a confirming health_check(). If that also fails, the
        transport emits a disconnect event and transitions to ERROR state.
        """
        self._stop_keepalive_task()
        self._consecutive_failures = 0

        async def _keepalive_loop() -> None:
            while True:
                if await self._pause_or_unplugged():
                    self._declare_lost("unplugged")
                    break
                if not self.is_connected:
                    break

                ok = await self.keep_alive()
                if ok:
                    # Reset failure counter on any success
                    self._consecutive_failures = 0
                    continue

                self._consecutive_failures += 1
                if await self._camera_is_gone():
                    self._declare_lost("unplugged")
                    break
                log.warning(
                    "Keep-alive failed (%d/%d) — camera may be unreachable",
                    self._consecutive_failures,
                    self._max_consecutive_failures,
                )

                if self._consecutive_failures >= self._max_consecutive_failures:
                    # Confirm with a full health check before declaring dead
                    log.warning(
                        "Consecutive failure threshold reached (%d), "
                        "running confirming health check...",
                        self._consecutive_failures,
                    )
                    try:
                        healthy = await asyncio.wait_for(
                            self.health_check(),
                            timeout=HEALTH_CHECK_TIMEOUT_S,
                        )
                    except (asyncio.TimeoutError, Exception) as exc:
                        log.warning("Confirming health check error: %s", exc)
                        healthy = False

                    if healthy:
                        # False alarm — camera recovered
                        log.info("Health check passed after failures, resetting counter")
                        self._consecutive_failures = 0
                        continue

                    self._declare_lost("health_check_failed")
                    break

        self._keepalive_task = asyncio.ensure_future(_keepalive_loop())

    async def _pause_or_unplugged(self) -> bool:
        """Wait for the next ping. Returns True at once if the camera is unplugged."""
        await asyncio.sleep(self._keepalive_interval)
        return False

    def _declare_lost(self, reason: str) -> None:
        """Mark the camera as gone and tell the disconnect listeners."""
        log.error(
            "[%s] Camera lost (%s) after %d failed health checks",
            self._name, reason, self._consecutive_failures,
        )
        self._stats.last_error = (
            "The camera was disconnected."
            if reason == "unplugged" else "The camera stopped responding."
        )
        self._set_state(TransportState.ERROR)
        self._emit_disconnect(reason)

    def _stop_keepalive_task(self) -> None:
        """Cancel the background keep-alive task."""
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
            self._keepalive_task = None

    def _update_uptime(self) -> None:
        """Update connection uptime in stats."""
        if self._connected_at > 0:
            self._stats.connection_uptime_s = time.monotonic() - self._connected_at
            self._connected_at = 0.0
