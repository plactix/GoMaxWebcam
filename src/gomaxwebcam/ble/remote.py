"""
ble/remote.py — Bluetooth remote: simple control without a cable or Wi-Fi.

Bluetooth is far too slow for video. It can start and stop a recording, change
the mode, show the battery, and put the camera to sleep or wake it.

Only one app can use a camera's Bluetooth at a time, and a connected camera no
longer shows up in searches. Call disconnect() before anything else uses it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from gomaxwebcam.ble.cohn import COHNProvisioner
from gomaxwebcam.ble.gatt_client import BluetoothError, GoProBLEClient, NoAnswer
from gomaxwebcam.ble.scanner import BLEScanner, DiscoveredGoPro
from gomaxwebcam.ble.uuids import (
    COMMAND_REQUEST_UUID,
    COMMAND_RESPONSE_UUID,
    QUERY_REQUEST_UUID,
    QUERY_RESPONSE_UUID,
    SETTINGS_REQUEST_UUID,
    SETTINGS_RESPONSE_UUID,
)

log = logging.getLogger("gomaxwebcam.ble.remote")

KEEP_ALIVE = bytes([0x5B, 0x01, 0x42])
KEEP_ALIVE_INTERVAL_S = 3.0
MAX_MISSED = 3

GET_STATUS = 0x13
STATUS_RECORDING = 10
STATUS_BATTERY = 70
STATUS_MODE = 96            # Active preset group

ALIVE_TIMEOUT_S = 4.0
MODES = {1000: "video", 1001: "photo", 1002: "timelapse"}

# Command ID, then a length and value for every argument
COMMANDS: dict[str, bytes] = {
    "record": bytes([0x01, 1, 1]),
    "stop": bytes([0x01, 1, 0]),
    "highlight": bytes([0x18]),
    "sleep": bytes([0x05]),
    **{name: bytes([0x3E, 2]) + group.to_bytes(2, "big") for group, name in MODES.items()},
}


async def find_camera(timeout: float = 25.0) -> DiscoveredGoPro:
    """Return the nearest GoPro. Raises BluetoothError if there is none.

    Stops at the first answer. A camera that was just disconnected can need over 15 seconds to answer.
    """
    scanner = BLEScanner()
    cameras = await scanner.scan_once(timeout=timeout)
    if scanner.last_error:
        raise BluetoothError(f"Could not search over Bluetooth. Is this PC's Bluetooth on? ({scanner.last_error})")
    if not cameras:
        raise BluetoothError(
            "No GoPro found over Bluetooth. Is this PC's Bluetooth on? On the camera, open "
            "Preferences > Wireless Connections > Connect Device (or Pair Device), and quit GoPro's phone app."
        )
    return max(cameras, key=lambda camera: camera.rssi)


async def connect_to(address: str, timeout: float = 20.0) -> GoProBLEClient:
    """Connect and pair. Raises BluetoothError if that fails."""
    client = GoProBLEClient(address)
    # A real HERO13 sometimes ignores the first attempt and accepts the next
    if not (await client.connect(timeout=timeout / 2) or await client.connect(timeout=timeout)):
        raise BluetoothError(
            "Bluetooth could not connect. On the camera, open Preferences > Wireless Connections > "
            "Connect Device (or Pair Device) and try again. If that does not help, remove the GoPro "
            "from this PC's Bluetooth devices first."
        )
    try:
        # Otherwise the camera stays on its pairing screen
        if not await COHNProvisioner(client).finish_pairing():
            await _check_alive(client)
    except BaseException:
        await client.disconnect()
        raise
    return client


async def _check_alive(client: GoProBLEClient) -> None:
    """Raise BluetoothError if the camera is frozen.

    A frozen HERO13 still accepts Bluetooth connections but answers nothing.
    """
    for _ in range(3):  # One that is waking up needs a moment
        try:
            await client.exchange(
                QUERY_REQUEST_UUID, QUERY_RESPONSE_UUID, bytes([GET_STATUS, STATUS_BATTERY]),
                reply=bytes([GET_STATUS]), timeout=ALIVE_TIMEOUT_S,
            )
            return
        except NoAnswer:
            pass
    raise BluetoothError(
        "The camera is frozen: it connects but does not answer. Hold its Mode button (on the side) for "
        "10 seconds until it turns off, or take the battery out. Then turn it on and try again."
    )


class BluetoothRemote:
    """One Bluetooth connection, kept open until disconnect()."""

    def __init__(
        self,
        find: Callable[[], Any] = find_camera,
        connect: Callable[[str], Any] = connect_to,
        keep_alive_interval: float = KEEP_ALIVE_INTERVAL_S,
    ) -> None:
        self._find = find
        self._connect = connect
        self._interval = keep_alive_interval
        self._client: GoProBLEClient | None = None
        self._keep_alive: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self.camera_name = ""

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    async def connect(self) -> None:
        """Connect to the nearest camera. Connecting also wakes a sleeping one."""
        async with self._lock:
            if self.connected:
                return
            await self._close()
            camera = await self._find()
            self._client = await self._connect(camera.address)
            self.camera_name = camera.name
            self._keep_alive = asyncio.create_task(self._stay_connected(), name="ble-keep-alive")
            log.info("Bluetooth remote connected")

    async def disconnect(self) -> None:
        async with self._lock:
            await self._close()

    async def _close(self) -> None:
        task, self._keep_alive = self._keep_alive, None
        if task is not None:
            task.cancel()
        client, self._client = self._client, None
        self.camera_name = ""
        if client is not None:
            await client.disconnect()

    async def command(self, name: str) -> None:
        """Run one of COMMANDS. Raises BluetoothError if the camera refuses."""
        request = COMMANDS[name]
        async with self._lock:
            reply = await self._send(COMMAND_REQUEST_UUID, COMMAND_RESPONSE_UUID, request)
            if len(reply) < 2 or reply[1] != 0:
                hint = " It cannot record, sleep or change its mode while it is a webcam."
                raise BluetoothError(
                    "The camera did not accept that." + (hint if name in {"record", "sleep", *MODES.values()} else "")
                )
            if name == "sleep":
                await self._close()  # It would wake the camera again

    async def status(self) -> dict[str, Any]:
        """Battery percentage, whether it is recording, and its mode."""
        wanted = (STATUS_RECORDING, STATUS_BATTERY, STATUS_MODE)
        async with self._lock:
            reply = await self._send(QUERY_REQUEST_UUID, QUERY_RESPONSE_UUID, bytes([GET_STATUS, *wanted]))
        values = self._values(reply)
        return {
            "recording": bool(values.get(STATUS_RECORDING)),
            "battery": values.get(STATUS_BATTERY),
            "mode": MODES.get(values.get(STATUS_MODE, 0), ""),
        }

    @staticmethod
    def _values(reply: bytes) -> dict[int, int]:
        """Read [command, result, (id, length, value)...]."""
        values: dict[int, int] = {}
        at = 2
        while at + 1 < len(reply):
            status_id, size = reply[at], reply[at + 1]
            value = reply[at + 2:at + 2 + size]
            if size and len(value) == size:
                values[status_id] = int.from_bytes(value, "big")
            at += 2 + size
        return values

    async def _send(self, request: str, response: str, data: bytes) -> bytes:
        if self._client is None:
            raise BluetoothError("The camera is not connected over Bluetooth.")
        return await self._client.exchange(request, response, data, reply=data[:1], timeout=5.0)

    async def _stay_connected(self) -> None:
        """Keep the camera awake, and notice when it is gone."""
        client, missed = self._client, 0
        while missed < MAX_MISSED and self.connected:
            await asyncio.sleep(self._interval)
            try:
                async with self._lock:
                    await self._send(SETTINGS_REQUEST_UUID, SETTINGS_RESPONSE_UUID, KEEP_ALIVE)
                missed = 0
            except BluetoothError:
                missed += 1
        log.info("The camera left the Bluetooth remote")
        async with self._lock:
            if self._client is client:    # Not a newer connection
                self._keep_alive = None   # Do not cancel ourselves
                await self._close()
