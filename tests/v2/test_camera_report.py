"""Test reports: nothing private gets out, and the email always fits."""

import importlib.util
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from gomaxwebcam import camera_report, privacy

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("camera_reports", ROOT / "tools/camera_reports.py")
summary = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(summary)


@pytest.fixture(autouse=True)
def _names(monkeypatch):
    monkeypatch.setattr(privacy, "_secrets", set())
    monkeypatch.setenv("USERNAME", "Marta")
    monkeypatch.setenv("COMPUTERNAME", "DESKTOP-9QX2")


PRIVATE = {
    "camera serial": ("Found C3531350012345 on USB", "C3531350012345"),
    "device id": (r"USB\VID_2672&PID_0059\C3531350012345", "C3531350012345"),
    "device id, short serial": (r"USB\VID_2672&PID_0059&MI_00\7&2A9F&0&0000", "2A9F"),
    "camera wifi name": ("joined GP26354871 ok", "GP26354871"),
    "bluetooth name": ("connecting to GoPro 7212", "7212"),
    "ssid": ('ssid="Casa Marta 5G"', "Casa"),
    "password": ("password: hunter2!", "hunter2"),
    "token": ("http://127.0.0.1:5000/?token=abcDEF_123-x", "abcDEF"),
    "basic auth": ("Authorization: Basic Z29wcm86aHVudGVyMg==", "Z29wcm86"),
    "certificate": ("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----", "MIIB"),
    "ipv4": ("camera at 172.22.112.51:8080", "172.22"),
    "ipv6": ("from fe80::1c2b:3d4e:5f60%12 now", "1c2b"),
    "mac": ("adapter 0A:1B:2C:3D:4E:5F up", "1B:2C"),
    "mac without separators": ("ap_mac 0a1b2c3d4e5f", "0a1b2c"),
    "windows path": (r"cannot open C:\Users\Marta\AppData\Local\x.log today", "AppData"),
    "unix path": ("cannot open /home/marta/.config/x", ".config"),
    "network path": (r"see \\nas-01\video\x.mp4", "nas-01"),
    "email": ("write to marta.k@example.org", "example"),
    "user name": ("user marta said hi", "marta"),
    "computer name": ("host desktop-9qx2 up", "9qx2"),
}


@pytest.mark.parametrize("text, private", PRIVATE.values(), ids=PRIVATE)
def test_scrub_removes(text, private):
    assert private.lower() not in privacy.scrub(text).lower()


@pytest.mark.parametrize("text", [
    "HERO13 Black, firmware H24.01.02.14.00",
    "HERO9 Black, firmware HD9.01.01.72.00",
    "2026-12-29 19:20:24 WARNING the picture stopped",
    "1920x1080, 25.1 fps, first picture after 0.6 s",
    "USB, 2672:0059, UsbNcm",
    "Windows 11 (build 26300)",
])
def test_scrub_keeps_what_the_report_is_for(text):
    assert privacy.scrub(text) == text


def test_learned_wifi_name_is_removed_everywhere():
    privacy.remember_camera_info({"info": {"ap_ssid": "Beach Cam", "model_name": "HERO12 Black"}})
    assert privacy.scrub("Beach Cam is a HERO12 Black") == "[removed] is a HERO12 Black"


def _report(comments="", detail="", log=(), **camera):
    steps = [
        {"id": i, "title": f"Step {i}", "result": "fail" if n == 4 else "pass", "detail": detail}
        for n, i in enumerate(summary.STEPS)
    ]
    return camera_report.build_report(
        {"model": "HERO12 Black", "model_source": "camera", "firmware": "H23.01.02.32.00", **camera},
        {"type": "USB", "usb_id": "2672:0059"}, {"name": "GoMaxWebcam"}, steps,
        {"saw_yourself": "yes", "app_worked": "yes", "apps": ["Zoom", "evil"], "lag": "bogus",
         "colours": "fine", "comments": comments, "extra": "x"}, log,
    )


def test_every_rendering_is_scrubbed():
    dirt = " ".join(text for text, _ in PRIVATE.values())
    report = _report(comments=dirt[:900], detail=dirt, log=[text for text, _ in PRIVATE.values()])
    for output in (json.dumps(report), camera_report.as_text(report), unquote(camera_report.mailto(report))):
        for name, (_, private) in PRIVATE.items():
            assert private.lower() not in output.lower(), name


def test_answers_keep_only_known_values():
    answers = _report()["answers"]
    assert answers["apps"] == ["Zoom"]
    assert answers["lag"] == ""
    assert "extra" not in answers


def test_subject_and_score():
    assert camera_report.subject(_report()) == (
        "GoMaxWebcam test: HERO12 Black, fw H23.01.02.32.00, 7/8 passed")
    empty = _report(model="", firmware="") | {"steps": []}
    assert camera_report.subject(empty) == "GoMaxWebcam test: unknown camera, no camera found"


@pytest.mark.parametrize("comments, detail", [
    ("", "ok"), ("x" * 5000, "ok"), ("é✓ " * 900, "d" * 400), ("", "ü" * 3000),
])
def test_mailto_always_fits(comments, detail):
    link = camera_report.mailto(_report(comments, detail))
    assert len(link) <= camera_report.MAX_MAILTO
    parsed = urlparse(link)
    query = parse_qs(parsed.query)
    assert parsed.path == "devinfase@gmail.com"
    assert "HERO12 Black" in query["body"][0] and "7/8 passed" in query["subject"][0]


def test_mailto_cannot_be_given_extra_headers():
    link = camera_report.mailto(_report("a&cc=someone@evil.test&body=x", model="H&bcc=a"))
    assert set(parse_qs(urlparse(link).query)) == {"subject", "body"}


def test_recent_warnings(tmp_path):
    log = tmp_path / "a.log"
    log.write_text(
        "2026-01-01 10:00:00 | WARNING | old\n2026-01-01 12:00:00 | INFO | fine\n"
        "2026-01-01 12:00:01 | ERROR | new\n", encoding="utf-8")
    assert camera_report.recent_warnings(log, "2026-01-01 11:00:00") == [
        "2026-01-01 12:00:01 | ERROR | new"]
    assert camera_report.recent_warnings(tmp_path / "missing.log") == []


# -- tools/camera_reports.py -------------------------------------------------

def _save(folder, name, data):
    (folder / name).write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def test_summary_table(tmp_path, capsys):
    _save(tmp_path, "a.json", _report())
    _save(tmp_path, "b.json", _report())
    _save(tmp_path, "c.json", _report(model="HERO9 Black"))
    assert summary.main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if "HERO12" in line)
    assert "| 2 " in row and "2/2" in row and "0/2" in row
    assert "HERO9 Black" in out


@pytest.mark.parametrize("bad", [
    "", "not json", "[]", "null", "[" * 100_000, '{"format": "other"}',
    '{"format": "gomaxwebcam-camera-test", "version": 99}',
], ids=range(7))
def test_summary_leaves_out_unusable_files(tmp_path, capsys, bad):
    _save(tmp_path, "bad.json", bad)
    _save(tmp_path, "good.json", _report())
    assert summary.main([str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert "HERO12 Black" in captured.out and "Left out bad.json" in captured.err


def test_summary_survives_hostile_contents(tmp_path, capsys):
    base = {"format": summary.FORMAT, "version": 1}
    _save(tmp_path, "1.json", base | {"camera": {"model": "A\x1b[2J|\n\u202eB" + "x" * 999, "firmware": 7}})
    _save(tmp_path, "2.json", base | {
        "camera": [], "steps": [1, None, {"id": "start", "result": "<b>"}], "answers": 3})
    _save(tmp_path, "3.json", base | {"steps": [{"id": ["x"], "result": {"a": 1}}]})
    (tmp_path / "big.json").write_bytes(b" " * (summary.MAX_BYTES + 1))
    assert summary.main([str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert not set("\x1b\u202e") & set(captured.out)
    assert max(map(len, captured.out.splitlines())) < 250
    assert "too large" in captured.err
    assert sorted(os.listdir(tmp_path)) == ["1.json", "2.json", "3.json", "big.json"]


def test_the_lens_is_named_only_when_known():
    assert "firmware H23.01.02.32.00, lens Macro\n" in camera_report.as_text(_report(lens="Macro"))
    assert "lens" not in camera_report.as_text(_report(lens=""))
