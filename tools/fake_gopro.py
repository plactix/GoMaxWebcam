#!/usr/bin/env python3
"""
fake_gopro.py -- A pretend GoPro for developing and testing without a camera.

It serves the Open GoPro HTTP endpoints GoMaxWebcam uses and, while "webcam
mode" is on, sends a real H.264 MPEG-TS test pattern over UDP using ffmpeg, the
way a camera does.

Run it, then point GoMaxWebcam at it:

    python tools/fake_gopro.py
    set GOMAXWEBCAM_CAMERA_HOST=127.0.0.1:18080
    set GOMAXWEBCAM_HOME=%TEMP%\\gomaxwebcam-test
    python -m gomaxwebcam

Things that go wrong with real cameras can be switched on while it runs:

    curl http://127.0.0.1:18080/_fake/set?unplugged=1    connection drops, video stops
    curl http://127.0.0.1:18080/_fake/set?unplugged=0    back again, freshly booted
    curl http://127.0.0.1:18080/_fake/set?no_video=1     says it streams but sends nothing
    curl http://127.0.0.1:18080/_fake/set?delay=4        every answer takes 4 seconds
    curl http://127.0.0.1:18080/_fake/set?garbage=1      answers are not valid JSON
    curl http://127.0.0.1:18080/_fake/set?http_error=1   answers are HTTP 500
    curl http://127.0.0.1:18080/_fake/set?webcam_error=7 webcam/start reports an error
    curl http://127.0.0.1:18080/_fake/set?recording=1    camera is recording
    curl http://127.0.0.1:18080/_fake/set?silent_starts=1  next start reports success, sends nothing
    curl http://127.0.0.1:18080/_fake/set?battery=12
    curl http://127.0.0.1:18080/_fake/set?lens=4         a macro lens is fitted
    curl http://127.0.0.1:18080/_fake/set?bad_res=7      this resolution fails to start
    curl "http://127.0.0.1:18080/_fake/set?model=HERO9 Black"
    curl http://127.0.0.1:18080/_fake/state              current state and request log

Use --cert/--key/--password to act as a camera on the home network (COHN),
which speaks HTTPS with a password. --make-cert DIR writes a suitable pair.

Needs ffmpeg on PATH (or --ffmpeg). Everything binds to 127.0.0.1 by default.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import shutil
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

RESOLUTIONS = {4: (854, 480), 7: (1280, 720), 12: (1920, 1080), 31: (3840, 2160)}
RESOLUTION_NAMES = {4: "480", 7: "720", 12: "1080", 31: "4K"}
FOVS = {0: "Wide", 2: "Narrow", 3: "Superview", 4: "Linear"}

#: name: (model number, firmware, resolutions, fields of view, lists settings).
#: HERO13 follows a real camera with firmware H24.01.02.14.00. The others are
#: made-up variations for testing, not records of how those cameras behave.
MODELS: dict[str, tuple[int, str, tuple[int, ...], tuple[int, ...], bool]] = {
    "HERO13 Black": (65, "H24.01.02.14.00", (7, 12), (0, 2, 3, 4), True),
    "HERO12 Black": (62, "H23.01.02.32.00", (7, 12), (0, 2, 3, 4), True),
    "HERO11 Black": (58, "H22.01.02.32.00", (4, 7, 12), (0, 2, 4), True),
    "HERO9 Black": (55, "HD9.01.01.72.00", (4, 7, 12), (0, 2, 4), False),
    # No such camera exists: it checks that bigger webcam sizes would just work
    "Pretend 4K": (99, "H99.01.01.00.00", (7, 12, 31), (0, 4), True),
}

#: Recording settings: {setting: {option: name}}
RECORDING: dict[int, dict[int, str]] = {
    2: {1: "4K", 9: "1080", 100: "5.3K"},
    234: {5: "60", 8: "30", 10: "24"},
    121: {0: "Wide", 4: "Linear"},
    135: {0: "Off", 1: "Low", 4: "Auto Boost"},
}

OFF, IDLE, HIGH_POWER_PREVIEW = 0, 1, 2

DEFAULT_KNOBS: dict[str, Any] = {
    "unplugged": False, "no_video": False, "delay": 0.0, "garbage": False,
    "http_error": False, "webcam_error": 0, "recording": False, "battery": 76,
    "start_delay": 1.6, "model": "HERO13 Black", "bad_res": 0, "silent_starts": 0,
    "lens": 0,
}


class FakeGoPro:
    """State of the pretend camera plus its video stream."""

    def __init__(self, ffmpeg: str = "ffmpeg", video_host: str = "127.0.0.1") -> None:
        self.ffmpeg = ffmpeg
        self.video_host = video_host
        self.knobs = dict(DEFAULT_KNOBS)
        self.lock = threading.RLock()
        self.webcam_status = OFF
        self.busy_until = 0.0
        self.stream_args: tuple[int, int, int] = (12, 0, 8554)
        self.requests: list[str] = []
        self.zoom = 0
        self.preset = 0
        self.preset_group = 1000
        self.files = {"GX010001.MP4": 4_000_000, "GX010002.MP4": 1_500_000, "GOPR0003.JPG": 350_000}
        self.settings = {2: 1, 234: 8, 121: 0, 135: 1}
        #: Real contents for some files; the others are zeros
        self.contents: dict[str, bytes] = {}
        self._video: Optional[subprocess.Popen] = None

    # -- Video ---------------------------------------------------------------

    def start_webcam(self, res: int, fov: int, port: int) -> tuple[int, dict]:
        """Returns (HTTP status, body), as observed on a HERO13 Black."""
        _number, _firmware, resolutions, fovs, lists_settings = MODELS[self.knobs["model"]]
        with self.lock:
            if self.webcam_status == HIGH_POWER_PREVIEW:
                # New settings are ignored while it is streaming
                return 200, {"status": HIGH_POWER_PREVIEW, "error": 0}
            for name, value, options, names in (
                ("Res", res, resolutions, RESOLUTION_NAMES), ("FOV", fov, fovs, FOVS),
            ):
                if value not in options:
                    body: dict[str, Any] = {"status": 0, "error": 6}
                    if lists_settings:
                        body["supported_settings"] = [{"display_name": name, "supported_options": [
                            {"display_name": names[o], "id": o} for o in options]}]
                    return 400, body
            if self.knobs["webcam_error"]:
                return 500, {"status": self.webcam_status, "error": int(self.knobs["webcam_error"])}
            if self.knobs["recording"] or time.monotonic() < self.busy_until:
                return 500, {"status": IDLE, "error": 4}
            if res == self.knobs["bad_res"]:
                return 500, {"status": IDLE, "error": 3}
            self.stream_args = (res, fov, port)
        time.sleep(float(self.knobs["start_delay"]))
        with self.lock:
            if self.knobs["unplugged"]:
                return 500, {"status": OFF, "error": 1}
            self.webcam_status = HIGH_POWER_PREVIEW
            if self.knobs["silent_starts"] > 0:
                self.knobs["silent_starts"] -= 1
            else:
                self._start_video()
            return 200, {"status": HIGH_POWER_PREVIEW, "error": 0}

    def stop_webcam(self, status: int) -> dict:
        with self.lock:
            if status == OFF:
                if self.webcam_status != OFF:
                    self.busy_until = time.monotonic() + 0.3
            elif self.webcam_status == OFF:
                status = OFF
            self._stop_video()
            self.webcam_status = status
            return {"status": status, "error": 0}

    def start_preview(self, port: int) -> None:
        """The picture outside webcam mode, which goes on during recordings."""
        with self.lock:
            if self.webcam_status == OFF:
                self.stream_args = (7, 0, port)
                self._start_video()

    def stop_preview(self) -> None:
        with self.lock:
            if self.webcam_status == OFF:
                self._stop_video()

    def current_status(self) -> int:
        with self.lock:
            return self.webcam_status

    def _start_video(self) -> None:
        self._stop_video()
        if self.knobs["no_video"] or self.knobs["unplugged"]:
            return
        res, _fov, port = self.stream_args
        width, height = RESOLUTIONS[res]
        # The upper-left patch is pure red so colour order can be checked, and
        # testsrc2 moves constantly so a frozen picture is easy to detect.
        self._video = subprocess.Popen(
            [
                self.ffmpeg, "-hide_banner", "-loglevel", "error", "-re",
                "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=30",
                "-vf", "drawbox=x=0:y=0:w=iw/8:h=ih/8:color=red:t=fill",
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-pix_fmt", "yuv420p", "-g", "30", "-b:v", "6M",
                "-f", "mpegts", f"udp://{self.video_host}:{port}?pkt_size=1316",
            ],
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _stop_video(self) -> None:
        video, self._video = self._video, None
        if video is not None:
            video.kill()
            video.wait()

    def set_knob(self, name: str, value: str) -> None:
        if name not in DEFAULT_KNOBS:
            raise KeyError(name)
        default = DEFAULT_KNOBS[name]
        parsed: Any = value not in ("0", "false", "") if isinstance(default, bool) else type(default)(value)
        if name == "model" and parsed not in MODELS:
            raise KeyError(parsed)
        with self.lock:
            changed = self.knobs[name] != parsed
            self.knobs[name] = parsed
            if not changed:
                return
            if name == "unplugged":
                self.stop_webcam(OFF)  # Unplugging also restarts the camera
            elif name == "no_video" and self.webcam_status == HIGH_POWER_PREVIEW:
                self._start_video()

    def close(self) -> None:
        with self.lock:
            self._stop_video()

    # -- Descriptions --------------------------------------------------------

    def camera_state(self) -> dict:
        encoding = 1 if self.knobs["recording"] else 0
        return {
            "status": {
                "1": 1, "8": 0, "10": encoding, "13": 42 if encoding else 0,
                "29": "HomeWiFi", "30": "GP00000123", "34": 2150, "35": 5400,
                "54": 61_000_000, "70": self.knobs["battery"],
                "96": self.preset_group, "97": self.preset, "105": self.knobs["lens"],
            },
            "settings": {str(k): v for k, v in self.settings.items()},
        }

    def camera_info(self) -> dict:
        name = self.knobs["model"]
        return {
            "model_number": str(MODELS[name][0]), "model_name": name,
            "firmware_version": MODELS[name][1], "serial_number": "C0000000000123",
            "ap_mac_addr": "000000000000", "ap_ssid": "GP00000123",
        }

    @staticmethod
    def presets() -> dict:
        def preset(pid: int, title: str) -> dict:
            return {"id": pid, "titleId": title, "isModified": False}
        return {"presetGroupArray": [
            {"id": "PRESET_GROUP_ID_VIDEO", "presetArray": [
                preset(0, "PRESET_TITLE_STANDARD"), preset(1, "PRESET_TITLE_ACTIVITY"),
                preset(2, "PRESET_TITLE_CINEMATIC")]},
            {"id": "PRESET_GROUP_ID_PHOTO", "presetArray": [
                preset(65536, "PRESET_TITLE_PHOTO"), preset(65539, "PRESET_TITLE_NIGHT")]},
            {"id": "PRESET_GROUP_ID_TIMELAPSE", "presetArray": [
                preset(131072, "PRESET_TITLE_TIME_WARP")]},
        ]}

    def media_list(self) -> dict:
        return {"id": "1", "media": [{"d": "100GOPRO", "fs": [
            {"n": name, "cre": "1735500000", "mod": "1735500000", "s": str(size)}
            | ({"ls": str(len(self.contents["GL" + name[2:8] + ".LRV"])), "glrv": "1"}
               if "GL" + name[2:8] + ".LRV" in self.contents else {"ls": "-1"} if name.endswith("MP4") else {})
            for name, size in self.files.items()
        ] + [{"n": "G0010010.JPG", "g": "1", "b": "10", "l": "13", "m": ["12"], "t": "b",
              "cre": "1735600000", "mod": "1735600000", "s": "900000"}]}]}


def _thumbnail() -> bytes:
    try:
        from PIL import Image
        buf = io.BytesIO()
        Image.linear_gradient("L").resize((320, 180)).save(buf, "JPEG")
        return buf.getvalue()
    except ImportError:
        return b""


class _Handler(BaseHTTPRequestHandler):
    camera: FakeGoPro
    password: str = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: Any, status: int = 200) -> None:
        self._send(status, json.dumps(data).encode())

    def do_GET(self) -> None:
        url = urlparse(self.path)
        query = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        camera = self.camera
        if url.path == "/_fake/set":
            for name, value in query.items():
                camera.set_knob(name, value)
            return self._json({"knobs": camera.knobs})
        if url.path == "/_fake/state":
            return self._json({
                "knobs": camera.knobs, "webcam_status": camera.current_status(),
                "stream": dict(zip(("res", "fov", "port"), camera.stream_args)),
                "zoom": camera.zoom, "preset": camera.preset, "requests": camera.requests[-200:],
            })

        camera.requests.append(self.path)
        if camera.knobs["unplugged"]:
            self.close_connection = True
            self.connection.close()  # As abrupt as a pulled cable
            return
        if camera.knobs["delay"]:
            time.sleep(float(camera.knobs["delay"]))
        if self.password:
            expected = "Basic " + base64.b64encode(f"gopro:{self.password}".encode()).decode()
            if self.headers.get("Authorization") != expected:
                return self._json({"error": "unauthorized"}, 401)
        if camera.knobs["http_error"]:
            return self._json({"error": "simulated"}, 500)
        if camera.knobs["garbage"]:
            return self._send(200, b"<<<not json", "application/json")
        self._route(url.path, query)

    def _file(self, body: bytes) -> None:
        """Send a file, or the part asked for with a Range header."""
        start, _, end = self.headers.get("Range", "").removeprefix("bytes=").partition("-")
        first, last = int(start or 0), min(int(end or len(body) - 1), len(body) - 1)
        part = body[first:last + 1]
        self.send_response(206 if start else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(part)))
        if start:
            self.send_header("Content-Range", f"bytes {first}-{last}/{len(body)}")
        self.end_headers()
        self.wfile.write(part)

    def _route(self, path: str, query: dict[str, str]) -> None:
        camera = self.camera
        if path == "/gopro/webcam/start":
            status, body = camera.start_webcam(
                int(query.get("res", 12)), int(query.get("fov", 0)), int(query.get("port", 8554)))
            return self._json(body, status)
        if path == "/gopro/webcam/stop":
            return self._json(camera.stop_webcam(IDLE))
        if path == "/gopro/webcam/exit":
            return self._json(camera.stop_webcam(OFF))
        if path == "/gopro/webcam/status":
            return self._json({"status": camera.current_status(), "error": 0})
        if path == "/gopro/webcam/version":
            return self._json({"version": 4, "usb_3_1_compatible": True, "max_lens_support": False})
        if path == "/gopro/version":
            return self._json({"version": "2.0"})
        if path == "/gopro/camera/state":
            return self._json(camera.camera_state())
        if path == "/gopro/camera/info":
            return self._json(camera.camera_info())
        if path == "/gopro/camera/presets/get":
            return self._json(camera.presets())
        if path == "/gopro/camera/presets/load":
            camera.preset = int(query["id"])
            return self._json({})
        if path == "/gopro/camera/presets/set_group":
            camera.preset_group = int(query["id"])
            return self._json({})
        if path in ("/gopro/camera/shutter/start", "/gopro/camera/shutter/stop"):
            camera.knobs["recording"] = path.endswith("start")
            return self._json({})
        if path == "/gopro/camera/digital_zoom":
            camera.zoom = int(query["percent"])
            return self._json({})
        if path in ("/gopro/camera/reboot", "/gopro/camera/sleep"):
            camera.stop_webcam(OFF)
            return self._json({})
        if path == "/gopro/camera/stream/start":
            camera.start_preview(int(query.get("port", 8554)))
            return self._json({})
        if path == "/gopro/camera/stream/stop":
            camera.stop_preview()
            return self._json({})
        if path in ("/gopro/camera/control/wired_usb", "/gopro/camera/keep_alive", "/gopro/media/hilight/moment"):
            return self._json({})
        if path == "/gopro/camera/setting":
            setting, option = int(query["setting"]), int(query["option"])
            options = RECORDING.get(setting)
            if options is None:
                return self._json({"error": 2, "setting_id": setting, "option_id": option}, 403)
            if option not in options:
                return self._json({"error": 4, "setting_id": setting, "option_id": option, "supported_options": [
                    {"display_name": name, "id": key} for key, name in options.items()]}, 403)
            camera.settings[setting] = option
            return self._json({})
        if path == "/gopro/media/list":
            return self._json(camera.media_list())
        if "%2f" in self.path.lower():
            return self._json({}, 404)  # A HERO13 does not decode the slash
        name = query.get("path", path).rsplit("/", 1)[-1]
        if path.startswith("/videos/DCIM/") and name in camera.contents:
            return self._file(camera.contents[name])
        if name in ("G0010010.JPG", "G0010011.JPG", "G0010013.JPG") and path in (
                "/gopro/media/thumbnail", "/gopro/media/screennail"):
            return self._send(200, _thumbnail(), "image/jpeg")
        if name in camera.files:
            if path == "/gopro/media/screennail" and name.endswith("JPG"):
                return self._send(200, _thumbnail(), "image/jpeg")
            if path == "/gopro/media/info":
                return self._json({"cre": "1735500000", "s": str(camera.files[name]), "w": "1920", "h": "1080"})
            if path == "/gopro/media/thumbnail":
                return self._send(200, _thumbnail(), "image/jpeg")
            if path == "/gopro/media/delete/file":
                del camera.files[name]
                return self._json({})
            if path.startswith("/videos/DCIM/"):
                return self._send(200, b"\0" * camera.files[name], "application/octet-stream")
        self._json({"error": "not found"}, 404)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # Clients that give up on a simulated fault are expected


def serve(
    camera: FakeGoPro, host: str = "127.0.0.1", port: int = 18080,
    cert: str = "", key: str = "", password: str = "",
) -> ThreadingHTTPServer:
    """Start serving in a background thread. Call shutdown() on the result to stop."""
    handler = type("Handler", (_Handler,), {"camera": camera, "password": password})
    server = _Server((host, port), handler)
    if cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key or None)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, name="fake-gopro", daemon=True).start()
    return server


def make_cert(folder: Path) -> tuple[Path, Path]:
    """Create a self-signed certificate like the one a camera makes (needs openssl)."""
    folder.mkdir(parents=True, exist_ok=True)
    cert, key = folder / "fake_gopro.crt", folder / "fake_gopro.key"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
         "-subj", "/CN=GoPro Camera Root", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    return cert, key


def main() -> None:
    parser = argparse.ArgumentParser(description="Pretend GoPro for testing GoMaxWebcam")
    parser.add_argument("--host", default="127.0.0.1", help="address to serve on")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--video-host", default="127.0.0.1", help="where to send the video")
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "ffmpeg")
    parser.add_argument("--cert", default="", help="PEM certificate: serve HTTPS")
    parser.add_argument("--key", default="", help="PEM private key")
    parser.add_argument("--password", default="", help="require this password for user 'gopro'")
    parser.add_argument("--make-cert", metavar="DIR", help="write a test certificate and exit")
    parser.add_argument("--file", action="append", default=[],
                        help="a real file on the memory card, e.g. --file GX010004.MP4 --file GL010004.LRV")
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                        help="switch on a fault from the start, e.g. --set unplugged=1")
    args = parser.parse_args()

    if args.make_cert:
        cert, key = make_cert(Path(args.make_cert))
        print(f"{cert}\n{key}")
        return

    camera = FakeGoPro(args.ffmpeg, args.video_host)
    for path in args.file:
        content = Path(path).read_bytes()
        camera.contents[Path(path).name] = content
        if not path.upper().endswith("LRV"):
            camera.files[Path(path).name] = len(content)
    for item in args.set:
        name, _, value = item.partition("=")
        camera.set_knob(name, value)
    server = serve(camera, args.host, args.port, args.cert, args.key, args.password)
    print(f"Fake GoPro at {'https' if args.cert else 'http'}://{args.host}:{args.port}", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        camera.close()


if __name__ == "__main__":
    main()
