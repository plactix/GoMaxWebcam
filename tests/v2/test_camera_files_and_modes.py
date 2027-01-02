"""Photos, videos, recording settings and picture sizes, against the simulated camera."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from gomaxwebcam.camera_api import CameraAPI, group_members, proxy_path
from gomaxwebcam.config import Config, VideoSection
from gomaxwebcam.dashboard.app import create_app
from gomaxwebcam.events import EventBus
from gomaxwebcam.pipeline.frame_pipeline import output_size
from gomaxwebcam.transport.camera_http import CameraHttpClient
from gomaxwebcam.transport.http_transport import resolution_size
from gomaxwebcam.transport_manager import TransportManager

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import fake_gopro  # noqa: E402

pytestmark = pytest.mark.no_gopro_needed
VIDEO = bytes(range(256)) * 20


@pytest.fixture
def camera():
    camera = fake_gopro.FakeGoPro(ffmpeg="none")
    camera.contents = {"GL010001.LRV": VIDEO}
    server = fake_gopro.serve(camera, port=0)
    camera.port = server.server_address[1]
    yield camera
    server.shutdown()


@pytest.fixture
async def page(camera):
    client = CameraHttpClient("127.0.0.1", camera.port)
    app = create_app(auth_token="t")
    app.state.orchestrator = SimpleNamespace(transport_manager=SimpleNamespace(
        active_transport=SimpleNamespace(gopro_handle=client), drop_control_client=AsyncMock()))
    headers = {"Authorization": "Bearer t"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t", headers=headers) as http:
        yield http
    await client.close()


async def test_files_are_described(page):
    files = {f["filename"]: f for f in (await page.get("/api/media/list")).json()["files"]}
    assert files["GX010001.MP4"]["video"] and files["GX010001.MP4"]["proxy"] == "100GOPRO/GL010001.LRV"
    assert files["GX010002.MP4"]["proxy"] == ""  # The camera kept no small version
    assert files["G0010010.JPG"]["members"] == [f"100GOPRO/G00100{n}.JPG" for n in (10, 11, 13)]


async def test_a_video_can_be_played_and_jumped_in(page):
    whole = await page.get("/api/media/view", params={"path": "100GOPRO/GL010001.LRV"})
    assert whole.status_code == 200 and whole.content == VIDEO and whole.headers["content-type"] == "video/mp4"
    part = await page.get("/api/media/view", params={"path": "100GOPRO/GL010001.LRV"}, headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == VIDEO[10:20]
    assert part.headers["content-range"] == f"bytes 10-19/{len(VIDEO)}"


async def test_what_cannot_be_shown_is_refused(page):
    assert (await page.get("/api/media/view", params={"path": "100GOPRO/x.html"})).status_code == 400
    assert (await page.get("/api/media/view", params={"path": "100GOPRO/GX999999.MP4"})).status_code == 404


async def test_large_photo_and_deleting(page, camera):
    await page.get("/api/media/thumbnail", params={"path": "100GOPRO/GOPR0003.JPG", "large": "1"})
    assert (await page.request("DELETE", "/api/media/file", json={"path": "100GOPRO/GOPR0003.JPG"})).json()["ok"]
    assert "GOPR0003.JPG" not in camera.files
    assert any(r.startswith("/gopro/media/screennail") for r in camera.requests)


async def test_recording_settings_come_from_the_camera(page, camera):
    settings = (await page.get("/api/camera/recording-settings")).json()["settings"]
    assert [s["name"] for s in settings] == ["Resolution", "Frames per second", "Lens", "HyperSmooth"]
    assert {"id": 100, "name": "5.3K 16:9"} in settings[0]["options"] and settings[0]["value"] == 1
    assert (await page.post("/api/camera/recording-settings", json={"setting": 2, "option": 100})).json()["ok"]
    assert camera.settings[2] == 100
    refused = await page.post("/api/camera/recording-settings", json={"setting": 2, "option": 7})
    assert refused.status_code == 409 and "does not offer" in refused.json()["error"]
    assert (await page.post("/api/camera/recording-settings", json={"setting": 999, "option": 1})).status_code == 409
    assert (await page.post("/api/camera/recording-settings", json={"setting": "2", "option": 1})).status_code == 400


def test_names_of_small_versions_and_bursts():
    assert proxy_path("100GOPRO", "GH020078.MP4") == "100GOPRO/GL020078.LRV"
    assert proxy_path("100GOPRO", "GOPR0003.JPG") == ""
    assert group_members({"n": "GOPR0003.JPG"}) == []
    assert group_members({"n": "G0010008.JPG", "b": "x", "l": "9"}) == []


def test_sizes():
    assert resolution_size(12) == (1920, 1080)
    assert resolution_size(31, "4K") == (3840, 2160)
    assert resolution_size(40, "1440p") == (2560, 1440)
    assert resolution_size(41, "odd") == (1920, 1080)
    size = lambda w, h: output_size(SimpleNamespace(width=w, height=h))  # noqa: E731
    assert size(1280, 720) == size(1920, 1080) == (1920, 1080)
    assert size(3840, 2160) == (3840, 2160)
    assert size(5312, 2988) == (3840, 2160)  # More than virtual cameras accept


def test_a_size_from_the_camera_survives_saving(tmp_path):
    name = VideoSection.resolution_name(31, "4K")
    assert name == "4K@31" and VideoSection(resolution=name).resolution_code() == 31
    assert VideoSection.resolution_name(12, "1080") == "1080p"
    config = Config(config_dir=tmp_path)
    config.video.resolution = name
    config.dashboard.shortcuts = ["pause=Ctrl+k", "home=="]
    config.save()
    loaded = Config.load(config_dir=tmp_path)
    assert loaded.video.resolution == name and loaded.dashboard.shortcuts == ["pause=Ctrl+k", "home=="]
    assert not any(VideoSection.is_resolution(bad) for bad in ("8K", "@3", "a@b", None, 4))


def transport(connected=False):
    t = SimpleNamespace(is_connected=connected, is_streaming=False, gopro_handle="client", discover=AsyncMock(return_value=True))

    async def connect():
        t.is_connected = True
        return True

    async def disconnect():
        t.is_connected = False
    t.connect, t.disconnect = AsyncMock(side_effect=connect), AsyncMock(side_effect=disconnect)
    return t


async def test_files_are_reachable_while_the_webcam_is_off():
    manager, usb = TransportManager(event_bus=EventBus()), transport()
    manager._transports = {"USB": usb}
    manager._running = True
    assert await manager.control_client() is None  # Searching by itself already
    manager.suspended = True
    assert await manager.control_client() == "client" and await manager.control_client() == "client"
    usb.connect.assert_awaited_once()
    await manager.drop_control_client()
    assert not usb.is_connected


async def test_a_switch_by_hand_is_not_undone_while_usb_stays_plugged_in():
    for plugged_in in (True, False):
        manager = TransportManager(event_bus=EventBus())
        manager._transports = {"USB": transport(), "COHN": transport()}
        manager._running, manager._active_name = True, "USB"
        manager._try_start_transport = AsyncMock(return_value=True)
        manager._check_usb_presence = AsyncMock(return_value=object() if plugged_in else None)
        assert await manager.force_failover("COHN")
        assert (manager._usb_poll_task is None) == plugged_in
        manager._stop_usb_poll()


@pytest.mark.parametrize("error, tries", [(httpx.ConnectTimeout, 2), (httpx.ReadTimeout, 1)])
async def test_only_a_command_that_never_arrived_is_sent_again(error, tries):
    client, lost = SimpleNamespace(request=AsyncMock(side_effect=error(""))), AsyncMock()
    with pytest.raises(error):
        await CameraAPI(lambda: client, lost).start_recording()
    assert client.request.await_count == tries
    lost.assert_awaited_once()
