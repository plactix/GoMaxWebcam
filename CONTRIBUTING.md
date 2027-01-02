# Contributing

The easiest way to help is **Help test with your GoPro** on the main screen: it tells us how your camera behaves.
For problems, fill in the [form](https://github.com/plactix/GoMaxWebcam/issues/new/choose) with your camera model, Windows version and
what you saw. Remove anything private from logs first.

## Development

You need Python 3.12 or 3.13, Git, and ffmpeg for the pretend camera.

```bash
git clone https://github.com/plactix/GoMaxWebcam.git
cd GoMaxWebcam
python -m venv .venv
.venv\Scripts\activate          # macOS and Linux: source .venv/bin/activate
python -m pip install -e ".[dev]"
```

**Without a camera**, run the pretend GoPro in one terminal and the app in another. The first variable keeps your real
settings untouched:

```bat
python tools\fake_gopro.py

set GOMAXWEBCAM_HOME=%TEMP%\gomaxwebcam-test
set GOMAXWEBCAM_CAMERA_HOST=127.0.0.1:18080
python -m gomaxwebcam
```

`tools/fake_gopro.py` can also be unplugged, slow, broken or another model; its first lines list how. Set
`GOMAXWEBCAM_VIRTUAL_CAMERA=none` to run without a virtual camera.

**Checks** before a pull request:

```bash
ruff check src/gomaxwebcam/
python -m pytest tests/v2 -q
```

`python tools/camera_reports.py FOLDER` prints a compatibility table from saved test reports.

## Where things are

| Path | What |
|---|---|
| `src/gomaxwebcam/__main__.py` | Command line, single instance, startup and shutdown |
| `orchestrator.py` | Connects the parts; restarts the stream when no video arrives |
| `transport_manager.py`, `transport/` | Finding and controlling the camera over USB or Wi-Fi, switching between them |
| `pipeline/` | Receiving and decoding the video, writing to the virtual camera |
| `driver.py`, `UnityCapture/` | The Windows virtual camera |
| `dashboard/` | Web server and the page (`static/index.html`, Alpine.js, no build step) |
| `camera_test.py`, `camera_report.py`, `privacy.py` | Guided test, its report, and removing private details |
| `ble/`, `provisioning.py` | Experimental Wi-Fi setup and remote over Bluetooth |

`src/*.py` outside `gomaxwebcam/`, `tests/*.py` outside `tests/v2/`, and `bin/` belong to v1. They are not installed.

By contributing you agree that your work is licensed under the [MIT License](LICENSE).
