"""Virtual camera driver: finding it, spotting dead entries, installing it."""

import subprocess
import sys
from pathlib import Path

import pytest

from gomaxwebcam import autostart, driver
from gomaxwebcam.pipeline.virtual_camera_sink import VirtualCameraSink

UNITY = driver.UNITY_CAPTURE_CLSID_PREFIX + "F3}"
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows registry")


def test_the_driver_ships_with_the_app():
    assert [p.name for p in driver.bundled_dlls()] == list(driver.DLL_NAMES)


def test_install_script_quotes_paths(tmp_path):
    sources = [tmp_path / "it's a (test)" / name for name in driver.DLL_NAMES]
    script = driver.install_script(sources, Path("C:/Program Files/GoMaxWebcam"))
    assert "it''s a (test)" in script
    assert script.count("regsvr32.exe") == 2
    assert "UnityCaptureName=GoMaxWebcam" in script


@pytest.mark.parametrize("exit_code, expected", [
    (0, None), (None, "choose Yes"), (3, "could not be installed"),
])
def test_install_result_messages(monkeypatch, exit_code, expected):
    monkeypatch.setattr(driver.sys, "platform", "win32")
    monkeypatch.setattr(driver, "_run_elevated", lambda script: exit_code)
    message = driver.install()
    assert message is None if expected is None else expected in message


def test_install_without_driver_files(monkeypatch):
    monkeypatch.setattr(driver, "bundled_dlls", lambda: [])
    monkeypatch.setattr(driver, "_run_elevated", lambda script: pytest.fail("must not ask"))
    assert "missing" in driver.install()


def test_declined_permission_is_recognised(monkeypatch):
    monkeypatch.setattr(driver.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1223))
    assert driver._run_elevated("exit 0") is None


def test_dead_v1_entry_is_not_used(monkeypatch):
    """v1 left "GoPro Webcam" pointing at a deleted file. It is listed, yet no app gets video."""
    dead = driver.VideoDevice("GoPro Webcam", UNITY, usable=False, bits=64)
    monkeypatch.setattr(driver, "unity_capture_devices", lambda: [dead])
    assert VirtualCameraSink()._unity_capture_names() == []  # So the app offers to install


def test_own_device_is_preferred_over_others(monkeypatch):
    devices = [driver.VideoDevice(name, UNITY, usable, 64) for name, usable in (
        ("Dead", False), ("Unity Video Capture", True), ("GoMaxWebcam", True))]
    monkeypatch.setattr(driver, "unity_capture_devices", lambda: devices)
    assert VirtualCameraSink()._unity_capture_names() == ["GoMaxWebcam", "Unity Video Capture"]


@windows_only
def test_reading_the_real_registry_works():
    assert all(d.bits in (32, 64) for d in driver.video_devices())


@windows_only
def test_autostart_writes_and_removes_its_entry(monkeypatch):
    import winreg
    key = r"Software\GoMaxWebcamTest"
    monkeypatch.setattr(autostart, "RUN_KEY", key)
    monkeypatch.setattr(autostart, "home_override", lambda: None)
    try:
        assert not autostart.is_enabled()
        assert autostart.set_enabled(True) and autostart.is_enabled()
        assert "--no-browser" in autostart.launch_command()
        assert autostart.set_enabled(False) and not autostart.is_enabled()
        assert autostart.set_enabled(False)
    finally:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


def test_autostart_leaves_no_trace_for_redirected_copies():
    assert not autostart.is_supported()  # conftest sets GOMAXWEBCAM_HOME
    assert not autostart.set_enabled(True)

