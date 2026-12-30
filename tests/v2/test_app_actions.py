"""Dashboard actions added in v2.0, and the lifecycle rules behind them."""

import asyncio
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

import gomaxwebcam
from gomaxwebcam import driver, update_checker
from gomaxwebcam.dashboard.app import create_app
from gomaxwebcam.dashboard.status_labels import compute_status_info
from gomaxwebcam.dashboard.status_tracker import CameraStatusTracker
from gomaxwebcam.events import EventBus
from gomaxwebcam.orchestrator import AppOrchestrator
from gomaxwebcam.transport_manager import TransportManager

from .test_transport_manager_advanced import _fast_config, _make_mock_transport

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def client():
    app = create_app(tracker=CameraStatusTracker(), auth_token="t")
    app.state.orchestrator = SimpleNamespace(set_running=AsyncMock(), pipeline=None)
    with TestClient(app) as client:
        client.params = {"token": "t"}
        yield client


def test_every_action_needs_the_token(client):
    client.params = {}
    for path in ("/api/quit", "/api/driver/install", "/api/camera/webcam", "/api/test/start"):
        assert client.post(path, json={}).status_code in (401, 403), path
    for path in ("/api/driver", "/api/update", "/api/test", "/api/settings"):
        assert client.get(path).status_code in (401, 403), path


def test_webcam_switch(client):
    assert client.post("/api/camera/webcam", json={"running": False}).status_code == 200
    client.app.state.orchestrator.set_running.assert_called_with(False)


def test_quit(client):
    client.app.state.request_quit = MagicMock()
    assert client.post("/api/quit").json()["ok"]
    client.app.state.request_quit.assert_called_once()


def test_driver_install_reports_a_refusal(client, monkeypatch):
    monkeypatch.setattr(driver, "install", lambda: "Try again and choose Yes.")
    response = client.post("/api/driver/install")
    assert response.status_code == 500 and "choose Yes" in response.json()["error"]
    monkeypatch.setattr(driver, "install", lambda: None)
    assert client.post("/api/driver/install").json() == {"ok": True}


def test_report_before_a_test_was_started(client):
    assert client.post("/api/test/report", json={}).status_code == 409


# -- Updates -----------------------------------------------------------------

@pytest.mark.parametrize("tag, newer", [("v2.0.1", True), ("v2.0.0", False), ("v1.0.1", False), ("v10.0", True)])
async def test_update_check(monkeypatch, tag, newer):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"tag_name": tag}))
    real = httpx.AsyncClient
    monkeypatch.setattr(update_checker.httpx, "AsyncClient", lambda **k: real(transport=transport))
    result = await update_checker.fetch_latest_release("2.0.0")
    assert result["ok"] and result["update_available"] is newer


async def test_update_check_offline(monkeypatch):
    def offline(request):
        raise httpx.ConnectError("offline")
    real = httpx.AsyncClient
    monkeypatch.setattr(update_checker.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(offline)))
    assert not (await update_checker.fetch_latest_release())["ok"]


# -- Connections -------------------------------------------------------------

async def _manager(*transports):
    manager = TransportManager(EventBus(), config=_fast_config())
    for transport in transports:
        manager.register_transport(transport.name, transport)
    assert await manager.start()
    return manager


async def test_failed_switch_returns_to_the_working_connection():
    usb, wifi = _make_mock_transport("USB"), _make_mock_transport("COHN", discover_ok=False)
    manager = await _manager(usb, wifi)
    assert not await manager.force_failover("COHN")
    assert manager.active_transport_name == "USB"
    assert usb.start_stream.await_count == 2
    await manager.stop()


async def test_turned_off_stays_off_until_asked():
    manager = await _manager(_make_mock_transport("USB"))
    await manager.suspend()
    await asyncio.sleep(0.3)
    assert manager.active_transport is None and manager.suspended
    assert await manager.reconnect()
    assert manager.active_transport_name == "USB" and not manager.suspended
    await manager.stop()


async def test_quitting_waits_for_a_camera_that_is_starting():
    usb = _make_mock_transport("USB")
    finished = []

    async def slow_start():
        await asyncio.sleep(0.2)
        finished.append(True)
        return usb.stream_info
    usb.start_stream = slow_start
    manager = TransportManager(EventBus(), config=_fast_config())
    manager.register_transport("USB", usb)
    starting = asyncio.create_task(manager.start())
    await asyncio.sleep(0.05)
    await manager.finish_starting()
    assert finished
    await manager.stop()
    await asyncio.gather(starting, return_exceptions=True)


async def test_a_taken_video_port_is_replaced(monkeypatch):
    usb = SimpleNamespace(udp_port=8554, is_streaming=True)
    restarted = asyncio.Event()
    manager = MagicMock(active_transport=usb, registered_transports={"USB": usb})

    async def restart():
        restarted.set()
    manager.restart_stream = restart
    orchestrator = AppOrchestrator(EventBus(), MagicMock(), manager)
    orchestrator.set_pipeline(MagicMock(
        last_error="in use", waiting_for_first_frame=True, seconds_without_video=0.1))
    watchdog = asyncio.create_task(orchestrator._watchdog_loop())
    await asyncio.wait_for(restarted.wait(), 5)
    watchdog.cancel()
    assert usb.udp_port not in (0, 8554)


def test_status_while_turned_off():
    import inspect
    defaults = {name: "" for name, p in inspect.signature(compute_status_info).parameters.items()
                if p.default is inspect.Parameter.empty}
    assert compute_status_info(**defaults | {"off": True})["state_label"] == "Webcam is off"


# -- What gets shipped -------------------------------------------------------

def test_package_lists_every_folder_and_depends_on_what_it_imports():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    source = ROOT / "src/gomaxwebcam"
    folders = {"gomaxwebcam"} | {
        "gomaxwebcam." + ".".join(p.parent.relative_to(source).parts)
        for p in source.rglob("*/__init__.py")
    }
    assert folders <= set(project["tool"]["setuptools"]["packages"])
    names = " ".join(project["project"]["dependencies"]).lower()
    for needed in ("av", "pyvirtualcam", "fastapi", "uvicorn", "httpx", "pystray", "psutil"):
        assert needed in names


def test_optional_packages_are_not_needed_to_start():
    """v2 once failed to start from a clean install because a leftover module wanted aiohttp."""
    import subprocess
    import sys
    code = (
        "import sys\n"
        "for name in ('aiohttp', 'bleak', 'open_gopro', 'tinydb', 'pytest'): sys.modules[name] = None\n"
        "import gomaxwebcam.__main__, gomaxwebcam.orchestrator, gomaxwebcam.transport_manager\n"
        "import gomaxwebcam.transport.usb, gomaxwebcam.transport.cohn, gomaxwebcam.dashboard.app\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            cwd=ROOT / "src")
    assert result.returncode == 0, result.stderr


def test_no_stale_links_or_install_commands():
    for name in ("README.md", "docs/INSTALL.md", "CHANGELOG.md", "CONTRIBUTING.md", "pyproject.toml"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "InFase/" not in text, name
        assert not re.search(r"pip install (-U |--upgrade )?gomaxwebcam", text), name
    assert f"v{gomaxwebcam.__version__}.zip" in (ROOT / "README.md").read_text(encoding="utf-8")
