"""
camera_http.py -- Non-blocking HTTP client for the Open GoPro camera API.

Both streaming transports (USB and COHN) talk to the camera through this
client. It replaces the open-gopro SDK's own HTTP layer for streaming because
that layer issues blocking ``requests`` calls from inside coroutines: when a
camera is unplugged, each health check froze the whole event loop, dashboard
included, for up to half a minute. The SDK is still used for Bluetooth setup.

The object mirrors the small part of the SDK the transports rely on:
``open()``, ``close()``, ``ip_address``, ``is_http_connected`` and
``http_command.webcam_*()``, whose responses expose ``.ok`` and ``.data``.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from types import SimpleNamespace
from typing import Any, Optional

import httpx

from gomaxwebcam.privacy import remember_camera_info, remember_secret

log = logging.getLogger("gomaxwebcam.transport.camera_http")

#: The camera answers status requests in milliseconds, so a short timeout is
#: enough and keeps unplug detection quick.
REQUEST_TIMEOUT_S = 3.0
CONNECT_TIMEOUT_S = 2.0
#: webcam/start can take a few seconds while the camera changes mode.
START_TIMEOUT_S = 10.0
#: How long open() waits for a busy camera to become ready.
READY_TIMEOUT_S = 6.0

#: A value no camera has for resolution or field of view
NO_SUCH_SETTING = 99

# Status IDs in /gopro/camera/state (Open GoPro specification)
WEBCAM_RUNNING = (2, 3)     # High and low power preview
STATUS_BUSY = "8"
STATUS_ENCODING = "10"
STATUS_LENS = "105"

#: Values of STATUS_LENS. Older cameras do not report it.
LENS_NAMES: dict[int, str] = {
    0: "standard", 1: "Max Lens Mod", 2: "Max Lens Mod 2.0", 3: "Max Lens Mod 2.5",
    4: "Macro", 5: "Anamorphic", 6: "ND 4", 7: "ND 8", 8: "ND 16", 9: "ND 32",
}

#: Plain-language meaning of the "error" field in webcam responses.
WEBCAM_ERRORS: dict[int, str] = {
    1: "The camera could not switch to webcam mode.",
    2: "The camera did not accept this resolution. Try 1080p.",
    3: "The camera could not start its video stream. Restart the camera and try again.",
    4: "The camera is busy. Stop any recording and close any menu open on it.",
    5: "The camera stopped responding. Restart it and try again.",
    6: "The camera did not accept these video settings. Try 1080p and Wide.",
    7: "Webcam mode is not available right now. Close any menu open on the camera.",
    8: "The camera left webcam mode.",
}


class CameraHttpError(Exception):
    """The camera could not be reached or refused the connection."""

    def __init__(self, message: str, *, credentials: bool = False) -> None:
        super().__init__(message)
        #: True when the camera rejected our password or certificate.
        self.credentials = credentials


def describe_webcam_error(code: Any) -> str:
    """Return a plain-language message for a webcam error code."""
    value = getattr(code, "value", code)
    return WEBCAM_ERRORS.get(value, f"The camera reported webcam error {value}.")


def build_ssl_context(certificate: str) -> ssl.SSLContext:
    """Build a TLS context that trusts only the camera's own root certificate.

    The certificate was handed over by the camera during Bluetooth setup, so a
    match proves we are talking to that camera. The host name is not checked,
    because the camera's address changes whenever the router hands out a new one.
    """
    ctx = ssl.create_default_context(cadata=certificate)
    ctx.check_hostname = False
    # GoPro root certificates omit extensions that OpenSSL's strict mode wants.
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return ctx


class _WebcamCommands:
    """The ``http_command`` facade used by the transports."""

    def __init__(self, client: "CameraHttpClient") -> None:
        self._client = client
        self.resolution_names: dict[int, str] = {}

    async def webcam_start(
        self, *, resolution: Any = 12, fov: Any = 0, port: int = 8554, protocol: Any = "TS",
    ) -> SimpleNamespace:
        params = {
            "res": getattr(resolution, "value", resolution),
            "fov": getattr(fov, "value", fov),
            "port": port,
            "protocol": getattr(protocol, "value", protocol),
        }
        return await self._webcam("/gopro/webcam/start", params, timeout=START_TIMEOUT_S)

    async def supported_settings(self) -> tuple[list[int], list[int]]:
        """Resolution and field-of-view codes this camera has for webcam use.

        Asking for a value that does not exist makes the camera list the ones
        that do, without starting anything. Older firmware sends no list; the
        result is then empty, meaning unknown.
        """
        found: list[list[int]] = []
        self.resolution_names = {}
        for bad in ({"res": NO_SUCH_SETTING, "fov": 0}, {"res": 12, "fov": NO_SUCH_SETTING}):
            resp = await self._client.request(
                "/gopro/webcam/start", {**bad, "port": 8554, "protocol": "TS"}, START_TIMEOUT_S,
            )
            if resp.is_success and not _json_object(resp).get("error"):
                await self.webcam_stop()  # It ignored the bad value and started
            names = _supported_options(_json_object(resp))
            if not found:
                self.resolution_names = names
            found.append(sorted(names))
        return found[0], found[1]

    async def webcam_stop(self) -> SimpleNamespace:
        return await self._webcam("/gopro/webcam/stop")

    async def webcam_exit(self) -> SimpleNamespace:
        return await self._webcam("/gopro/webcam/exit")

    async def webcam_status(self) -> SimpleNamespace:
        return await self._webcam("/gopro/webcam/status")

    async def _webcam(
        self, path: str, params: Optional[dict] = None, timeout: float = REQUEST_TIMEOUT_S,
    ) -> SimpleNamespace:
        resp = await self._client.request(path, params=params, timeout=timeout)
        body = _json_object(resp)
        return SimpleNamespace(
            ok=resp.is_success,
            status_code=resp.status_code,
            data=SimpleNamespace(status=body.get("status"), error=body.get("error")),
        )


class CameraHttpClient:
    """HTTP connection to one camera.

    Args:
        host: Camera address.
        port: HTTP port (8080 over USB, 443 over the home network).
        username, password: Basic Auth credentials (home network only).
        certificate: PEM root certificate from the camera. Implies HTTPS.
        https: Use HTTPS even when no certificate is known.
        wired: True for USB, which must be switched to USB control first.
    """

    def __init__(
        self,
        host: str,
        port: int = 8080,
        *,
        username: str = "",
        password: str = "",
        certificate: str = "",
        https: bool = False,
        wired: bool = False,
    ) -> None:
        self.ip_address = host
        self.port = port
        self.info: dict[str, Any] = {}
        self.http_command = _WebcamCommands(self)
        self._wired = wired
        self._is_open = False
        remember_secret(password)
        self.auth = httpx.BasicAuth(username, password) if password else None

        secure = https or bool(certificate)
        scheme, default_port = ("https", 443) if secure else ("http", 80)
        suffix = "" if port == default_port else f":{port}"
        self.base_url = f"{scheme}://{host}{suffix}"

        self.verify: ssl.SSLContext | bool = True
        if secure:
            if "-----BEGIN" in certificate:
                self.verify = build_ssl_context(certificate)
            else:
                log.warning(
                    "No certificate stored for the camera at %s; "
                    "its identity cannot be verified", host,
                )
                self.verify = False
        self._client: Optional[httpx.AsyncClient] = None

    @property
    def is_http_connected(self) -> bool:
        return self._is_open

    async def request(
        self,
        path: str,
        params: Optional[dict] = None,
        timeout: float = REQUEST_TIMEOUT_S,
    ) -> httpx.Response:
        """GET a camera endpoint. Raises httpx.HTTPError when unreachable."""
        if self._client is None:
            # trust_env=False: a system proxy must never see camera traffic.
            self._client = httpx.AsyncClient(
                base_url=self.base_url, auth=self.auth, trust_env=False,
                # Without HTTPS, loading the certificates only costs time
                verify=self.verify if self.base_url.startswith("https") else False,
            )
        limits = httpx.Timeout(timeout, connect=CONNECT_TIMEOUT_S)
        try:
            return await self._client.get(path, params=params, timeout=limits)
        except httpx.RemoteProtocolError:
            # Over Wi-Fi the camera closes idle connections, sometimes just as we use one
            return await self._client.get(path, params=params, timeout=limits)

    async def open(self) -> None:
        """Check that a GoPro answers here and make it ready for webcam use.

        Raises:
            CameraHttpError: With a message fit to show to the user.
        """
        try:
            if self._wired:
                # Answers with an error when control is already enabled, which is fine.
                await self.request("/gopro/camera/control/wired_usb", {"p": 1})

            resp = await self.request("/gopro/camera/info")
            if resp.status_code in (401, 403):
                raise CameraHttpError(
                    "The camera rejected the saved Wi-Fi credentials.", credentials=True,
                )
            if resp.is_success:
                body = _json_object(resp)
                info = body.get("info", body)
                self.info = info if isinstance(info, dict) else {}
                remember_camera_info(self.info)
            else:
                # Older firmware has no info endpoint; the version one always exists.
                (await self.request("/gopro/version")).raise_for_status()

            await self.wait_until_ready()
        except CameraHttpError:
            raise
        except httpx.HTTPError as exc:
            if "certificate" in str(exc).lower():
                raise CameraHttpError(
                    "The camera's certificate has changed.", credentials=True,
                ) from exc
            raise CameraHttpError(
                f"The camera at {self.ip_address} is not responding."
            ) from exc
        self._is_open = True

    async def lens(self) -> str:
        """Name of the lens the camera says is fitted, or "" when it does not say."""
        resp = await self.request("/gopro/camera/state")
        status = _json_object(resp).get("status") if resp.is_success else None
        value = status.get(STATUS_LENS) if isinstance(status, dict) else None
        if not isinstance(value, int):
            return ""
        return LENS_NAMES.get(value, f"unknown lens {value}")

    async def wait_until_ready(self) -> None:
        """Give a camera that is still starting up a few seconds to settle."""
        deadline = asyncio.get_running_loop().time() + READY_TIMEOUT_S
        while True:
            resp = await self.request("/gopro/camera/state")
            status = _json_object(resp).get("status", {}) if resp.is_success else {}
            if not isinstance(status, dict):
                return
            encoding = bool(status.get(STATUS_ENCODING))
            if not encoding and (not status.get(STATUS_BUSY) or await self._is_webcam()):
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise CameraHttpError(
                    "The camera is recording. Stop the recording, then try again."
                    if encoding else
                    "The camera is busy. Close any menu open on it and try again."
                )
            await asyncio.sleep(0.5)

    async def _is_webcam(self) -> bool:
        """True if the camera still streams, such as after the app was closed abruptly.

        It counts as busy then, until the stream is started again or ended.
        """
        resp = await self.request("/gopro/webcam/status")
        value = _json_object(resp).get("status") if resp.is_success else None
        return value in WEBCAM_RUNNING

    async def close(self) -> None:
        self._is_open = False
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()


def _supported_options(body: dict[str, Any]) -> dict[int, str]:
    """Options the camera lists in a refusal, as {code: name}."""
    try:
        return {
            int(option["id"]): str(option.get("display_name") or option["id"])
            for setting in body.get("supported_settings") or []
            for option in setting["supported_options"]
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        return {}


def _json_object(resp: httpx.Response) -> dict[str, Any]:
    """Decode a JSON object, treating malformed bodies as empty."""
    try:
        data = resp.json()
    except ValueError:
        log.debug("Camera sent a malformed response to %s", resp.request.url.path)
        return {}
    return data if isinstance(data, dict) else {}
