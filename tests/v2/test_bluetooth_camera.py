"""Wi-Fi setup and remote control against a simulated Bluetooth camera."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("open_gopro", reason="GoPro's message definitions have no build for this Python")

from fastapi.testclient import TestClient  # noqa: E402

from gomaxwebcam.ble.cohn import COHNProvisioner  # noqa: E402
from gomaxwebcam.ble.gatt_client import BluetoothError, GoProBLEClient, NoAnswer  # noqa: E402
from gomaxwebcam.ble.remote import COMMANDS, MODES, BluetoothRemote, connect_to  # noqa: E402
from gomaxwebcam.ble.scanner import DiscoveredGoPro  # noqa: E402
from gomaxwebcam.dashboard.app import create_app  # noqa: E402
from gomaxwebcam.provisioning import BLEProvisioningService, ProvisionPhase  # noqa: E402
from gomaxwebcam.transport.camera_http import CameraHttpError  # noqa: E402
from gomaxwebcam.transport.cohn import COHNTransport  # noqa: E402
from gomaxwebcam.transport.cohn_orchestrator import COHNOrchestrator  # noqa: E402
from gomaxwebcam.transport.cohn_persistence import CohnCredentialStore  # noqa: E402

from .fake_ble_gopro import FakeBluetoothGoPro  # noqa: E402

pytestmark = pytest.mark.no_gopro_needed

CAMERA = DiscoveredGoPro(address="AA:BB", name="GoPro 1234", rssi=-50, serial_suffix="1234")


@pytest.fixture
def camera():
    fake = FakeBluetoothGoPro()
    with patch("bleak.BleakClient", fake):
        yield fake
    assert fake.mistakes == []


async def connected(timeout: float = 2.0) -> COHNProvisioner:
    return COHNProvisioner(await connect_to("AA:BB"), timeout=timeout, poll_interval=0.01)


# -- Setup ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_setup_returns_everything_needed(camera):
    steps = []
    creds = await (await connected()).provision("Home", "secret", steps.append)
    assert creds.is_complete and creds.provisioned
    assert (creds.ip_address, creds.username, creds.password) == ("192.168.1.50", "gopro", "cam-password")
    assert creds.certificate == camera.certificate      # Over 1000 bytes, in 20-byte packets
    assert camera.joined == "Home"
    assert camera.certificates_made == 1
    year, rest = int.from_bytes(camera.clock[:2], "big"), camera.clock[2:7]
    assert abs(datetime(year, *rest) - datetime.now()) < timedelta(seconds=10)
    assert steps == ["wifi", "certificate"]


@pytest.fixture
def impatient():
    with patch("gomaxwebcam.ble.cohn.SCAN_TIMEOUT_S", 0.1), patch("gomaxwebcam.ble.cohn.SCAN_PAUSE_S", 0.01):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("length", range(1, 40))
async def test_passwords_of_every_length_arrive(camera, length):
    """A HERO13 refuses messages of 20 to 31 bytes with a short header."""
    camera.networks = {"Home": "p" * length}
    await (await connected()).join_wifi("Home", "p" * length)
    assert camera.joined == "Home"


@pytest.mark.asyncio
async def test_hung_wifi_is_restarted(camera, impatient):
    camera.wifi_hangs = True
    await (await connected()).join_wifi("Home", "secret")
    assert camera.joined == "Home"
    assert (0x17, 1, 1) in camera.requests and (0x17, 1, 0) in camera.requests


@pytest.mark.asyncio
async def test_access_is_replaced_if_the_camera_hides_its_address(camera):
    camera.provisioned = camera.hides_address = True
    with patch("gomaxwebcam.ble.cohn.RENEW_AFTER_S", 0.1):
        creds = await (await connected()).provision("Home", "secret")
    assert creds.is_complete and camera.certificates_made == 1 and camera.clock


@pytest.mark.asyncio
async def test_a_join_that_never_reports_its_end(camera):
    """A HERO13 says nothing when the password is wrong."""
    camera.silent_join, camera.provisioned, camera.polls_until_online = True, True, 0
    with patch("gomaxwebcam.ble.cohn.JOIN_MARGIN_S", -0.9):
        with pytest.raises(BluetoothError, match="Check the password"):
            await (await connected()).join_wifi("Home", "wrong")
        await (await connected()).join_wifi("Home", "secret")
    assert camera.joined == "Home"


@pytest.mark.asyncio
async def test_wifi_that_stays_hung_is_explained(camera, impatient):
    with patch.object(COHNProvisioner, "_restart_wifi"), \
            patch.object(COHNProvisioner, "_scan_wifi", side_effect=NoAnswer("x")), \
            pytest.raises(BluetoothError, match="off and on"):
        await (await connected()).scan_wifi()


@pytest.mark.asyncio
async def test_search_refused_after_waking_is_repeated(camera, impatient):
    camera.refused_searches = 2
    assert [n.ssid for n in await (await connected()).scan_wifi()] == ["Home"]


@pytest.mark.asyncio
async def test_existing_access_is_kept(camera):
    """Other apps may use the camera's password too, so it must not be replaced."""
    camera.provisioned = True
    await (await connected()).provision("Home", "secret")
    assert camera.certificates_made == 0 and camera.clock == b""


@pytest.mark.asyncio
async def test_finds_the_network_on_a_later_page(camera):
    camera.decoys = 45
    networks = await (await connected()).scan_wifi()
    assert len(networks) == 46 and networks[-1].ssid == "Home"
    assert camera.requests.count((0x02, 0x03)) == 3


@pytest.mark.asyncio
async def test_known_network_uses_the_saved_password(camera):
    camera.networks, camera.saved_networks = {"Home": "saved"}, {"Home"}
    await (await connected()).join_wifi("Home", "anything")
    assert (0x02, 0x05) not in camera.requests and camera.joined == "Home"


@pytest.mark.asyncio
async def test_known_network_with_a_changed_password(camera):
    camera.saved_networks = {"Home"}
    await (await connected()).join_wifi("Home", "secret")
    assert camera.joined == "Home"


@pytest.mark.asyncio
@pytest.mark.parametrize("ssid, password, setup, text", [
    ("Home", "wrong", {}, "password is not right"),
    ("home", "secret", {}, "cannot see that Wi-Fi network"),
    ("Home", "secret", {"unsupported": {"Home"}}, "security type"),
    ("Home", "secret", {"polls_until_online": 10_000}, "did not become reachable"),
    ("Home", "secret", {"silent": {(0x02, 0x02)}}, "off and on"),
])
async def test_problems_are_explained(camera, impatient, ssid, password, setup, text):
    for name, value in setup.items():
        setattr(camera, name, value)
    provisioner = await connected(timeout=0.3)
    with patch.object(GoProBLEClient.exchange, "__defaults__", (0.3,)), \
            patch("gomaxwebcam.ble.cohn.COHNProvisioner._network", _quick(COHNProvisioner._network)), \
            pytest.raises(BluetoothError, match=text):
        await provisioner.provision(ssid, password)


def _quick(original):
    async def call(self, action, payload=b"", **kwargs):
        return await original(self, action, payload, **{**kwargs, "timeout": 0.3})
    return call


@pytest.mark.asyncio
async def test_older_cameras_may_ignore_the_optional_steps(camera):
    camera.silent = {(0x03, 0x01)}
    with patch("gomaxwebcam.ble.cohn.COHNProvisioner._network", _quick(COHNProvisioner._network)):
        assert (await (await connected()).provision("Home", "secret")).is_complete


@pytest.mark.asyncio
async def test_reading_access_of_a_camera_without_it(camera):
    creds = await (await connected()).get_credentials()
    assert not creds.provisioned and not creds.password
    assert camera.requests == [(0x03, 0x01), (0xF5, 0x6F)]      # Changed nothing


@pytest.mark.asyncio
async def test_access_can_be_renewed(camera):
    camera.provisioned = True
    await (await connected()).provision("Home", "secret", renew=True)
    assert camera.certificates_made == 1


# -- Connecting ----------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_pairing_is_explained_and_closed(camera):
    camera.pair_error, camera.refuse_notify = OSError("rejected"), True
    with pytest.raises(BluetoothError, match="Pair Device.*remove the GoPro"):
        await connect_to("AA:BB")
    assert not camera.is_connected


@pytest.mark.asyncio
async def test_an_ignored_first_connection_is_tried_again(camera):
    accept, tries = camera.connect, []

    async def ignore_the_first():
        tries.append(1)
        if len(tries) == 1:
            raise TimeoutError
        await accept()
    camera.connect = ignore_the_first
    assert (await connect_to("AA:BB")).is_connected
    assert len(tries) == 2


@pytest.mark.asyncio
async def test_already_paired_is_fine(camera):
    camera.pair_error = OSError("already paired")
    assert (await connect_to("AA:BB")).is_connected


@pytest.mark.asyncio
async def test_cancelling_while_pairing_disconnects(camera):
    async def wait_for_the_user():
        await asyncio.sleep(60)
    camera.pair = wait_for_the_user
    task = asyncio.create_task(connect_to("AA:BB"))
    await asyncio.sleep(0.05)
    assert camera.is_connected
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not camera.is_connected


# -- Service -------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_saves_the_access_and_disconnects(camera, tmp_path):
    path, progress = tmp_path / "cohn_db.json", []
    with patch("gomaxwebcam.provisioning.find_camera", return_value=CAMERA):
        creds = await BLEProvisioningService(path).provision("Home", "secret", on_progress=progress.append)
    assert creds.camera_serial == "1234"
    assert CohnCredentialStore(path).load_credentials("1234").ip_address == "192.168.1.50"
    assert not camera.is_connected
    assert [p.phase for p in progress][-1] is ProvisionPhase.COMPLETE
    percents = [p.progress_pct for p in progress]
    assert percents == sorted(percents)


@pytest.mark.asyncio
async def test_service_reports_a_failure_and_saves_nothing(camera, tmp_path):
    path, progress = tmp_path / "cohn_db.json", []
    service = BLEProvisioningService(path)
    assert await service.provision("Home", "wrong", "AA:BB", on_progress=progress.append) is None
    assert progress[-1].phase is ProvisionPhase.FAILED and "password" in progress[-1].error
    assert not path.exists() and not camera.is_connected


@pytest.mark.asyncio
async def test_cancelling_disconnects(camera, tmp_path):
    camera.polls_until_online = 10_000
    service = BLEProvisioningService(tmp_path / "cohn_db.json")
    task = asyncio.create_task(service.provision("Home", "secret", "AA:BB"))
    while not camera.provisioned:
        await asyncio.sleep(0.01)
    service.cancel()
    assert await asyncio.wait_for(task, 2) is None
    assert not camera.is_connected


@pytest.mark.asyncio
async def test_access_that_cannot_be_saved_is_a_failure(camera, tmp_path):
    progress = []
    with patch.object(CohnCredentialStore, "store_credentials", return_value=False):
        service = BLEProvisioningService(tmp_path / "x.json")
        assert await service.provision("Home", "secret", "AA:BB", on_progress=progress.append) is None
    assert progress[-1].phase is ProvisionPhase.FAILED


@pytest.mark.asyncio
async def test_refused_access_is_renewed_once(camera, tmp_path):
    """An expired certificate would otherwise come back with every setup."""
    camera.provisioned = True
    made_when_tried = []

    class Transport(MagicMock):
        discover = AsyncMock(return_value=True)
        disconnect = AsyncMock()
        credentials_invalid = True

        async def connect(self):
            made_when_tried.append(camera.certificates_made)
            return camera.certificates_made > 0

    with patch("gomaxwebcam.transport.cohn.COHNTransport", Transport), \
            patch("gomaxwebcam.provisioning.get_default_db_path", return_value=tmp_path / "db.json"):
        assert await COHNOrchestrator().provision_and_connect("Home", "secret", ble_mac="AA:BB") is not None
    assert made_when_tried == [0, 1]


# -- Remote --------------------------------------------------------------


def make_remote(**kwargs) -> BluetoothRemote:
    async def find():
        return CAMERA
    return BluetoothRemote(find=find, **kwargs)


def test_commands_match_gopro_s_numbers():
    from open_gopro.models.constants import CmdId
    from open_gopro.models.proto import EnumPresetGroup
    assert {name: CmdId(data[0]).name for name, data in COMMANDS.items()} == {
        "record": "SET_SHUTTER", "stop": "SET_SHUTTER", "highlight": "TAG_HILIGHT", "sleep": "SLEEP",
        "video": "LOAD_PRESET_GROUP", "photo": "LOAD_PRESET_GROUP", "timelapse": "LOAD_PRESET_GROUP",
    }
    assert {EnumPresetGroup.Name(number): name for number, name in MODES.items()} == {
        "PRESET_GROUP_ID_VIDEO": "video", "PRESET_GROUP_ID_PHOTO": "photo", "PRESET_GROUP_ID_TIMELAPSE": "timelapse",
    }


@pytest.mark.asyncio
async def test_remote_controls_the_camera(camera):
    remote = make_remote()
    await remote.connect()
    assert await remote.status() == {"recording": False, "battery": 87, "mode": "video"}
    await remote.command("record")
    assert (await remote.status())["recording"] is True
    await remote.command("highlight")
    await remote.command("stop")
    await remote.command("photo")
    assert await remote.status() == {"recording": False, "battery": 87, "mode": "photo"}
    await remote.command("sleep")
    assert camera.asleep and not remote.connected


@pytest.mark.asyncio
async def test_remote_says_why_a_webcam_does_not_record(camera):
    camera.webcam = True
    remote = make_remote()
    await remote.connect()
    with pytest.raises(BluetoothError, match="while it is a webcam"):
        await remote.command("record")
    await remote.disconnect()


@pytest.mark.asyncio
async def test_remote_keeps_the_camera_awake_and_notices_when_it_leaves(camera):
    remote = make_remote(keep_alive_interval=0.01)
    await remote.connect()
    await asyncio.sleep(0.15)
    assert camera.keep_alives >= 3 and remote.connected
    camera.is_connected = False
    await asyncio.sleep(0.1)
    assert not remote.connected and remote.camera_name == ""


@pytest.mark.asyncio
async def test_an_old_keep_alive_does_not_close_a_new_connection(camera):
    remote = make_remote()
    await remote.connect()
    old = remote._client
    remote._keep_alive.cancel()
    async with remote._lock:                # The old task finds its camera gone and waits for the lock
        camera.is_connected = False
        task = asyncio.create_task(remote._stay_connected())
        await asyncio.sleep(0.01)
        camera.is_connected = True
        remote._client = GoProBLEClient("AA:BB")
        remote._client._client = camera
    await task
    assert remote._client is not old and remote.connected


# -- Dashboard -----------------------------------------------------------


@pytest.fixture
def client(camera):
    app = create_app(auth_token="t")
    with patch("gomaxwebcam.ble.scanner.BLEScanner.scan_once", return_value=[CAMERA]), \
            TestClient(app, headers={"Authorization": "Bearer t"}) as test_client:
        yield test_client


def test_dashboard_remote(client, camera):
    assert client.get("/api/ble/remote").json() == {"ok": True, "connected": False}
    answer = client.post("/api/ble/remote/connect").json()
    assert answer["connected"] and answer["camera_name"] == "GoPro 1234"
    assert client.post("/api/ble/remote/command", json={"command": "record"}).json()["ok"]
    assert client.get("/api/ble/remote").json()["recording"] is True
    assert client.post("/api/ble/remote/command", json={"command": "format"}).status_code == 400
    assert client.post("/api/ble/remote/disconnect").json()["connected"] is False
    assert not camera.is_connected


def test_dashboard_command_without_a_connection(client):
    answer = client.post("/api/ble/remote/command", json={"command": "record"}).json()
    assert answer["ok"] is False and "not connected" in answer["error"]


def test_dashboard_wake(client, camera):
    camera.asleep = True
    with patch("gomaxwebcam.dashboard.app.asyncio.sleep"):
        assert client.post("/api/ble/wake").json()["ok"]
    assert not camera.asleep and not camera.is_connected


def test_searching_for_a_camera_releases_the_remote(client, camera):
    """A connected camera does not show up in searches."""
    client.post("/api/ble/remote/connect")
    found = client.post("/api/wizard/scan", json={"timeout_s": 2}).json()
    assert [c["serial_suffix"] for c in found["cameras"]] == ["1234"]
    assert not camera.is_connected


def test_a_frozen_camera_is_not_called_connected(client, camera):
    camera.frozen = True
    with patch("gomaxwebcam.ble.remote.ALIVE_TIMEOUT_S", 0.05), \
            patch("gomaxwebcam.ble.cohn.COHNProvisioner._network", _quick(COHNProvisioner._network)):
        answer = client.post("/api/ble/remote/connect").json()
    assert not answer["connected"] and "frozen" in answer["error"]
    assert not camera.is_connected


def test_no_camera_found(client):
    with patch("gomaxwebcam.ble.scanner.BLEScanner.scan_once", return_value=[]):
        answer = client.post("/api/ble/remote/connect").json()
    assert answer["ok"] is False and "No GoPro found" in answer["error"]


def test_bluetooth_needs_the_token(camera):
    with TestClient(create_app(auth_token="t")) as anonymous:
        assert anonymous.post("/api/ble/remote/connect").status_code in (401, 403)
        assert anonymous.post("/api/ble/remote/command", json={"command": "stop"}).status_code in (401, 403)


def test_bluetooth_off_is_not_reported_as_no_camera(camera):
    with patch("bleak.BleakScanner", side_effect=OSError("adapter is off")), \
            TestClient(create_app(auth_token="t"), headers={"Authorization": "Bearer t"}) as client:
        assert "adapter is off" in client.post("/api/ble/remote/connect").json()["error"]
        assert "adapter is off" in client.post("/api/wizard/scan", json={"timeout_s": 1}).json()["error"]


def test_wake_leaves_a_connected_remote_alone(client, camera):
    client.post("/api/ble/remote/connect")
    assert client.post("/api/ble/wake").json()["connected"] is True
    assert camera.is_connected


def test_reading_the_access_of_a_camera_set_up_before(client, camera):
    """"Camera already on your Wi-Fi": nothing on the camera changes."""
    camera.provisioned, camera.joined, camera.polls_until_online = True, "Home", 0
    verify = AsyncMock(return_value=("", {"model_name": "HERO13 Black"}))
    with patch("gomaxwebcam.dashboard.app._verify_and_use", verify):
        answer = client.post("/api/ble/auto-connect").json()
    assert answer == {"ok": True, "ip": "192.168.1.50", "camera_name": "GoPro 1234", "model": "HERO13 Black"}
    used = verify.call_args[0][1]
    assert (used.password, used.certificate, used.camera_serial) == ("cam-password", camera.certificate, "1234")
    assert camera.requests == [(0x03, 0x01), (0xF5, 0x6F), (0xF5, 0x6E)]
    assert not camera.is_connected


def test_reading_the_access_of_a_camera_without_it(client):
    assert "has not joined" in client.post("/api/ble/auto-connect").json()["error"]


@pytest.mark.parametrize("old_access_works", [True, False])
def test_a_woken_camera_rejoins_without_a_password(client, camera, old_access_works):
    camera.provisioned = camera.hides_address = True
    camera.networks, camera.saved_networks, camera.polls_until_online = {"Home": "saved"}, {"Home"}, 0
    saved = SimpleNamespace(ip_address="192.168.1.50", password="cam-password")

    async def verify(request, creds):
        works = old_access_works or camera.certificates_made
        return ("", {"model_name": "HERO13 Black"}) if works else ("refused", {})
    with patch("gomaxwebcam.dashboard.app._verify_and_use", verify), \
            patch("gomaxwebcam.dashboard.app.REJOIN_TRIES", 1), \
            patch.object(CohnCredentialStore, "list_cameras", return_value=[saved]):
        answer = client.post("/api/ble/auto-connect").json()
    assert answer["ok"] and answer["ip"] == "192.168.1.50" and camera.joined == "Home"
    assert camera.certificates_made == (0 if old_access_works else 1)


def test_a_camera_that_knows_no_network_here(client, camera):
    camera.provisioned = camera.hides_address = True
    assert "Set up the camera" in client.post("/api/ble/auto-connect").json()["error"]


@pytest.mark.asyncio
async def test_camera_is_found_again_when_another_device_has_its_address():
    """That device's certificate does not match, which must not end the search."""
    transport = COHNTransport("192.168.1.5", "gopro", "pw", "-----BEGIN CERTIFICATE-----")
    tried = []

    async def open_client(address):
        tried.append(address)
        if address == "192.168.1.5":
            raise CameraHttpError("wrong certificate", credentials=True)

    with patch.object(transport, "_open_client", open_client), \
            patch.object(transport, "_find_on_network", AsyncMock(return_value="192.168.1.8")):
        assert await transport.connect()
    assert tried == ["192.168.1.5", "192.168.1.8"] and not transport.credentials_invalid


def test_connected_is_a_plain_bool_with_older_bleak(client, camera):
    """bleak 0.22 returns a wrapper object, which cannot be sent as JSON."""
    class Wrapper:
        def __init__(self, value):
            self.value = value

        def __bool__(self):
            return self.value

    client.post("/api/ble/remote/connect")
    camera.is_connected = Wrapper(True)
    assert client.get("/api/ble/remote").json()["connected"] is True


@pytest.mark.asyncio
async def test_a_connection_the_camera_closed_is_opened_again():
    """Over Wi-Fi a HERO13 closes idle connections now and then."""
    import httpx

    from gomaxwebcam.transport.camera_http import CameraHttpClient
    camera, calls = CameraHttpClient("127.0.0.1"), []

    def answer(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(200, json={})
    camera._client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://camera")
    assert (await camera.request("/gopro/webcam/status")).is_success and len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("webcam, ready", [(2, True), (1, False)])
async def test_a_stream_left_by_a_closed_app_is_taken_over(webcam, ready):
    """A HERO13 over Wi-Fi reports busy for as long as such a stream runs."""
    import httpx

    from gomaxwebcam.transport.camera_http import CameraHttpClient, CameraHttpError
    answers = {"/gopro/camera/info": {"model_name": "HERO13 Black"}, "/gopro/webcam/status": {"status": webcam},
               "/gopro/camera/state": {"status": {"8": 1, "10": 0}}}
    camera = CameraHttpClient("127.0.0.1")
    camera._client = httpx.AsyncClient(base_url="http://camera", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=answers[request.url.path])))
    with patch("gomaxwebcam.transport.camera_http.READY_TIMEOUT_S", 0):
        if ready:
            await camera.open()
        else:
            with pytest.raises(CameraHttpError, match="busy"):
                await camera.open()
    assert camera.is_http_connected is ready
