"""
ble/cohn.py — Puts a GoPro on the home Wi-Fi network, over Bluetooth.

GoPro calls this COHN (Camera On the Home Network). Done once per camera:

  1. Finish pairing, so that the camera leaves its pairing screen
  2. Let the camera search for networks and join the chosen one
  3. Create the camera's certificate and password, unless it has them already
  4. Read its address, user name, password and certificate

From then on the camera is reached over Wi-Fi with HTTPS (transport/cohn.py).

Messages are [feature ID, action ID, protobuf fields], as described in the
Open GoPro Bluetooth specification. Only a few fields are needed, so they are
encoded here instead of pulling in a protobuf library. tests/v2 checks them
against GoPro's own message definitions.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from gomaxwebcam.ble.gatt_client import BluetoothError, CameraRefused, GoProBLEClient, NoAnswer
from gomaxwebcam.ble.uuids import (
    COHN_CREATE_CERT,
    COHN_GET_CERT,
    COHN_GET_STATUS,
    COHN_SET_SETTING,
    COMMAND_REQUEST_UUID,
    COMMAND_RESPONSE_UUID,
    FEATURE_ID_COMMAND,
    FEATURE_ID_NETWORK_MGMT,
    FEATURE_ID_QUERY,
    FEATURE_ID_WIRELESS_MGMT,
    NETWORK_MGMT_REQUEST_UUID,
    NETWORK_MGMT_RESPONSE_UUID,
    PAIRING_FINISH,
    QUERY_REQUEST_UUID,
    QUERY_RESPONSE_UUID,
    RESPONSE_BIT,
    WIFI_CONNECT,
    WIFI_CONNECT_NEW,
    WIFI_NOTIF_PROVIS,
    WIFI_NOTIF_SCAN,
    WIFI_SCAN_RESULTS,
    WIFI_SCAN_START,
)
from gomaxwebcam.privacy import remember_secret

log = logging.getLogger("gomaxwebcam.ble.cohn")

RESULT_SUCCESS = 1          # EnumResultGeneric
SCAN_SUCCESS = 5            # EnumScanning
SCAN_ENDED = (3, 4)         # Aborted or cancelled
JOIN_SUCCESS = (5, 6)       # EnumProvisioning: new or known network
JOIN_ERRORS = {
    3: "The camera stopped connecting. Try again.",
    4: "Connecting was cancelled on the camera.",
    7: "The camera could not connect to that Wi-Fi network. Move it closer to the router and try again.",
    8: "The Wi-Fi password is not right.",
    9: "That Wi-Fi network wants you to accept terms on a web page, which a camera cannot do.",
    10: "That Wi-Fi network has no internet access, and this camera insists on it.",
    11: "The camera does not support the security type of that Wi-Fi network.",
}
FLAG_CONFIGURED = 2         # EnumScanEntryFlags
FLAG_JOINED = 8
FLAG_UNSUPPORTED = 16
PROVISIONED = 1             # EnumCOHNStatus
SET_DATE_TIME = 0x0F          # With the time zone
NETWORK_CONNECTED = 27      # EnumCOHNNetworkState

ENTRIES_PER_REQUEST = 20
JOIN_MARGIN_S = 15.0
RENEW_AFTER_S = 8.0         # A HERO13 needs about 4 to come online
SCAN_TRIES = 4
SCAN_TIMEOUT_S = 12.0       # A HERO13 needs about 5
SCAN_PAUSE_S = 2.0
SET_HOTSPOT = 0x17          # The camera's own Wi-Fi


@dataclass
class COHNCredentials:
    """What is needed to reach a camera over the home network."""

    ip_address: str = ""
    username: str = ""
    password: str = ""
    certificate: str = ""       # PEM
    camera_serial: str = ""     # Last four digits, as in the camera's name
    ssid: str = ""
    provisioned: bool = False

    @property
    def is_complete(self) -> bool:
        return bool(self.ip_address and self.username and self.password and self.certificate)


@dataclass
class WiFiNetwork:
    """A network the camera can see."""

    ssid: str = ""
    bars: int = 0
    frequency_mhz: int = 0
    flags: int = 0

    @property
    def known_to_camera(self) -> bool:
        return bool(self.flags & FLAG_CONFIGURED)

    @property
    def supported(self) -> bool:
        return not self.flags & FLAG_UNSUPPORTED


# ---------------------------------------------------------------------------
# Protobuf: whole numbers (wire type 0) and text (wire type 2)
# ---------------------------------------------------------------------------


def encode_varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def number(field: int, value: int) -> bytes:
    return encode_varint(field << 3) + encode_varint(value)


def text(field: int, value: str) -> bytes:
    data = value.encode("utf-8")
    return encode_varint(field << 3 | 2) + encode_varint(len(data)) + data


def _varint(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if at >= len(data):
            raise ValueError("message ends inside a number")
        byte = data[at]
        value |= (byte & 0x7F) << shift
        at += 1
        if not byte & 0x80:
            return value, at
        shift += 7


def fields(data: bytes) -> Iterator[tuple[int, int | bytes]]:
    """Yield (field number, value) for every field. Raises ValueError if cut short."""
    at = 0
    while at < len(data):
        tag, at = _varint(data, at)
        kind = tag & 7
        if kind == 0:
            value, at = _varint(data, at)
            yield tag >> 3, value
            continue
        if kind == 2:
            size, at = _varint(data, at)
        elif kind in (1, 5):
            size = 8 if kind == 1 else 4
        else:
            raise ValueError(f"unknown wire type {kind}")
        if at + size > len(data):
            raise ValueError("message ends inside a field")
        yield tag >> 3, data[at:at + size]
        at += size


def _message(body: bytes) -> dict[int, int | bytes]:
    try:
        return dict(fields(body))
    except ValueError as e:
        raise BluetoothError("The camera sent an answer that could not be read.") from e


def _int(value: int | bytes | None) -> int:
    return value if isinstance(value, int) else 0


def _str(value: int | bytes | None) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else ""


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


class COHNProvisioner:
    """Sets up and reads a camera's home network access.

    Every method raises BluetoothError with a text for the user.

    Args:
        ble_client: A connected client.
        timeout: Seconds the camera gets for each of the slow steps.
        poll_interval: Seconds between looks at the camera's progress.
    """

    def __init__(
        self, ble_client: GoProBLEClient, timeout: float = 60.0, poll_interval: float = 1.5,
    ) -> None:
        self._ble = ble_client
        self._timeout = timeout
        self._poll_interval = poll_interval

    async def provision(
        self,
        ssid: str,
        password: str,
        on_step: Callable[[str], None] = lambda step: None,
        renew: bool = False,
    ) -> COHNCredentials:
        """Join the network and return the credentials. on_step gets "wifi", then "certificate".

        renew replaces the camera's certificate and password, for when they stopped working.
        """
        remember_secret(ssid)
        remember_secret(password)
        if ssid:
            on_step("wifi")
            await self.join_wifi(ssid, password)
        on_step("certificate")
        return await self.get_credentials(create=True, renew=renew)

    async def finish_pairing(self) -> bool:
        """Tell the camera that pairing is done. Returns False without an answer: not every model gives one."""
        try:
            await self._network(
                PAIRING_FINISH, number(1, 0) + text(2, "GoMaxWebcam"),
                feature=FEATURE_ID_WIRELESS_MGMT, timeout=5.0,
            )
        except BluetoothError as e:
            log.info("Finishing the pairing was not confirmed: %s", e)
            return False
        return True

    # -- Wi-Fi ----------------------------------------------------------

    async def scan_wifi(self) -> list[WiFiNetwork]:
        """Return the networks the camera can see."""
        for left in reversed(range(SCAN_TRIES)):
            try:
                return await self._scan_wifi()
            except CameraRefused as e:
                # A HERO13 refuses for a few seconds after waking up
                if not left:
                    raise
                log.info("The camera refused to search for Wi-Fi (%s), trying again", e)
                await asyncio.sleep(SCAN_PAUSE_S)
            except NoAnswer:
                # A HERO13's Wi-Fi can hang: it starts searching and never ends
                if not left:
                    raise BluetoothError(
                        "The camera's Wi-Fi does not respond. Turn the camera off and on, then try again."
                    ) from None
                log.info("The camera's Wi-Fi search did not end, restarting its Wi-Fi")
                await self._restart_wifi()
        return []

    async def _restart_wifi(self) -> None:
        for on in (1, 0):
            try:
                await self._ble.exchange(
                    COMMAND_REQUEST_UUID, COMMAND_RESPONSE_UUID, bytes([SET_HOTSPOT, 1, on]),
                    reply=bytes([SET_HOTSPOT]), timeout=5.0,
                )
            except NoAnswer as e:
                log.info("Restarting the camera's Wi-Fi was not confirmed: %s", e)
            await asyncio.sleep(2 * SCAN_PAUSE_S if on else SCAN_PAUSE_S)

    async def _scan_wifi(self) -> list[WiFiNetwork]:
        wanted = bytes([FEATURE_ID_NETWORK_MGMT, WIFI_NOTIF_SCAN])

        def ended(message: bytes) -> bool:
            if not message.startswith(wanted):
                return False
            state = _int(_message(message[2:]).get(1))
            return state == SCAN_SUCCESS or state in SCAN_ENDED

        with self._ble.listen(NETWORK_MGMT_RESPONSE_UUID, ended) as result:
            reply = await self._network(WIFI_SCAN_START)
            self._check(reply, "The camera could not search for Wi-Fi networks.")
            found = _message((await self._ble.wait(result, min(self._timeout, SCAN_TIMEOUT_S)))[2:])
        if _int(found.get(1)) != SCAN_SUCCESS:
            raise BluetoothError("The camera stopped searching for Wi-Fi networks. Try again.")

        scan_id, total = _int(found.get(2)), _int(found.get(3))
        networks: list[WiFiNetwork] = []
        for start in range(0, total, ENTRIES_PER_REQUEST):
            count = min(ENTRIES_PER_REQUEST, total - start)
            body = await self._network(
                WIFI_SCAN_RESULTS, number(1, start) + number(2, count) + number(3, scan_id),
            )
            try:
                networks += [self._network_entry(v) for f, v in fields(body) if f == 3 and isinstance(v, bytes)]
            except ValueError as e:
                raise BluetoothError("The camera's list of Wi-Fi networks could not be read.") from e
        log.info("The camera sees %d Wi-Fi networks", len(networks))
        return networks

    @staticmethod
    def _network_entry(data: bytes) -> WiFiNetwork:
        entry = _message(data)
        return WiFiNetwork(
            ssid=_str(entry.get(1)), bars=_int(entry.get(2)),
            frequency_mhz=_int(entry.get(4)), flags=_int(entry.get(5)),
        )

    async def join_wifi(self, ssid: str, password: str) -> None:
        """Connect the camera to a network."""
        # The camera only joins networks that its latest search found
        network = None
        for _ in range(2):
            matches = [n for n in await self.scan_wifi() if n.ssid == ssid]
            if matches:
                network = max(matches, key=lambda n: (n.supported, n.known_to_camera, n.bars))
                break
        if network is None:
            raise BluetoothError(
                "The camera cannot see that Wi-Fi network. Check the name, including capital letters, "
                "and move the camera closer to the router."
            )
        if not network.supported:
            raise BluetoothError(JOIN_ERRORS[11])

        if network.known_to_camera:
            try:
                await self._join(WIFI_CONNECT, text(1, ssid))
                return
            except BluetoothError as e:
                log.info("Joining with the camera's saved password failed (%s), using the new one", e)
        # Field 10 lets newer cameras join a network without internet access
        await self._join(WIFI_CONNECT_NEW, text(1, ssid) + text(2, password) + number(10, 1))

    async def rejoin_wifi(self) -> bool:
        """Connect to a network the camera knows. It does not do that by itself after waking up."""
        known = [n for n in await self.scan_wifi() if n.known_to_camera and n.supported]
        if any(n.flags & FLAG_JOINED for n in known):
            return True
        for network in sorted(known, key=lambda n: -n.bars):
            try:
                await self._join(WIFI_CONNECT, text(1, network.ssid))
                return True
            except BluetoothError as e:
                log.info("The camera could not rejoin a Wi-Fi network: %s", e)
        return False

    async def _join(self, action: int, payload: bytes) -> None:
        wanted = bytes([FEATURE_ID_NETWORK_MGMT, WIFI_NOTIF_PROVIS])

        def ended(message: bytes) -> bool:
            return message.startswith(wanted) and self._join_ended(_int(_message(message[2:]).get(1)))

        with self._ble.listen(NETWORK_MGMT_RESPONSE_UUID, ended) as result:
            reply = await self._network(action, payload)
            self._check(reply, "The camera refused to connect to that Wi-Fi network.")
            answer = _message(reply)
            state = _int(answer.get(2))
            if not self._join_ended(state):
                limit = _int(answer.get(3))     # The camera's own, in seconds
                timeout = limit + JOIN_MARGIN_S if limit else self._timeout
                try:
                    state = _int(_message((await self._ble.wait(result, timeout))[2:]).get(1))
                except NoAnswer:
                    # A HERO13 says nothing when the password is wrong
                    if not (await self._status())[1]:
                        raise BluetoothError(
                            "The camera could not join that Wi-Fi network. Check the password, and try again."
                        ) from None
                    state = JOIN_SUCCESS[0]
        if state not in JOIN_SUCCESS:
            raise BluetoothError(JOIN_ERRORS[state])
        log.info("The camera joined the Wi-Fi network")

    @staticmethod
    def _join_ended(state: int) -> bool:
        return state in JOIN_SUCCESS or state in JOIN_ERRORS

    # -- Credentials ----------------------------------------------------

    async def get_credentials(self, create: bool = False, renew: bool = False) -> COHNCredentials:
        """Read the credentials, with the certificate if there is one.

        Args:
            create: Create them if the camera has none, and wait until it is on
                the network. Existing ones are kept if possible: other apps may
                use them. But a HERO13 that joins a network with existing ones
                often does not tell its address, so then they are replaced.
            renew: With create, replace existing ones.
        """
        creds, connected = await self._status()
        if create:
            created = renew or not creds.provisioned
            if created:
                await self._create_certificate()
                creds, connected = await self._status()
            try:
                await self._command(COHN_SET_SETTING, number(1, 1))
            except BluetoothError as e:
                log.info("Switching on home network access was not confirmed: %s", e)
            started = time.monotonic()
            deadline = started + self._timeout
            while not (creds.provisioned and connected and creds.ip_address and creds.password):
                if time.monotonic() > deadline:
                    raise BluetoothError(
                        "The camera joined the Wi-Fi network but did not become reachable. Try again."
                        if creds.provisioned else "The camera did not finish its setup. Try again."
                    )
                if not created and time.monotonic() - started > RENEW_AFTER_S:
                    log.info("The camera does not tell its address, replacing its certificate")
                    created = True
                    await self._create_certificate()
                    deadline = time.monotonic() + self._timeout
                await asyncio.sleep(self._poll_interval)
                creds, connected = await self._status()
        if creds.provisioned:
            body = await self._query(COHN_GET_CERT)
            creds.certificate = _str(_message(body).get(2))
            if create and not creds.certificate:
                raise BluetoothError("The camera did not send its certificate. Try again.")
        return creds

    async def _create_certificate(self) -> None:
        await self._set_clock()
        log.info("Creating the camera's certificate")
        reply = await self._command(COHN_CREATE_CERT, number(1, 1))
        self._check(reply, "The camera could not create its certificate.")

    async def _set_clock(self) -> None:
        """Set the camera's date and time.

        It forgets them without a battery, and a certificate made in the wrong
        year counts as expired.
        """
        now = datetime.now().astimezone()
        offset = int((now.utcoffset() or timedelta()).total_seconds() // 60)
        summer = bool(time.localtime().tm_isdst > 0)
        value = (
            now.year.to_bytes(2, "big") + bytes([now.month, now.day, now.hour, now.minute, now.second])
            + offset.to_bytes(2, "big", signed=True) + bytes([summer])
        )
        try:
            await self._ble.exchange(
                COMMAND_REQUEST_UUID, COMMAND_RESPONSE_UUID, bytes([SET_DATE_TIME, len(value)]) + value,
                reply=bytes([SET_DATE_TIME]), timeout=5.0,
            )
        except BluetoothError as e:
            log.info("Setting the camera's clock was not confirmed: %s", e)

    async def _status(self) -> tuple[COHNCredentials, bool]:
        status = _message(await self._query(COHN_GET_STATUS, number(1, 0)))
        creds = COHNCredentials(
            provisioned=status.get(1) == PROVISIONED,
            username=_str(status.get(3)),
            password=_str(status.get(4)),
            ip_address=_str(status.get(5)),
            ssid=_str(status.get(7)),
        )
        for secret in (creds.password, creds.ssid):
            if secret:
                remember_secret(secret)
        return creds, status.get(2) == NETWORK_CONNECTED

    # -- Requests -------------------------------------------------------

    @staticmethod
    def _check(body: bytes, error: str) -> None:
        result = _int(_message(body).get(1))
        if result != RESULT_SUCCESS:
            raise BluetoothError(f"{error} (code {result})")

    async def _network(
        self, action: int, payload: bytes = b"", feature: int = FEATURE_ID_NETWORK_MGMT, timeout: float = 15.0,
    ) -> bytes:
        return await self._request(
            NETWORK_MGMT_REQUEST_UUID, NETWORK_MGMT_RESPONSE_UUID, feature, action, payload, timeout,
        )

    async def _command(self, action: int, payload: bytes) -> bytes:
        return await self._request(
            COMMAND_REQUEST_UUID, COMMAND_RESPONSE_UUID, FEATURE_ID_COMMAND, action, payload,
        )

    async def _query(self, action: int, payload: bytes = b"") -> bytes:
        return await self._request(
            QUERY_REQUEST_UUID, QUERY_RESPONSE_UUID, FEATURE_ID_QUERY, action, payload,
        )

    async def _request(
        self, request: str, response: str, feature: int, action: int, payload: bytes, timeout: float = 15.0,
    ) -> bytes:
        reply = await self._ble.exchange(
            request, response, bytes([feature, action]) + payload,
            # Errors can come back with the request's own number
            reply=(bytes([feature, action | RESPONSE_BIT]), bytes([feature, action])), timeout=timeout,
        )
        if reply[1] == action:
            raise CameraRefused(f"The camera refused that. Try again. (code {_int(_message(reply[2:]).get(1))})")
        return reply[2:]
