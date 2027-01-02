# GoMaxWebcam

**Use your GoPro as a webcam over USB, in Zoom, Teams, OBS and other apps.**

[![Python 3.12 to 3.14](https://img.shields.io/badge/python-3.12%20to%203.14-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![CI](https://github.com/plactix/GoMaxWebcam/actions/workflows/ci.yml/badge.svg)](https://github.com/plactix/GoMaxWebcam/actions)

![The GoMaxWebcam dashboard with a connected camera](docs/screenshots/main.png)

*The pictures here show a test pattern instead of a real camera picture.*

Plug the camera in, start the app, and choose **GoMaxWebcam** as the camera in your video app.
Free and open source. No account and no telemetry; the video never leaves your home network.

[Install](#install-on-windows) · [Features](#features) · [Wi-Fi and Bluetooth setup](docs/WIRELESS.md) · [Problems](docs/INSTALL.md#problems) · [Report a problem](#report-a-problem)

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

## Features

**Webcam**
- Works in Zoom, Teams, OBS and other apps that let you choose a camera.
- The picture sizes and fields of view come from your camera. On a HERO13: 1080p and 720p; Wide, Linear, Narrow and SuperView.
- Pause, hide or turn off the picture while the call goes on.
- Reconnects by itself. Other apps keep seeing the last picture until the video is back.

**Connections**
- USB, without any setup on the camera.
- Home Wi-Fi, for HERO12 and HERO13. Experimental.
- Change between them while it runs: plug the cable in or pull it out, and the picture goes on. With Wi-Fi set up before,
  the app says when you can unplug.
- Bluetooth wakes the camera, puts it back on your Wi-Fi, and works as a remote control. Experimental.

**Camera control**
- One switch changes from the webcam to recording and taking photos. A GoPro cannot do both at once.
- Record, take photos, time lapse, mark highlights, load presets, digital zoom.
- Recording size, frames per second, lens and more. The choices come from your camera.
- The picture stays in view while the webcam is off, also during a recording.
- Battery, space and recording time left. Sleep, wake and restart.

**Photos and videos on the camera**
- Look at them, play videos, step through bursts, download and delete. Over USB or Wi-Fi.

**Dashboard**
- **Basic** shows what you need in a call. **Advanced** adds everything else.
- Keyboard shortcuts that you can change. Press `?` to see them.
- Refresh USB, diagnostics, a guided camera test, and start with Windows.

![Camera control with the webcam off: the picture stays in view](docs/screenshots/control.png)

## What has been tested

| | Status |
|---|---|
| HERO13 Black, USB, Windows 11 | Works. Tested with firmware H24.01.02.14.00 |
| HERO9 to HERO12, USB | Should work, they offer the same webcam interface. **Not tested yet** |
| Video over home Wi-Fi | Experimental. Works on a HERO13 Black. HERO12 is untested |
| Changing between USB and Wi-Fi | Works on a HERO13 Black |
| Bluetooth | Experimental. Setup, waking and the remote work on a HERO13 Black. Connecting is slow and sometimes needs a second try |
| Webcam sizes above 1080p | Only with a simulated camera. A HERO13 does not offer them |
| macOS and Linux | Written for, but **untested on real hardware** |

HERO8 and older have no USB webcam interface that this app can use.

**Have another GoPro?** Choose **Help test with your GoPro** on the main screen. It checks your camera in a few
minutes and writes a short report, which you can read and then email yourself. Nothing is sent automatically, and
the report contains no serial number, Wi-Fi name, address or picture.

![The guided camera test while it is running](docs/screenshots/test.png)

## Without a cable

Experimental, see above. This PC needs Bluetooth for the setup.

**You do not have to pair the GoPro in Windows first.** The app finds the camera and pairs with it itself:

1. Switch on Bluetooth in Windows, and close GoPro's phone app.
2. On the camera, open **Preferences > Wireless Connections > Connect Device** (or **Pair Device**). Only the first time.
3. In GoMaxWebcam, open **Wi-Fi and Bluetooth** and press **Set up the camera**. Choose your GoPro, then enter the name and
   password of your home Wi-Fi.

Afterwards the app connects by itself while the camera is on your Wi-Fi. If the camera slept or was off, press
**Connect with Bluetooth**.

No Wi-Fi, or another model? **Overview > Camera control > Connect with Bluetooth** works as a remote control, without a picture.

![The Wi-Fi and Bluetooth page](docs/screenshots/wireless.png)

All steps, and what to do when it does not work: [docs/WIRELESS.md](docs/WIRELESS.md).

## If something does not work

| Problem | Try this |
|---|---|
| No GoPro found | Use a cable that carries data, plug it straight into the PC, turn the camera on, press **Refresh USB** |
| The camera does not answer over USB | Unplug, turn the camera fully off (battery out if you can), turn it on, plug it in again |
| Connected, but no picture | Allow Python in Windows Firewall, and close other programs that use the GoPro |
| GoMaxWebcam is missing in Zoom, Teams or OBS | Restart that app |
| Cannot record | Turn the webcam off first. A GoPro cannot do both |
| Not found over Bluetooth | Open the camera's pairing screen, close GoPro's phone app, move closer |
| Bluetooth does not connect | Try again. Then remove the GoPro from Windows' Bluetooth devices and pair from the app |
| The camera is frozen | Hold its Mode button for 10 seconds, or take the battery out |

More: [all problems](docs/INSTALL.md#problems) and [Wi-Fi and Bluetooth](docs/WIRELESS.md#when-it-does-not-work).

## Report a problem

Found a bug? **[Report it here](https://github.com/plactix/GoMaxWebcam/issues/new/choose)**. You need a free GitHub account. The form asks for what we need:

- what you did, what you expected, and what happened instead, with the exact words of any message
- your GoPro model and firmware, and how it was connected: USB, Wi-Fi or Bluetooth
- the GoMaxWebcam version, from the Settings page, and your Windows, macOS or Linux version
- if you can, the last lines of the [log file](docs/INSTALL.md#still-not-working)

See first whether [someone reported it already](https://github.com/plactix/GoMaxWebcam/issues). If so, add your camera model there.

**Reports are public.** The app leaves serial numbers, Wi-Fi names and passwords out of its log, but it can contain your
Windows user name, addresses in your home network and the camera's Bluetooth address. Replace those if you want to.

Ideas are welcome too, with the same link. Nothing is ever reported automatically.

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
