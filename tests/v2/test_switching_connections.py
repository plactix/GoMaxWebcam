"""Moving between USB and Wi-Fi, with the real transports and one pretend camera."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from fake_gopro import FakeGoPro, serve

from gomaxwebcam import standby, transport_manager
from gomaxwebcam.dashboard.status_tracker import CameraStatusTracker
from gomaxwebcam.discovery import is_usb_address
from gomaxwebcam.events import EventBus
from gomaxwebcam.pipeline.frame_pipeline import FramePipeline, PipelineState
from gomaxwebcam.transport.camera_http import CameraHttpClient
from gomaxwebcam.transport.cohn import COHNTransport
from gomaxwebcam.transport.usb import USBTransport
from gomaxwebcam.transport_manager import ManagerState, TransportManager, TransportManagerConfig

pytestmark = pytest.mark.no_gopro_needed
DEVICE = SimpleNamespace(serial_number="C1234567890212", serial_suffix="212", camera_ip="", description="GoPro")


class Rig:
    """One camera that can be plugged in and out, and whose USB network can be dead."""

    def __init__(self, monkeypatch, priority=("USB", "COHN")):
        self.camera = FakeGoPro(ffmpeg="no-such-program")
        self.camera._start_video = lambda: None
        self.server = serve(self.camera, port=0)
        port = self.server.server_address[1]
        self.plugged = False
        self.usb_works = self.wifi_works = True
        rig = self

        async def find():
            return DEVICE if rig.plugged else None
        monkeypatch.setattr("gomaxwebcam.discovery.find_gopro_device", find)
        monkeypatch.setattr(transport_manager, "USB_POLL_INITIAL_DELAY_S", 0.01)
        monkeypatch.setattr(transport_manager, "PLUG_IN_CHECK_INTERVAL_S", 0.02)
        monkeypatch.setattr("gomaxwebcam.transport.usb.UNPLUG_CHECK_INTERVAL_S", 0.02)

        class Client(CameraHttpClient):
            def __init__(self, over):
                super().__init__("127.0.0.1", port, wired=over == "USB")
                self.over = over

            async def request(self, path, params=None, timeout=3.0):
                if not (rig.usb_works and rig.plugged if self.over == "USB" else rig.wifi_works):
                    await asyncio.sleep(0.05)
                    raise httpx.ConnectTimeout("")
                return await super().request(path, params, timeout)

        self.usb = USBTransport()

        async def discover(timeout=10.0):
            rig.usb._device_info = await find()
            rig.usb._gopro = Client("USB") if rig.plugged else None
            return rig.plugged
        self.usb.discover = discover
        self.wifi = COHNTransport(ip_address="127.0.0.1", password="x")

        async def open_wifi():
            rig.wifi._gopro = Client("COHN")
            await rig.wifi._gopro.open()
        self.wifi._open_at_known_or_new_address = open_wifi
        self.wifi.answers = AsyncMock(side_effect=lambda: rig.wifi_works)

        self.manager = TransportManager(EventBus(), TransportManagerConfig(
            priority=list(priority), usb_poll_interval_s=0.1, backoff_base_s=0.1))
        self.manager._check_usb_presence = find
        self.manager.register_transport("USB", self.usb)
        self.manager.register_transport("COHN", self.wifi)
        self.freezes = 0
        self.manager.on_freeze = self._froze

    def _froze(self):
        self.freezes += 1

    def webcam_requests(self):
        return [r for r in self.camera.requests if "/webcam/st" in r and "status" not in r or "/exit" in r]

    async def until(self, name, timeout=8.0):
        async with asyncio.timeout(timeout):
            while self.manager.active_transport_name != name or self.manager.state != ManagerState.ACTIVE:
                await asyncio.sleep(0.02)


@pytest.fixture
async def rig(monkeypatch):
    rig = Rig(monkeypatch)
    yield rig
    await rig.manager.stop()
    rig.server.shutdown()
    rig.server.server_close()


async def test_a_silent_usb_camera_never_disturbs_the_wifi_picture(rig):
    """A HERO13 was on the USB bus without answering: the picture restarted every 10 seconds."""
    await rig.manager.start()
    await rig.until("COHN")
    before = len(rig.webcam_requests())
    rig.usb_works, rig.plugged = False, True
    await asyncio.sleep(1.0)
    assert rig.manager.active_transport_name == "COHN" and rig.wifi.is_streaming
    assert rig.freezes == 0 and len(rig.webcam_requests()) == before
    assert rig.manager.usb_silent
    tracker = CameraStatusTracker()
    tracker.set_sources(rig.manager, None)
    assert "does not answer" in tracker._collect_status().connection_note

    rig.usb_works = True  # It does answer later: now it moves, once
    await rig.until("USB")
    assert rig.usb.is_streaming and not rig.wifi.is_connected and rig.freezes == 1


async def test_unplugging_goes_on_over_wifi_and_back(rig):
    rig.plugged = True
    await rig.manager.start()
    await rig.until("USB")
    for _ in range(2):
        rig.plugged = False
        await rig.until("COHN")
        assert rig.wifi.is_streaming
        rig.plugged = True
        await rig.until("USB")
        assert rig.usb.is_streaming
    assert rig.freezes == 4


async def test_switching_by_hand_to_something_that_does_not_work(rig):
    rig.plugged, rig.wifi_works = True, False
    await rig.manager.start()
    await rig.until("USB")
    assert not await rig.manager.force_failover("COHN")
    assert rig.usb.is_streaming and rig.freezes == 0


async def test_a_choice_by_hand_lasts_until_the_cable_is_plugged_in_again(rig):
    rig.plugged = True
    await rig.manager.start()
    await rig.until("USB")
    assert await rig.manager.force_failover("COHN")
    await asyncio.sleep(0.3)
    assert rig.manager.active_transport_name == "COHN"
    rig.plugged = False
    await asyncio.sleep(0.2)
    rig.plugged = True
    await rig.until("USB")


async def test_wifi_first_stays_on_wifi(monkeypatch):
    rig = Rig(monkeypatch, priority=("COHN", "USB"))
    try:
        await rig.manager.start(preferred="COHN")
        rig.plugged = True
        await asyncio.sleep(0.4)
        assert rig.manager.active_transport_name == "COHN" and rig.freezes == 0
    finally:
        await rig.manager.stop()
        rig.server.shutdown()
        rig.server.server_close()


async def test_bluetooth_gets_wifi_ready_while_usb_is_used(rig):
    rig.plugged, rig.wifi_works = True, False
    await rig.manager.start()
    await rig.until("USB")

    async def join():
        rig.wifi_works = True
        return True
    joins = AsyncMock(side_effect=join)
    watch = standby.WifiStandby(rig.manager, joins)
    await watch.step(0.0)
    assert joins.await_count == 0  # The USB picture starts first
    await watch.step(standby.SETTLE_S)
    assert joins.await_count == 1 and rig.manager.wifi_standby == "ready"
    await watch.step(standby.SETTLE_S + standby.CHECK_INTERVAL_S)
    assert joins.await_count == 1
    rig.plugged = False
    await rig.until("COHN")
    assert rig.freezes == 1


async def test_bluetooth_is_not_tried_all_the_time(rig):
    rig.plugged, rig.wifi_works = True, False
    await rig.manager.start()
    await rig.until("USB")
    joins = AsyncMock(return_value=False)
    watch = standby.WifiStandby(rig.manager, joins)
    for now in range(0, 1000):
        await watch.step(float(now))
    assert joins.await_count == 3 and rig.manager.wifi_standby == "unavailable"


@pytest.mark.parametrize("known, asked", [("", 1), ("ready", 0)])
async def test_a_camera_that_was_switched_off_is_not_woken(known, asked):
    wifi = SimpleNamespace(has_credentials=True, answers=AsyncMock(return_value=True))
    usb = SimpleNamespace(is_streaming=True)
    manager = SimpleNamespace(
        registered_transports={"COHN": wifi}, active_transport=usb, active_transport_name="USB",
        state=ManagerState.ACTIVE, wifi_standby="")
    joins = AsyncMock(return_value=False)
    watch = standby.WifiStandby(manager, joins)
    await watch.step(0.0)
    manager.wifi_standby = known
    manager.active_transport, manager.active_transport_name = None, ""
    manager.state = ManagerState.RECOVERING
    await watch.step(1.0)
    await watch.step(2.0)
    assert joins.await_count == asked


def test_pictures_from_the_old_connection_do_not_end_a_switch():
    pipeline = FramePipeline()
    pipeline._vcam_sink = MagicMock()
    pipeline._state = PipelineState.STREAMING
    frame = MagicMock()
    pipeline.freeze(hold=True)
    pipeline._on_decoded_frame(frame)
    assert pipeline.state == PipelineState.FREEZE_FRAME
    pipeline.unfreeze()
    pipeline._on_decoded_frame(frame)
    assert pipeline.state == PipelineState.STREAMING


def test_the_usb_address_is_not_taken_for_a_wifi_address():
    assert is_usb_address("172.22.112.51")
    assert not is_usb_address("10.0.0.213") and not is_usb_address("172.16.0.51")
