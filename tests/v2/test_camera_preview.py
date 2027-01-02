"""The picture in the dashboard while the webcam is off."""

import asyncio
import socket
import sys
import threading
import time
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import av
import httpx
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from fake_gopro import FakeGoPro, serve

from gomaxwebcam import camera_preview
from gomaxwebcam.camera_preview import CameraPreview
from gomaxwebcam.events import EventBus
from gomaxwebcam.transport.camera_http import CameraHttpClient
from gomaxwebcam.transport.usb import USBTransport
from gomaxwebcam.transport_manager import ManagerState, TransportManager

pytestmark = [pytest.mark.no_gopro_needed, pytest.mark.asyncio]


class Video:
    """Sends a moving test picture as a camera does. Needs no ffmpeg program, which CI machines lack."""

    def __init__(self, port: int) -> None:
        self._target = ("127.0.0.1", port)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._send, daemon=True)
        self._thread.start()

    def write(self, data) -> int:
        data = bytes(data)
        for start in range(0, len(data), 1316):
            self._socket.sendto(data[start:start + 1316], self._target)
        return len(data)

    def _send(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as self._socket, \
                av.open(self, "w", format="mpegts") as out:
            stream = out.add_stream("mpeg2video", rate=30)
            stream.width, stream.height, stream.pix_fmt, stream.gop_size = 1280, 720, "yuv420p", 15
            number = 0
            while not self._stop.is_set():
                picture = np.full((720, 1280, 3), number * 5 % 256, np.uint8)
                frame = av.VideoFrame.from_ndarray(picture, format="bgr24")
                frame.pts, frame.time_base = number, Fraction(1, 30)
                out.mux(stream.encode(frame))
                number += 1
                time.sleep(1 / 30)

    def kill(self) -> None:
        self._stop.set()

    def wait(self) -> None:
        self._thread.join(5)


@pytest.fixture
async def rig():
    camera = FakeGoPro(ffmpeg="none")
    camera._start_video = lambda: setattr(camera, "_video", Video(camera.stream_args[2]))
    server = serve(camera, port=0)
    client = CameraHttpClient("127.0.0.1", server.server_address[1])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    manager = SimpleNamespace(
        suspended=True, control_client=AsyncMock(return_value=client), drop_control_client=AsyncMock())
    preview = CameraPreview(manager, port)
    yield SimpleNamespace(camera=camera, manager=manager, preview=preview, port=port)
    await preview.stop()
    await client.close()
    server.shutdown()
    camera.stop_webcam(0)


async def picture(preview, seconds=10.0):
    async with asyncio.timeout(seconds):
        while (frame := preview.watch()) is None:
            await asyncio.sleep(0.05)
    return frame


async def test_shows_the_camera_also_while_it_records(rig):
    frame = await picture(rig.preview)
    assert frame.shape == (720, 1280, 3)  # The camera's own size
    async with httpx.AsyncClient() as http:
        client = await rig.manager.control_client()
        await http.get(f"{client.base_url}/gopro/camera/shutter/start")
    assert rig.camera.knobs["recording"]
    before = rig.preview._frame_at
    await asyncio.sleep(0.5)
    assert rig.preview._frame_at > before


async def test_stops_when_nobody_looks_and_frees_the_port(rig, monkeypatch):
    monkeypatch.setattr(camera_preview, "IDLE_AFTER_S", 0.3)
    rig.preview.watch()
    async with asyncio.timeout(8):
        while not rig.preview._task.done():
            await asyncio.sleep(0.05)
    assert rig.camera._video is None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", rig.port))


async def test_never_runs_while_the_webcam_is_on_or_the_camera_sleeps(rig):
    rig.manager.suspended = False
    assert rig.preview.watch() is None and rig.preview._task is None
    rig.manager.suspended = True
    rig.preview.sleep()
    assert rig.preview.watch() is None and rig.preview._task is None and "asleep" in rig.preview.error
    rig.preview.camera_answered(True)  # Still on its way to sleep
    assert rig.preview.asleep
    rig.preview.camera_answered(False)
    rig.preview.camera_answered(True)  # Switched on by hand
    assert not rig.preview.asleep


async def test_says_why_there_is_no_picture(rig):
    rig.manager.control_client.return_value = None
    rig.preview.watch()
    await asyncio.sleep(0.05)
    assert rig.preview.error == camera_preview.NO_CAMERA


def manager_with(recover):
    manager = TransportManager(event_bus=EventBus())
    manager._running = manager.suspended = True
    manager._recover_once = AsyncMock(side_effect=recover)
    return manager


async def test_the_preview_ends_before_the_webcam_starts():
    order = []

    async def recover():
        order.append("webcam")
        return True
    manager = manager_with(recover)
    manager.on_resume = AsyncMock(side_effect=lambda: order.append("preview ended"))
    await manager.reconnect()
    assert order == ["preview ended", "webcam"]


async def test_asking_twice_does_not_restart_a_connection_that_just_came_up():
    async def recover():
        await asyncio.sleep(0.05)
        manager._state = ManagerState.ACTIVE
        return True
    manager = manager_with(recover)
    assert await asyncio.gather(manager.reconnect(), manager.reconnect()) == [True, True]
    assert manager._recover_once.await_count == 1


async def test_a_usb_camera_known_to_be_silent_costs_no_time():
    usb = USBTransport()
    usb._device_info = SimpleNamespace()
    usb._gopro = SimpleNamespace(
        ip_address="172.29.199.51", open=AsyncMock(side_effect=ConnectionError("The camera is not responding.")))
    with patch("gomaxwebcam.transport.usb._has_network_for", return_value=False):
        assert not await usb.connect() and not await usb.connect()
        usb._gopro.open.assert_awaited_once()  # The second time Windows had the answer
    with patch("gomaxwebcam.transport.usb._has_network_for", return_value=True):
        await usb.connect()
        assert usb._gopro.open.await_count == 2
