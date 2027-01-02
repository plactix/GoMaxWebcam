# GoMaxWebcam

**Use your GoPro as a webcam over USB, in Zoom, Teams, OBS and other apps.**

[![Python 3.12 to 3.14](https://img.shields.io/badge/python-3.12%20to%203.14-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![CI](https://github.com/plactix/GoMaxWebcam/actions/workflows/ci.yml/badge.svg)](https://github.com/plactix/GoMaxWebcam/actions)

![The GoMaxWebcam dashboard with a connected camera](docs/screenshots/main.png)

*The pictures here show a test pattern instead of a real camera picture.*

Plug the camera in, start the app, and choose **GoMaxWebcam** as the camera in your video app.
Free and open source. No account and no telemetry; the video never leaves your PC.

- **Reconnects by itself.** If the cable or camera drops out, other apps keep seeing the last picture until the video is back.
  With Wi-Fi set up, you can pull the USB cable and the picture goes on over Wi-Fi.
- **Pause, hide or turn off** the picture while the call goes on.
- **The sizes and fields of view your camera offers**, read from the camera. On a HERO13 that is 1080p and 720p.
- **Webcam or camera control**: one switch to change from the webcam to recording and taking photos, with the picture always in view, and keyboard shortcuts you can change.
- **Photos and videos on the camera** can be viewed and downloaded over USB or home Wi-Fi.
- **Battery level, recording, presets and files** of the camera in the dashboard.

> GoProBridge (v1) user? See [what changed and how to upgrade](CHANGELOG.md#upgrading-from-v1-goprobridge).

## Install on Windows

1. Install **Python 3.12, 3.13 or 3.14** from [python.org](https://www.python.org/downloads/). In its installer, tick **Add python.exe to PATH**.
2. Open **Terminal** (or Command Prompt) and run:

   ```
   python -m pip install https://github.com/plactix/GoMaxWebcam/archive/refs/tags/v2.2.0.zip
   python -m gomaxwebcam
   ```

3. The dashboard opens in your browser. The first time, press **Install virtual camera** and answer **Yes** when Windows asks. This is needed once.
4. Plug in the GoPro with a USB cable that carries data and turn it on. If nothing happens, press **Refresh USB**.
5. In Zoom, Teams, OBS or another app, choose **GoMaxWebcam** as the camera. Restart that app if it was already open.

To start the app again later, run `python -m gomaxwebcam`. Git and ffmpeg are not needed.

If Windows asks whether Python may use the network, choose **Allow**: the camera sends its video over a
network link inside the USB cable.

macOS, Linux, a desktop shortcut, updating, removing and problems: [docs/INSTALL.md](docs/INSTALL.md).

## What has been tested

| | Status |
|---|---|
| HERO13 Black, USB, Windows 11 | Works. Tested with firmware H24.01.02.14.00, including 10 minutes without a dropped frame |
| HERO9 to HERO12, USB | Should work, they offer the same webcam interface. **Not tested yet** |
| macOS and Linux | Written for, but **untested on real hardware** |
| Video over home Wi-Fi (HERO12, HERO13) | Experimental. Tested on a real HERO13 Black, 1080p on Windows 11. HERO12 is untested |
| Bluetooth remote | Experimental. Tested on a real HERO13 Black. Connecting is slow while the camera streams over Wi-Fi, and sometimes needs a second try |

HERO8 and older have no USB webcam interface that this app can use.

**Have another GoPro?** Choose **Help test with your GoPro** on the main screen. It checks your camera in a few
minutes and writes a short report, which you can read and then email yourself. Nothing is sent automatically, and
the report contains no serial number, Wi-Fi name, address or picture.

![The guided camera test while it is running](docs/screenshots/test.png)

## Without a cable

Experimental, see above. Everything is on the page **Wi-Fi and Bluetooth**, and this PC needs Bluetooth.

- **Video over your home Wi-Fi** (HERO12 and HERO13): open the setup wizard, choose the camera, and enter the name and
  password of the Wi-Fi this PC is on. It is needed once. Afterwards the app connects by itself
  while the camera is on your Wi-Fi; if it slept or was off, press **Connect with Bluetooth**.
- **Bluetooth**: the record button under **Camera control** works over Bluetooth when there is no cable or Wi-Fi: record, take
  photos, mark highlights, change the mode, see the battery, sleep and wake. Bluetooth is too slow for a picture.

![The Wi-Fi and Bluetooth page with the remote connected](docs/screenshots/wireless.png)

If the camera is not found, open its Preferences > Wireless Connections > Connect Device (or Pair Device), and quit
GoPro's phone app.

## Options

| Option | Effect |
|---|---|
| `--no-browser` | Do not open the dashboard |
| `--headless` | No tray icon and no browser |
| `--host ADDRESS` | Address the dashboard listens on. Default `127.0.0.1`, this PC only |
| `--debug` | Detailed log |
| `--version` | Show the version |

Settings are on the Settings page of the dashboard. The app goes online only when you press
**Check for updates**, which asks GitHub for the latest version.

## How it works

The GoPro appears as a small network over USB. GoMaxWebcam finds it, switches it to webcam mode with the
[Open GoPro](https://gopro.github.io/OpenGoPro/) interface, decodes the video with
[PyAV](https://github.com/PyAV-Org/PyAV) and writes it to a virtual camera with
[pyvirtualcam](https://github.com/letmaik/pyvirtualcam). On Windows that is
[Unity Capture](https://github.com/schellingb/UnityCapture), which is included.

Want to work on it? See [CONTRIBUTING.md](CONTRIBUTING.md). There is a pretend GoPro for testing without a camera.

This project is not affiliated with GoPro. Licensed under the [MIT License](LICENSE).
