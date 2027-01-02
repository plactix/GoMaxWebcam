"""
transport/usb.py — USB transport for GoPro cameras.

Connects to a GoPro over USB-NCM (the camera appears as a network adapter)
and controls it with the Open GoPro HTTP API.

The USB transport:
  1. Finds the camera on the USB bus and works out its address from its serial
  2. Checks that it answers and enables wired USB control
  3. Starts the MPEG-TS webcam stream over UDP
  4. Sends periodic keep-alive pings and reports when the camera goes away
  5. Stops the stream and leaves webcam mode on shutdown

Camera calls go through self._gopro (a CameraHttpClient), which tests can
replace via _inject_gopro().
"""

from __future__ import annotations

import asyncio
import logging
import socket
import sys
import time
from typing import Any

from gomaxwebcam.paths import camera_host_override
from gomaxwebcam.privacy import remember_secret
from gomaxwebcam.transport.base import TransportState
from gomaxwebcam.transport.camera_http import CameraHttpClient
from gomaxwebcam.transport.http_transport import (  # noqa: F401  (re-exported)
    ALLOWED_FOVS,
    ALLOWED_RESOLUTIONS,
    CONNECT_TIMEOUT_S,
    FOV_LINEAR,
    FOV_NARROW,
    FOV_SUPERVIEW,
    FOV_WIDE,
    GOPRO_UDP_PORT,
    KEEPALIVE_INTERVAL_S,
    MAX_CONSECUTIVE_FAILURES,
    RES_480,
    RES_720,
    RES_1080,
    HttpTransport,
)

log = logging.getLogger("gomaxwebcam.transport.usb")

# GoPro USB vendor ID (all models)
GOPRO_VENDOR_ID = 0x2672

GOPRO_HTTP_PORT = 8080

UNPLUG_CHECK_INTERVAL_S = 0.5

NOT_FOUND_MESSAGE = "No GoPro found on USB."
WRONG_USB_MODE_MESSAGE = (
    "Your GoPro is plugged in but is not in webcam mode. On the camera, open "
    "Preferences > Connections > USB Connection and choose GoPro Connect."
)


def _has_network_for(ip: str) -> bool:
    """True if this PC has an address in the camera's USB network. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect((ip, 9))
        except OSError:
            return False
        return probe.getsockname()[0].rpartition(".")[0] == ip.rpartition(".")[0]


class USBTransport(HttpTransport):
    """USB-NCM transport for GoPro cameras.

    Args:
        serial: Last 3 digits of GoPro serial number.  None = auto-discover.
        udp_port: Local UDP port for MPEG-TS stream (default 8554).
        resolution: Webcam resolution code (default RES_1080).
        fov: Webcam FOV code (default FOV_WIDE).
        keepalive_interval: Seconds between keep-alive pings.
    """

    def __init__(
        self,
        serial: str | None = None,
        udp_port: int = GOPRO_UDP_PORT,
        resolution: int = RES_1080,
        fov: int = FOV_WIDE,
        keepalive_interval: float = KEEPALIVE_INTERVAL_S,
        max_consecutive_failures: int = MAX_CONSECUTIVE_FAILURES,
    ):
        super().__init__(
            name="USB",
            udp_port=udp_port,
            resolution=resolution,
            fov=fov,
            keepalive_interval=keepalive_interval,
            max_consecutive_failures=max_consecutive_failures,
        )
        self._configured_serial = serial
        self._serial = serial
        self._host_override = camera_host_override()
        self._camera_ip: str | None = None
        self._device_info: Any = None  # GoProDeviceInfo from USB enumeration
        self._was_silent = False  # Plugged in, but its network did not answer

    # ------------------------------------------------------------------
    # Transport ABC implementation
    # ------------------------------------------------------------------

    async def discover(self, timeout: float = 10.0) -> bool:
        """Find a GoPro on the USB bus and prepare a connection to it.

        Returns True if a camera was found. On Windows a missing camera is
        reported at once, so the caller can move on to another connection.
        """
        self._set_state(TransportState.DISCOVERING)
        log.info("Looking for a GoPro on USB (serial=%s)", self._serial or "any")

        if self._host_override is not None:
            host, port = self._host_override
            log.info("Using the camera at %s:%d instead of USB", host, port)
            return self._use_camera(host, port)

        searched_usb = False
        self._device_info = None
        try:
            from gomaxwebcam.discovery import find_gopro_device
            self._device_info = await find_gopro_device()
            searched_usb = sys.platform == "win32"
        except Exception as e:
            log.debug("USB enumeration failed (non-fatal): %s", e)

        device = self._device_info
        suffix = self._configured_serial
        if device is not None:
            log.info(
                "Found GoPro on USB: %s (serial=%s, ip=%s)",
                device.description,
                device.serial_number or "unknown",
                device.camera_ip or "unknown",
            )
            remember_secret(device.serial_number)
            self._stats.camera_serial = device.serial_number or suffix or ""
            self._stats.camera_model = device.description
            suffix = suffix or device.serial_suffix
        elif searched_usb:
            self._stats.last_error = NOT_FOUND_MESSAGE
            self._set_state(TransportState.DISCONNECTED)
            return False

        self._serial = suffix

        from gomaxwebcam.discovery import camera_ip_from_network, compute_ip_from_serial
        ip = compute_ip_from_serial(suffix) if suffix else camera_ip_from_network()
        if ip is None:
            self._stats.last_error = NOT_FOUND_MESSAGE
            self._set_state(TransportState.DISCONNECTED)
            return False
        return self._use_camera(ip, GOPRO_HTTP_PORT)

    def _use_camera(self, host: str, port: int) -> bool:
        """Prepare a client for the camera at this address."""
        self._gopro = CameraHttpClient(host, port, wired=True)
        self._camera_ip = host
        return True

    async def connect(self) -> bool:
        """Check that the camera answers and take control of it over USB.

        Returns True on success. Sets state to CONNECTED.
        """
        if self._gopro is None:
            log.error("Cannot connect: no camera found yet (run discover() first)")
            return False

        self._set_state(TransportState.CONNECTING)

        try:
            if self._was_silent and not _has_network_for(self._gopro.ip_address):
                raise ConnectionError(f"The camera at {self._gopro.ip_address} is not responding.")
            await asyncio.wait_for(self._gopro.open(), timeout=CONNECT_TIMEOUT_S)
        except asyncio.TimeoutError:
            error = "The camera took too long to respond."
        except Exception as e:
            error = str(e)
        else:
            self._camera_ip = getattr(self._gopro, "ip_address", None) or "unknown"
            info = getattr(self._gopro, "info", None)
            info = info if isinstance(info, dict) else {}
            self._stats.camera_serial = info.get("serial_number") or self._serial or "auto"
            self._stats.camera_model = info.get("model_name") or f"GoPro@{self._camera_ip}"
            self._stats.last_error = None
            self._connected_at = time.monotonic()
            self._consecutive_failures = 0
            self._was_silent = False
            self._set_state(TransportState.CONNECTED)
            log.info("USB connection established (camera=GoPro@%s)", self._camera_ip)
            return True

        log.error("USB connection failed: %s", error)
        if self._device_info is not None and "not responding" in error:
            # Windows sees the camera but its network interface is silent.
            error = WRONG_USB_MODE_MESSAGE
            self._was_silent = True
        self._stats.last_error = error
        self._set_state(TransportState.ERROR)
        return False

    async def release(self) -> None:
        await super().release()
        self._camera_ip = None

    async def _pause_or_unplugged(self) -> bool:
        # Asking Windows takes a millisecond; other systems cannot be asked
        remaining = self._keepalive_interval
        while remaining > 0:
            pause = min(remaining, UNPLUG_CHECK_INTERVAL_S)
            await asyncio.sleep(pause)
            remaining -= pause
            if self._device_info is not None and await self._camera_is_gone():
                return True
        return False

    async def _camera_is_gone(self) -> bool:
        """An unplugged camera leaves the USB bus at once; no need to wait for pings."""
        if self._device_info is None:
            return False
        try:
            from gomaxwebcam.discovery import find_gopro_device
            return await find_gopro_device() is None
        except Exception as e:
            log.debug("USB presence check failed: %s", e)
            return False

    # ------------------------------------------------------------------
    # Public configuration
    # ------------------------------------------------------------------

    @property
    def serial(self) -> str | None:
        return self._serial

    @property
    def device_info(self) -> Any:
        """GoProDeviceInfo from USB enumeration, or None."""
        return self._device_info

    # ------------------------------------------------------------------
    # Test helpers
    # ------------------------------------------------------------------

    def _inject_gopro(self, gopro: Any) -> None:
        """For testing: inject a mock camera connection.

        Bypasses discover() by directly setting the connection and
        extracting the camera IP from it.
        """
        self._gopro = gopro
        self._camera_ip = getattr(gopro, "ip_address", "172.20.100.51")
        self._stats.camera_model = f"GoPro@{self._camera_ip}"
        log.debug("Injected camera connection (ip=%s)", self._camera_ip)

    def _inject_camera_ip(self, ip: str) -> None:
        """For testing: inject a camera IP."""
        self._camera_ip = ip
        self._stats.camera_model = f"GoPro@{ip}"
        log.debug("Injected camera IP: %s", ip)
