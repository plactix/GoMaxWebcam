"""
A GoPro's Bluetooth side, in place of bleak's BleakClient.

It reads requests and builds answers with GoPro's own message definitions (the
open-gopro package), so a request with a wrong or missing field fails here as
it would on a camera. Packets are split into 20 bytes in both directions.
"""

from __future__ import annotations

import asyncio
from typing import Any

from open_gopro.models.proto import cohn_pb2, network_management_pb2, response_generic_pb2

COMMAND, COMMAND_REPLY = "0072", "0073"
SETTING, SETTING_REPLY = "0074", "0075"
QUERY, QUERY_REPLY = "0076", "0077"
NETWORK, NETWORK_REPLY = "0091", "0092"

OK = response_generic_pb2.EnumResultGeneric.RESULT_SUCCESS
NM = network_management_pb2
P = NM.EnumProvisioning
S = NM.EnumScanning


def short(uuid: str) -> str:
    return uuid[4:8]


class FakeBluetoothGoPro:
    """Use as `BleakClient(address)`; the instance is its own factory."""

    def __init__(self, networks: dict[str, str] | None = None, **state: Any) -> None:
        self.networks = networks if networks is not None else {"Home": "secret"}
        self.saved_networks: set[str] = set()
        self.unsupported: set[str] = set()
        self.decoys = 0                 # Extra networks, to need several pages
        self.address = "192.168.1.50"
        self.password = "cam-password"
        self.certificate = "-----BEGIN CERTIFICATE-----\n" + "A" * 1200 + "\n-----END CERTIFICATE-----\n"
        self.provisioned = False
        self.joined = ""
        self.polls_until_online = 2     # Status requests until it has an address
        self.silent: set[tuple[int, int]] = set()   # Requests it does not answer
        self.webcam = False             # Refuses the shutter and mode changes
        self.recording = False
        self.mode = 1000
        self.battery = 87
        self.asleep = False
        self.requests: list[tuple[int, ...]] = []
        self.mistakes: list[str] = []   # Requests a camera would not understand
        self.clock: bytes = b""
        self.certificates_made = 0
        self.pair_error: Exception | None = None
        self.refuse_notify = False
        self.keep_alives = 0
        self.wifi_hangs = False         # Searches start but never end
        self.hides_address = False    # As a HERO13 with older access
        self.frozen = False             # Connects but answers nothing
        self.silent_join = False        # Never says how joining ended
        self.refused_searches = 0       # As right after waking up
        self.connections = 0
        self.is_connected = False
        for name, value in state.items():
            assert hasattr(self, name), name
            setattr(self, name, value)
        self._notify: dict[str, Any] = {}
        self._parts: dict[str, tuple[int, bytearray]] = {}

    # -- bleak's interface ----------------------------------------------

    def __call__(self, address: str, **kwargs: Any) -> FakeBluetoothGoPro:
        return self

    async def connect(self) -> None:
        self.is_connected = True
        self.asleep = False
        self.connections += 1

    async def disconnect(self) -> None:
        self.is_connected = False
        self._notify.clear()

    async def pair(self) -> None:
        if self.pair_error:
            raise self.pair_error

    async def start_notify(self, uuid: str, callback: Any) -> None:
        if self.refuse_notify:
            raise OSError("insufficient authentication")
        self._notify[short(uuid)] = callback

    async def write_gatt_char(self, uuid: str, packet: bytes, response: bool = False) -> None:
        assert self.is_connected, "written while disconnected"
        assert len(packet) <= 20, "GoPro allows 20 bytes per packet"
        channel = short(uuid)
        if packet[0] & 0x80:
            size, data = self._parts[channel]
            assert size is not None, "GATT error 209: short header on a message of several packets"
            data.extend(packet[1:])
        elif packet[0] & 0x20:
            size, data = (packet[0] & 0x1F) << 8 | packet[1], bytearray(packet[2:])
        else:
            size, data = packet[0] & 0x1F, bytearray(packet[1:])
        short_header = not packet[0] & 0xA0
        self._parts[channel] = (None if short_header else size, data)
        assert len(data) <= size
        if len(data) == size:
            try:
                self._handle(channel, bytes(data))
            except Exception as e:
                self.mistakes.append(f"{bytes(data).hex()}: {e!r}")  # The app may ignore the error
                raise

    def _send(self, channel: str, message: bytes) -> None:
        """Answer after a moment, like a camera."""
        packets = [(bytes([0x20 | len(message) >> 8, len(message) & 0xFF]) + message)[:20]]
        rest = message[18:]
        packets += [bytes([0x80 | i // 19 % 16]) + rest[i:i + 19] for i in range(0, len(rest), 19)]

        def deliver() -> None:
            for packet in packets:
                if channel in self._notify:
                    self._notify[channel](None, bytearray(packet))

        asyncio.get_running_loop().call_later(0.002, deliver)

    def _proto(self, channel: str, feature: int, action: int, message: Any) -> None:
        self._send(channel, bytes([feature, action]) + message.SerializeToString())

    # -- Requests -------------------------------------------------------

    def _handle(self, channel: str, data: bytes) -> None:
        if self.frozen:
            return
        if channel == SETTING:
            assert data == bytes([0x5B, 1, 0x42])
            self.keep_alives += 1
            self._send(SETTING_REPLY, bytes([0x5B, 0]))
        elif channel == NETWORK or data[0] in (0xF1, 0xF5):
            self.requests.append((data[0], data[1]))
            if (data[0], data[1]) not in self.silent:
                self._handle_proto(channel, data[0], data[1], data[2:])
        else:
            self.requests.append(tuple(data))
            self._handle_plain(channel, data)

    def _handle_plain(self, channel: str, data: bytes) -> None:
        if channel == QUERY:
            assert data[0] == 0x13
            values = {10: bytes([self.recording]), 70: bytes([self.battery]), 96: self.mode.to_bytes(4, "big")}
            body = b"".join(bytes([i, len(values[i])]) + values[i] for i in data[1:])
            return self._send(QUERY_REPLY, bytes([0x13, 0]) + body)
        command, result = data[0], 0
        if command in (0x01, 0x3E):
            assert data[1] == len(data) - 2
            value = int.from_bytes(data[2:], "big")
            if self.webcam:
                result = 1
            elif command == 0x01:
                self.recording = bool(value) and self.mode != 1001  # A photo ends by itself
            else:
                self.mode = value
        elif command == 0x0F:
            assert data[1] == 10 == len(data) - 2
            self.clock = bytes(data[2:])
        elif command == 0x05:
            self.asleep = True
        elif command == 0x17:
            self.wifi_hangs = self.wifi_hangs and data != bytes([0x17, 1, 0])
        elif command != 0x18:
            result = 2
        self._send(COMMAND_REPLY, bytes([command, result]))

    def _handle_proto(self, channel: str, feature: int, action: int, body: bytes) -> None:
        reply = {NETWORK: NETWORK_REPLY, QUERY: QUERY_REPLY, COMMAND: COMMAND_REPLY}[channel]
        answer = action | 0x80
        generic = response_generic_pb2.ResponseGeneric(result=OK)

        if (feature, action) == (0x03, 0x01):
            request = NM.RequestPairingFinish.FromString(body)
            assert request.result == NM.EnumPairingFinishState.SUCCESS
            self._proto(reply, feature, answer, generic)
        elif (feature, action) == (0x02, 0x02):
            NM.RequestStartScan.FromString(body)
            if self.refused_searches:
                self.refused_searches -= 1
                return self._send(reply, bytes([feature, action, 0x08, 3]))  # Seen on a HERO13
            self._proto(reply, feature, answer, NM.ResponseStartScanning(result=OK, scanning_state=S.SCANNING_STARTED))
            if self.wifi_hangs:
                return
            self._proto(reply, feature, 0x0B, NM.NotifStartScanning(
                scanning_state=S.SCANNING_STARTED, total_configured_ssid=0))
            self._proto(reply, feature, 0x0B, NM.NotifStartScanning(
                scanning_state=S.SCANNING_SUCCESS, scan_id=7, total_entries=len(self._entries()),
                total_configured_ssid=len(self.saved_networks)))
        elif (feature, action) == (0x02, 0x03):
            request = NM.RequestGetApEntries.FromString(body)
            assert request.scan_id == 7
            entries = self._entries()
            assert request.start_index + request.max_entries <= len(entries)
            page = entries[request.start_index:request.start_index + request.max_entries]
            self._proto(reply, feature, answer, NM.ResponseGetApEntries(result=OK, scan_id=7, entries=page))
        elif (feature, action) == (0x02, 0x04):
            request = NM.RequestConnect.FromString(body)
            assert request.ssid in self.saved_networks
            self._join(reply, answer, request.ssid, None, NM.ResponseConnect)
        elif (feature, action) == (0x02, 0x05):
            request = NM.RequestConnectNew.FromString(body)
            assert request.bypass_eula_check
            self._join(reply, answer, request.ssid, request.password, NM.ResponseConnectNew)
        elif (feature, action) == (0xF1, 0x67):
            assert cohn_pb2.RequestCreateCOHNCert.FromString(body).override
            self.provisioned = True
            self.certificates_made += 1
            self.hides_address = False
            self._proto(reply, feature, answer, generic)
        elif (feature, action) == (0xF1, 0x65):
            assert cohn_pb2.RequestSetCOHNSetting.FromString(body).cohn_active
            self._proto(reply, feature, answer, generic)
        elif (feature, action) == (0xF5, 0x6F):
            cohn_pb2.RequestGetCOHNStatus.FromString(body)
            self._proto(reply, feature, answer, self._cohn_status())
        elif (feature, action) == (0xF5, 0x6E):
            # A status that nobody asked for arrives first
            self._proto(reply, feature, 0xEF, self._cohn_status())
            self._proto(reply, feature, answer, cohn_pb2.ResponseCOHNCert(result=OK, cert=self.certificate))
        else:
            raise AssertionError(f"unexpected request {feature:02x} {action:02x}")

    def _entries(self) -> list[Any]:
        names = [*(f"Neighbour {i}" for i in range(self.decoys)), *self.networks]
        return [NM.ResponseGetApEntries.ScanEntry(
            ssid=name, signal_strength_bars=3, signal_frequency_mhz=5180,
            scan_entry_flags=1 | 2 * (name in self.saved_networks) | 16 * (name in self.unsupported),
        ) for name in names]

    def _join(self, reply: str, answer: int, ssid: str, password: str | None, kind: Any) -> None:
        self._proto(reply, 2, answer, kind(result=OK, provisioning_state=P.PROVISIONING_STARTED, timeout_seconds=1))
        known = password is None
        # A saved network only works if its password did not change
        good = self.networks.get(ssid) == ("saved" if known else password)
        if good:
            self.joined = ssid
        state = (P.PROVISIONING_SUCCESS_OLD_AP if known else P.PROVISIONING_SUCCESS_NEW_AP) if good \
            else P.PROVISIONING_ERROR_PASSWORD_AUTH
        self._proto(reply, 2, 0x0C, NM.NotifProvisioningState(provisioning_state=P.PROVISIONING_STARTED))
        if not self.silent_join:
            self._proto(reply, 2, 0x0C, NM.NotifProvisioningState(provisioning_state=state))

    def _cohn_status(self) -> Any:
        status = cohn_pb2.NotifyCOHNStatus(
            status=cohn_pb2.COHN_PROVISIONED if self.provisioned else cohn_pb2.COHN_UNPROVISIONED,
            state=cohn_pb2.COHN_STATE_ConnectingToNetwork, enabled=self.provisioned, ssid=self.joined,
        )
        if self.provisioned:
            status.username, status.password = "gopro", self.password
            if self.polls_until_online > 0:
                self.polls_until_online -= 1
            elif self.joined and not self.hides_address:
                status.state, status.ipaddress = cohn_pb2.COHN_STATE_NetworkConnected, self.address
        return status
