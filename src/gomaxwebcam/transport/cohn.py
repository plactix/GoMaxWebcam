"""
transport/cohn.py — COHN (Camera On Home Network) transport for GoPro cameras.

Controls a camera that has joined the home Wi-Fi network, over HTTPS. The
camera must first be set up once over Bluetooth (the dashboard's Wi-Fi setup),
which yields its address, user name, password and root certificate. Those are
kept in cohn_db.json by CohnCredentialStore.

The transport:
  1. Checks that credentials are available
  2. Connects over HTTPS, trusting only the camera's own certificate, and looks
     the camera up on the network again if its address has changed
  3. Streams, keeps alive and stops exactly like the USB transport
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from gomaxwebcam.discovery import is_usb_address
from gomaxwebcam.transport.base import TransportState
from gomaxwebcam.transport.camera_http import CameraHttpClient, CameraHttpError
from gomaxwebcam.transport.http_transport import (  # noqa: F401  (re-exported)
    ALLOWED_FOVS,
    ALLOWED_RESOLUTIONS,
    CONNECT_TIMEOUT_S,
    FOV_LINEAR,
    FOV_NARROW,
    FOV_SUPERVIEW,
    FOV_WIDE,
    KEEPALIVE_INTERVAL_S,
    MAX_CONSECUTIVE_FAILURES,
    RES_480,
    RES_720,
    RES_1080,
    HttpTransport,
)

log = logging.getLogger("gomaxwebcam.transport.cohn")

# Default UDP port for MPEG-TS stream (same as USB)
COHN_UDP_PORT = 8554
COHN_HTTPS_PORT = 443
MDNS_TIMEOUT_S = 4.0

NOT_SET_UP_MESSAGE = "Wi-Fi is not set up for this camera yet."
CREDENTIALS_MESSAGE = (
    "The camera no longer accepts the saved Wi-Fi setup. Run Wi-Fi setup again."
)


class COHNTransport(HttpTransport):
    """Streams from a camera on the home network.

    Args:
        ip_address: Camera address on the local network, optionally with ":port".
        username: Basic Auth user name.
        password: Basic Auth password (from Bluetooth setup).
        certificate: PEM root certificate from the camera.
        cohn_db: Path of the credential database (informational).
        udp_port: Local UDP port for MPEG-TS stream (default 8554).
        resolution: Webcam resolution code (default RES_1080).
        fov: Webcam FOV code (default FOV_WIDE).
        keepalive_interval: Seconds between keep-alive pings.
        max_consecutive_failures: Failed pings before the camera counts as gone.
    """

    def __init__(
        self,
        ip_address: str | None = None,
        username: str = "",
        password: str = "",
        certificate: str = "",
        cohn_db: Path | None = None,
        udp_port: int = COHN_UDP_PORT,
        resolution: int = RES_1080,
        fov: int = FOV_WIDE,
        keepalive_interval: float = KEEPALIVE_INTERVAL_S,
        max_consecutive_failures: int = MAX_CONSECUTIVE_FAILURES,
    ):
        super().__init__(
            name="COHN",
            udp_port=udp_port,
            resolution=resolution,
            fov=fov,
            keepalive_interval=keepalive_interval,
            max_consecutive_failures=max_consecutive_failures,
        )
        self._ip_address = ip_address
        self._username = username
        self._password = password
        self._certificate = certificate
        self._cohn_db = cohn_db

        # Set to True when a connection/auth failure indicates stale credentials
        self._credentials_invalid: bool = False

    # ------------------------------------------------------------------
    # Transport ABC implementation
    # ------------------------------------------------------------------

    async def discover(self, timeout: float = 10.0) -> bool:
        """Return True if the camera was set up for Wi-Fi and can be tried.

        Without credentials there is nothing to connect with, so this fails at
        once instead of searching the network.
        """
        self._set_state(TransportState.DISCOVERING)

        if self._ip_address and self._password:
            self._stats.camera_model = f"GoPro@{self._ip_address} (COHN)"
            return True

        self._stats.last_error = NOT_SET_UP_MESSAGE
        self._set_state(TransportState.DISCONNECTED)
        return False

    async def connect(self) -> bool:
        """Connect over HTTPS and check that the camera accepts our credentials."""
        if not self._ip_address:
            log.error("Cannot connect: no camera IP (run discover() first)")
            return False

        if not self._password:
            log.error("Cannot connect: no COHN password (credentials missing)")
            self._stats.last_error = NOT_SET_UP_MESSAGE
            self._set_state(TransportState.ERROR)
            return False

        self._set_state(TransportState.CONNECTING)
        await self._close_client()
        log.info("Connecting to GoPro via COHN at %s...", self._ip_address)

        try:
            await asyncio.wait_for(self._open_at_known_or_new_address(), CONNECT_TIMEOUT_S)
        except asyncio.TimeoutError:
            error = "The camera took too long to respond."
        except Exception as e:
            error = str(e)
            if getattr(e, "credentials", False) or self._is_credential_error(e):
                self._mark_credentials_invalid()
                error = CREDENTIALS_MESSAGE
        else:
            self._credentials_invalid = False
            info = getattr(self._gopro, "info", None)
            info = info if isinstance(info, dict) else {}
            self._stats.camera_serial = info.get("serial_number") or ""
            self._stats.camera_model = (
                info.get("model_name") or f"GoPro@{self._ip_address} (COHN)"
            )
            self._stats.last_error = None
            self._connected_at = time.monotonic()
            self._set_state(TransportState.CONNECTED)
            log.info("COHN connection established to %s", self._ip_address)
            return True

        log.warning("COHN connection failed: %s", error)
        await self._close_client()
        self._stats.last_error = error
        self._set_state(TransportState.ERROR)
        return False

    async def _open_at_known_or_new_address(self) -> None:
        """Open the camera at its last address, or find where it moved to."""
        try:
            await self._open_client(self._ip_address or "")
            return
        except CameraHttpError:
            # Only search when we hold a certificate: without one we could not
            # tell our camera from an impostor and would hand it the password.
            # A wrong certificate may mean that another device got the address.
            if "-----BEGIN" not in self._certificate:
                raise
            moved_to = await self._find_on_network()
            if moved_to is None or moved_to == self._ip_address:
                raise
        log.info("Camera moved from %s to %s", self._ip_address, moved_to)
        await self._open_client(moved_to)
        self._ip_address = moved_to

    async def _open_client(self, address: str) -> None:
        host, _, port = address.partition(":")
        await self._close_client()
        self._gopro = CameraHttpClient(
            host,
            int(port) if port else COHN_HTTPS_PORT,
            username=self._username,
            password=self._password,
            certificate=self._certificate,
            https=True,
        )
        await self._gopro.open()

    async def answers(self) -> bool:
        """True if the camera can be reached over Wi-Fi now. Leaves it as it is."""
        if not self._ip_address or not self._password:
            return False
        host, _, port = self._ip_address.partition(":")
        client = CameraHttpClient(
            host, int(port) if port else COHN_HTTPS_PORT, username=self._username,
            password=self._password, certificate=self._certificate, https=True,
        )
        try:
            return (await client.request("/gopro/camera/info")).is_success
        except Exception as e:
            log.debug("Not reachable over Wi-Fi: %r", e)
            return False
        finally:
            await client.close()

    async def _close_client(self) -> None:
        """Close a connection left over from an earlier attempt."""
        client, self._gopro = self._gopro, None
        if client is not None:
            try:
                await client.close()
            except Exception as e:
                log.debug("Error closing previous connection: %s", e)

    @staticmethod
    async def _find_on_network() -> str | None:
        """Return the address of a GoPro announcing itself on the network."""
        return await find_gopro_on_network(MDNS_TIMEOUT_S)

    def _on_request_error(self, exc: Exception) -> None:
        if self._is_credential_error(exc):
            self._mark_credentials_invalid()

    def set_credentials(
        self, ip_address: str, username: str, password: str, certificate: str = "",
    ) -> None:
        """Use new credentials from the next connection attempt on."""
        self._ip_address = ip_address
        self._username = username
        self._password = password
        self._certificate = certificate
        self._credentials_invalid = False

    # ------------------------------------------------------------------
    # Public configuration
    # ------------------------------------------------------------------

    @property
    def ip_address(self) -> str | None:
        return self._ip_address

    @property
    def username(self) -> str:
        return self._username

    @property
    def has_credentials(self) -> bool:
        """True if COHN credentials are configured."""
        return bool(self._password)

    @property
    def credentials_invalid(self) -> bool:
        """True if the last connection attempt failed due to invalid credentials.

        Set when connect() or health_check() encounters an authentication
        or TLS certificate error, indicating that cached COHN credentials
        are stale and BLE re-provisioning is required.
        """
        return self._credentials_invalid

    # ------------------------------------------------------------------
    # Frame iteration
    # ------------------------------------------------------------------

    async def iter_frames(
        self,
        queue_size: int = 4,
        decode_timeout: float = 15.0,
        pixel_format: str = "bgr24",
    ):
        """Async generator yielding decoded BGR24 numpy frames over COHN.

        Overrides the base Transport.iter_frames() with COHN-specific defaults:
          - Longer decode_timeout (15s) to account for WiFi latency
          - Validates COHN connection health before starting iteration
          - Monitors connection via keep-alive during iteration

        The generator starts the stream if not already streaming, creates an
        internal UDPDecoder, and yields numpy BGR24 frames (H, W, 3) uint8.

        Args:
            queue_size: Max buffered frames (default 4 for WiFi jitter).
            decode_timeout: Seconds to wait for first frame (default 15s).
            pixel_format: Output pixel format, default "bgr24" for v1 parity.

        Yields:
            numpy.ndarray: BGR24 frames compatible with VirtualCameraSink.

        Raises:
            RuntimeError: If COHN connection is not established or stream fails.
            asyncio.TimeoutError: If no frame arrives within decode_timeout.
        """
        if self._gopro is None:
            raise RuntimeError(
                "Cannot iterate frames: no WirelessGoPro instance "
                "(call connect() first)"
            )

        # Pre-flight: verify COHN HTTP connectivity
        try:
            resp = await self._gopro.http_command.webcam_status()
            if not resp.ok:
                log.warning(
                    "COHN pre-flight check: webcam_status not OK, proceeding anyway"
                )
        except Exception as e:
            log.warning("COHN pre-flight check failed: %s (proceeding)", e)

        # Delegate to base implementation with COHN-tuned defaults.
        # Explicit try/finally ensures the inner generator is properly
        # closed when this generator is closed (nested async gen cleanup).
        inner = super().iter_frames(
            queue_size=queue_size,
            decode_timeout=decode_timeout,
            pixel_format=pixel_format,
        )
        try:
            async for frame in inner:
                yield frame
        finally:
            await inner.aclose()

    # ------------------------------------------------------------------
    # Credential error detection
    # ------------------------------------------------------------------

    @staticmethod
    def _is_credential_error(exc: Exception) -> bool:
        """Determine if an exception indicates invalid/expired COHN credentials.

        Checks for HTTP 401/403, TLS certificate verification failures, and
        other authentication-related errors that signal the cached credentials
        are stale and BLE re-provisioning is needed.

        Args:
            exc: The exception to inspect.

        Returns:
            True if the error is caused by invalid credentials or certificates.
        """
        msg = str(exc).lower()

        # HTTP authentication failures
        if "401" in msg or "403" in msg or "unauthorized" in msg or "forbidden" in msg:
            return True

        # TLS/SSL certificate errors
        if any(kw in msg for kw in (
            "certificate", "ssl", "tls",
            "certificate_verify_failed", "ssl_error",
            "cert", "handshake",
        )):
            return True

        # open-gopro specific authentication errors
        if "authentication" in msg or "auth" in msg:
            return True

        return False

    def _mark_credentials_invalid(self) -> None:
        """Mark credentials as invalid and log the situation."""
        if not self._credentials_invalid:
            self._credentials_invalid = True
            log.warning(
                "COHN credentials marked as invalid — BLE re-provisioning required"
            )

    # ------------------------------------------------------------------
    # Test helpers
    # ------------------------------------------------------------------

    def _inject_gopro(self, mock_gopro: Any) -> None:
        """For testing: inject a mock WirelessGoPro instance."""
        self._gopro = mock_gopro
        log.debug("Injected mock WirelessGoPro")

    def _inject_camera_ip(self, ip: str) -> None:
        """For testing: inject a camera IP address."""
        self._ip_address = ip
        self._stats.camera_model = f"GoPro@{ip} (COHN)"
        log.debug("Injected camera IP: %s", ip)

    def _inject_credentials(self, username: str, password: str) -> None:
        """For testing: inject COHN credentials."""
        self._username = username
        self._password = password
        log.debug("Injected COHN credentials")


async def find_gopro_on_network(timeout: float) -> str | None:
    """Return the IP address of the first GoPro found by mDNS, or None."""
    try:
        from zeroconf import ServiceBrowser, Zeroconf
    except ImportError:
        return None

    loop = asyncio.get_running_loop()
    found: asyncio.Future[str] = loop.create_future()

    def _resolve(address: str) -> None:
        if not found.done():
            found.set_result(address)

    class _Listener:
        def add_service(self, zc: Any, type_: str, name: str) -> None:
            info = zc.get_service_info(type_, name)
            for address in info.parsed_addresses() if info else ():
                if "." in address and not is_usb_address(address):
                    log.info("mDNS: found GoPro at %s (%s)", address, name)
                    loop.call_soon_threadsafe(_resolve, address)
                    return

        def remove_service(self, *args: Any) -> None:
            pass

        def update_service(self, *args: Any) -> None:
            pass

    zc = None
    try:
        zc = await asyncio.to_thread(Zeroconf)
        ServiceBrowser(zc, "_gopro-web._tcp.local.", _Listener())
        return await asyncio.wait_for(found, timeout)
    except asyncio.TimeoutError:
        return None
    except OSError as e:
        log.debug("mDNS search failed: %s", e)
        return None
    finally:
        if zc is not None:
            await asyncio.to_thread(zc.close)
