<!-- Draft. Replace RELEASE_LINK before posting. Only states what has been tested. -->

**Title:** GoMaxWebcam v2: free, open source GoPro webcam app. Looking for people to test their camera

A while ago I posted GoProBridge, and many of you told me it did not run. This is the rewrite. It runs from Python
instead of an .exe.

**What it does:** you plug the GoPro in over USB, and it shows up as a camera called "GoMaxWebcam" in Zoom, Teams, OBS
and so on. If the camera drops out, the others keep seeing the last picture while it reconnects. You can pause, hide or
turn off the picture, and see the battery level. It is free, MIT licensed, with no account and no telemetry.

**What I have actually tested:** a HERO13 Black over USB on Windows 11. That is all. HERO9 to 12 should work because they
have the same webcam interface, but nobody has tried them with v2 yet. macOS and Linux are untested. Wireless is experimental.

**That is why I need you.** The main screen has a button "Help test with your GoPro". It takes about 5 minutes:

- It checks by itself whether the camera is found, starts, sends video in each resolution, and stays stable for a minute.
- It asks you to unplug the cable once, and then four short questions.
- It shows you a report. You can read and edit your comments, then email it to me. Nothing is sent automatically.

The report has the camera model, firmware, app and Windows version, and the results. It has no serial number, Wi-Fi name,
IP address, user name or picture. Failed tests help just as much.

**Install on Windows** (needs Python 3.12, 3.13 or 3.14 from python.org):

    python -m pip install https://github.com/plactix/GoMaxWebcam/archive/refs/tags/v2.0.0.zip
    python -m gomaxwebcam

The first time, press "Install virtual camera". Windows asks for administrator permission for that one step, because it
registers a camera driver file. That file comes from the open source Unity Capture project and is not digitally signed.
The app itself does not need administrator rights.

If you used v1: choose "GoMaxWebcam" in your video app, not the old "GoPro Webcam" entry.

Release and notes: RELEASE_LINK

Thanks to everyone who tried the first version and told me what went wrong.
