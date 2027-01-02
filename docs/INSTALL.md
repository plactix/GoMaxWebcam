# Installing GoMaxWebcam

- [Windows](#windows)
- [macOS](#macos-untested)
- [Linux](#linux-untested)
- [Updating and removing](#updating-and-removing)
- [Problems](#problems)
- [Wi-Fi and Bluetooth setup](WIRELESS.md)
- [Testing your camera for us](#testing-your-camera-for-us)

You need **Python 3.12, 3.13 or 3.14**. The app is installed from GitHub; it is not on PyPI.

## Windows

1. Install Python from [python.org](https://www.python.org/downloads/). In its installer, tick **Add python.exe to PATH**.
2. In Terminal or Command Prompt:

   ```
   python -m pip install https://github.com/plactix/GoMaxWebcam/archive/refs/tags/v2.2.0.zip
   python -m gomaxwebcam
   ```

3. In the dashboard, press **Install virtual camera** and answer **Yes** when Windows asks.
4. Plug in the camera, turn it on, and choose **GoMaxWebcam** in your video app.

**With a desktop shortcut:** download and unpack the
[source zip](https://github.com/plactix/GoMaxWebcam/archive/refs/tags/v2.2.0.zip), then double-click `install.bat`.

**About the virtual camera.** It is the open source [Unity Capture](https://github.com/schellingb/UnityCapture)
filter. Its files are copied to `C:\Program Files\GoMaxWebcam\VirtualCamera` and registered with Windows, which needs
administrator rights once. The files are not digitally signed, so some security programs may warn about them. The app
itself never needs administrator rights. The Windows Camera app does not show this type of camera; use another app to check it.

## macOS (untested)

Nobody has reported a run on a Mac yet. Expect rough edges, and please tell us what happens.

1. Install Python 3.12 to 3.14 from [python.org](https://www.python.org/downloads/) and [OBS Studio](https://obsproject.com/download).
2. Start OBS once and press **Start Virtual Camera**, so that macOS installs it. Then stop it and quit OBS.
3. In Terminal:

   ```bash
   python3 -m venv ~/gomaxwebcam
   ~/gomaxwebcam/bin/pip install https://github.com/plactix/GoMaxWebcam/archive/refs/tags/v2.2.0.zip
   ~/gomaxwebcam/bin/gomaxwebcam
   ```

4. Choose **OBS Virtual Camera** in your video app. There is no menu bar icon; quit from the dashboard or with Ctrl+C.

## Linux (untested)

Not tried with a real camera yet.

1. Install Python and the virtual camera module, for example on Ubuntu 24.04 or newer:

   ```bash
   sudo apt install python3 python3-venv v4l2loopback-dkms
   sudo modprobe v4l2loopback devices=1 card_label="GoMaxWebcam" exclusive_caps=1
   ```

2. Install and start the app:

   ```bash
   python3 -m venv ~/gomaxwebcam
   ~/gomaxwebcam/bin/pip install https://github.com/plactix/GoMaxWebcam/archive/refs/tags/v2.2.0.zip
   ~/gomaxwebcam/bin/gomaxwebcam
   ```

3. Choose **GoMaxWebcam** in your video app. The `modprobe` line is needed again after a restart.

## Updating and removing

Update: quit the app, then run the same `pip install` command with the new version number.

Remove: `python -m pip uninstall gomaxwebcam`, or double-click `uninstall.bat` if you used `install.bat`.
If you turned on **Start with Windows**, turn it off in Settings first.

To remove the virtual camera too, open Terminal **as administrator** and run:

```
regsvr32 /u "C:\Program Files\GoMaxWebcam\VirtualCamera\UnityCaptureFilter64.dll"
regsvr32 /u "C:\Program Files\GoMaxWebcam\VirtualCamera\UnityCaptureFilter32.dll"
```

Then delete `C:\Program Files\GoMaxWebcam`.

## Problems

**"python is not recognized" or the Microsoft Store opens.** Python is not installed or not on PATH. Install it again
from python.org with **Add python.exe to PATH** ticked, then open a new Terminal window.

**"requires a different Python".** Your Python is older than 3.12 or newer than 3.14.

Try these first, they solve most of it: turn the camera off and on, plug the cable straight into the PC, and press
**Refresh USB** on the main screen. It says whether this PC sees the camera at all.

### USB

**No GoPro found.**
- Use a cable that carries data. Many USB-C cables only charge.
- On the camera: **Preferences > Connections > USB Connection > GoPro Connect**.
- Plug it straight into the PC, not into a hub, and turn the camera on. Try another USB port.

**The PC sees the camera, but it does not answer over USB.** This happened with our HERO13, and we do not know why.
1. Unplug the cable.
2. Turn the camera off completely. Take the battery out for a few seconds if you can.
3. Turn it on, wait for its normal picture, and plug it straight into the PC.

If it was set up for Wi-Fi, the picture stays on Wi-Fi meanwhile.

**"The camera is frozen."** Hold its **Mode** button, on the side, for 10 seconds until it turns off, or take the battery out.
Then turn it on again.

### Picture

**Connected, but no picture.**
- If Windows asks about network access for Python, choose **Allow**. Windows treats the camera's USB link as a
  *public* network, so if it shows two boxes, tick both. To change the answer later, search Windows for
  "Allow an app through Windows Firewall".
- Stop any recording and close open menus on the camera. Turning it off and on often helps.
- Close other programs that use the GoPro, such as GoPro's own webcam app or OBS with a GoPro stream. Only one program can
  receive the video, on port 8554. The log then says "already in use".

**The picture lags or stutters.** Choose **720p**. Over Wi-Fi, move the camera closer to the router. Close programs that need
a lot of computing power.

**No 4K to choose.** The webcam sizes come from the camera. A HERO13 offers 720p and 1080p as a webcam. It records 4K and
more, but only to its memory card.

**The picture stands still for a few seconds** when you turn the webcam on or off, or change between USB and Wi-Fi. That is
normal, the camera needs that time.

### Recording and files

**The record button cannot be pressed.** A GoPro cannot record or take photos while it is a webcam. Press
**Turn webcam off** first, and turn it on again afterwards.

**The Media page is empty.** It needs USB or Wi-Fi, Bluetooth is too slow. Check that there is a memory card in the camera.

**Shortcuts do nothing.** They work only while the dashboard is in front, and not while you type in a field. See or change
them in **Settings > Keyboard shortcuts**.

### Wi-Fi and Bluetooth

You do not have to pair the GoPro in Windows first. The setup and everything that can go wrong:
[Wi-Fi and Bluetooth](WIRELESS.md).

### Other apps

**GoMaxWebcam is missing in Zoom, Teams or OBS.** Restart that app. If it is still missing, the dashboard shows
**Install virtual camera** again.

**"GoPro Webcam" or "GoProBridge" shows no picture.** That entry is left over from v1. Choose **GoMaxWebcam** instead.

### Still not working?

[Report the problem](https://github.com/plactix/GoMaxWebcam/issues/new/choose). The form asks for your camera model, the version and what
happened. Reports are public, and the log can contain your Windows user name, addresses in your home network and the camera's
Bluetooth address, so replace those first if you do not want to share them.

**Log file.** Windows: `%LOCALAPPDATA%\GoMaxWebcam-v2\GoMaxWebcam-v2\Logs\gomaxwebcam.log`. Start the app with
`--debug` for more detail.

## Testing your camera for us

You need the camera, its USB cable, and about five minutes.

1. Install and start the app as above, including the virtual camera. Charge the camera to at least 30 %.
2. Plug in the camera, turn it on, and wait until the main screen says **Live**.
3. Under **Help test with your GoPro**, press **Start the test**, then **Start**.
4. Leave the camera alone while the checks run. The picture changes several times, then stays the same for a minute.
5. When asked, unplug the USB cable, wait a few seconds and plug it back in. You can skip this step.
6. Answer the four questions. For the one about other apps, open Zoom, Teams, Meet or OBS and choose GoMaxWebcam there.
7. Read the report, then press **Open email**. If no mail program opens, press **Copy report** and paste it into an
   email to devinfase@gmail.com.

Failed checks are as useful as passed ones, so please send those too.
