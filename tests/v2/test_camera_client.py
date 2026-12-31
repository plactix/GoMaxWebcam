"""USB transport against tools/fake_gopro.py over real HTTP (no video, no ffmpeg)."""

import importlib.util
import shutil
from pathlib import Path

import pytest

from gomaxwebcam import discovery
from gomaxwebcam.transport import http_transport
from gomaxwebcam.transport.base import TransportState
from gomaxwebcam.transport.camera_http import CameraHttpClient, CameraHttpError
from gomaxwebcam.transport.usb import USBTransport

_path = Path(__file__).resolve().parents[2] / "tools/fake_gopro.py"
_spec = importlib.util.spec_from_file_location("fake_gopro", _path)
fake_gopro = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fake_gopro)


@pytest.fixture
def camera(monkeypatch):
    camera = fake_gopro.FakeGoPro()
    camera.knobs.update(no_video=True, start_delay=0.0)
    server = fake_gopro.serve(camera, port=0)
    monkeypatch.setenv("GOMAXWEBCAM_CAMERA_HOST", f"127.0.0.1:{server.server_address[1]}")
    monkeypatch.setattr(http_transport, "WEBCAM_STATUS_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(http_transport, "RESTART_PAUSE_S", 0.4)
    yield camera
    server.shutdown()
    server.server_close()


async def connected(**settings):
    transport = USBTransport(**settings)
    assert await transport.discover() and await transport.connect()
    return transport


async def test_whole_session(camera):
    transport = await connected()
    assert transport.gopro_handle.info["model_name"] == "HERO13 Black"
    assert await transport.start_stream()
    assert camera.webcam_status == fake_gopro.HIGH_POWER_PREVIEW
    assert transport.supported_resolutions == [7, 12]
    assert transport.supported_fovs == [0, 2, 3, 4]

    # A restart must not leave webcam mode: cameras then refuse to start again
    before = len(camera.requests)
    await transport.stop_stream()
    transport.configure_stream(resolution=7, fov=4)
    assert (await transport.start_stream()).width == 1280
    assert camera.stream_args[:2] == (7, 4)
    assert not any("exit" in r for r in camera.requests[before:])

    await transport.disconnect()
    assert camera.webcam_status == fake_gopro.OFF
    assert transport.state == TransportState.DISCONNECTED


async def test_missing_resolution_uses_the_nearest(camera):
    transport = await connected(resolution=4)
    assert (await transport.start_stream()).height == 720
    assert transport.resolution == 4  # The choice is kept for other cameras
    await transport.disconnect()


async def test_camera_that_gives_no_list(camera):
    camera.knobs["model"] = "HERO9 Black"
    transport = await connected(resolution=4)
    assert (await transport.start_stream()).height == 480
    assert transport.supported_resolutions == []
    await transport.disconnect()


@pytest.mark.parametrize("error, words", [(4, "busy"), (7, "not available"), (42, "error 42")])
async def test_refusals_are_explained(camera, error, words):
    camera.knobs["webcam_error"] = error
    transport = await connected()
    assert await transport.start_stream() is None
    assert words in transport.stats.last_error
    assert camera.webcam_status == fake_gopro.OFF
    await transport.disconnect()


async def test_refused_view_falls_back_and_is_remembered(camera):
    camera.knobs["model"] = "HERO9 Black"  # No SuperView, and it does not say so
    transport = await connected(fov=3)
    assert await transport.start_stream()
    assert camera.stream_args[:2] == (12, 0)
    assert transport.active_settings == (12, 0) and transport.fov == 3
    assert transport.supported_fovs == [0, 2, 4]

    before = len(camera.requests)
    await transport.stop_stream()
    assert await transport.start_stream()
    assert sum("webcam/start" in r for r in camera.requests[before:]) == 1
    await transport.disconnect()


async def test_refused_resolution_falls_back(camera):
    camera.knobs["bad_res"] = 7
    transport = await connected(resolution=7)
    assert (await transport.start_stream()).height == 1080
    assert transport.supported_resolutions == [12]
    await transport.disconnect()


async def test_unreachable_camera(camera):
    camera.knobs["unplugged"] = True
    transport = USBTransport()
    await transport.discover()
    assert not await transport.connect()
    assert "not responding" in transport.stats.last_error


def _addresses(*addresses):
    import socket
    from types import SimpleNamespace
    return lambda: {f"eth{i}": [SimpleNamespace(family=socket.AF_INET, address=a)]
                    for i, a in enumerate(addresses)}


@pytest.mark.parametrize("addresses, expected", [
    (["192.168.1.20", "172.22.112.56"], "172.22.112.51"),
    (["192.168.1.20", "172.17.0.1", "172.20.10.4"], None),
    ([], None),
])
def test_finding_the_camera_by_its_network(monkeypatch, addresses, expected):
    import psutil
    monkeypatch.setattr(psutil, "net_if_addrs", _addresses(*addresses))
    assert discovery.camera_ip_from_network() == expected


# -- Home network (HTTPS with a password and the camera's own certificate) ---

@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
async def test_https_camera_checks_password_and_certificate(tmp_path):
    cert, key = fake_gopro.make_cert(tmp_path / "camera")
    other_cert, _ = fake_gopro.make_cert(tmp_path / "other")
    camera = fake_gopro.FakeGoPro()
    server = fake_gopro.serve(camera, port=0, cert=str(cert), key=str(key), password="right")

    def client(password="right", certificate=cert):
        return CameraHttpClient(
            "127.0.0.1", server.server_address[1], username="gopro",
            password=password, certificate=certificate.read_text())
    try:
        good = client()
        await good.open()
        assert good.info["model_name"] == "HERO13 Black"
        await good.close()
        for bad in (client(password="wrong"), client(certificate=other_cert)):
            with pytest.raises(CameraHttpError) as error:
                await bad.open()
            assert error.value.credentials
            await bad.close()
    finally:
        server.shutdown()
        server.server_close()


async def test_the_lens_has_a_name(camera):
    transport = await connected()
    lens = transport.gopro_handle.lens
    assert await lens() == "standard"
    camera.knobs["lens"] = 4
    assert await lens() == "Macro"
    camera.knobs["lens"] = 77
    assert await lens() == "unknown lens 77"
    camera.knobs["lens"] = None  # Cameras that do not report it
    assert await lens() == ""
    camera.knobs["garbage"] = True
    assert await lens() == ""
