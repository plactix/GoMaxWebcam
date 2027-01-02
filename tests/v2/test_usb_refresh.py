"""The "Refresh USB" button of the dashboard."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from gomaxwebcam.dashboard.app import create_app

pytestmark = pytest.mark.no_gopro_needed
FIND = "gomaxwebcam.discovery.find_gopro_device"


@pytest.fixture
def app():
    app = create_app(auth_token="t")
    app.state.orchestrator = SimpleNamespace(transport_manager=SimpleNamespace(
        reconnect=AsyncMock(), force_failover=AsyncMock(), active_transport=None))
    return app


def press(app, **kwargs):
    client = TestClient(app, raise_server_exceptions=False)
    with patch(FIND, AsyncMock(**kwargs)):
        return client.post("/api/usb/refresh", headers={"Authorization": "Bearer t"})


def test_a_camera_is_connected(app):
    answer = press(app, return_value=SimpleNamespace()).json()
    assert answer["found"] is True and "found on USB" in answer["message"]
    app.state.orchestrator.transport_manager.reconnect.assert_called_once()


def test_a_picture_over_wifi_is_kept_until_usb_works(app):
    manager = app.state.orchestrator.transport_manager
    manager.active_transport = SimpleNamespace()
    assert press(app, return_value=SimpleNamespace()).json()["found"]
    manager.force_failover.assert_called_once_with("USB")
    manager.reconnect.assert_not_called()


def test_no_camera_says_what_to_check(app):
    answer = press(app, return_value=None).json()
    assert answer["found"] is False and "another cable" in answer["message"]
    app.state.orchestrator.transport_manager.reconnect.assert_not_called()


def test_a_failed_search_is_reported(app):
    answer = press(app, side_effect=OSError("x"))
    assert answer.status_code == 500 and "Could not search USB" in answer.json()["error"]


def test_needs_the_token_and_a_started_app(app):
    assert TestClient(app).post("/api/usb/refresh").status_code == 401
    app.state.orchestrator = None
    assert press(app, return_value=None).status_code == 503
