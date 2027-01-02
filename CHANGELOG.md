# Changelog

## 2.2.0

- **Moving between USB and Wi-Fi no longer interrupts the picture over and over.** The app connects the new way first and only
  then lets go of the old one. A camera that is plugged in but does not answer over USB stays on Wi-Fi.
- **Pull the cable and carry on over Wi-Fi.** While you use USB, the app checks that the camera is ready on Wi-Fi, and puts it
  there over Bluetooth if it was set up before. The Overview page says when you can unplug.
- **Webcam or Camera control.** A switch on the Overview page separates the two jobs, because a GoPro cannot record while it is a
  webcam. Everything about the camera itself is under Camera control, with one record button: it uses the cable or Wi-Fi, and
  Bluetooth when the camera answers neither.
- **The picture stays when the webcam is off**, also during recordings and in photo mode. The app then shows the camera's own
  preview, and stops it when you close or hide the page, so that the camera can cool down.
- Turning the webcam on and pressing Refresh USB at the same time no longer restarts the connection twice.
- The connection order in Settings is respected when a cable is plugged in.
- **A new look with two views.** Basic shows the picture and what you need in a call, on one screen. Advanced adds recording,
  modes, zoom, connections and diagnostics. The app remembers which one you use.
- **The live picture on the page moves more smoothly**, at 15 instead of 5 frames per second.
- **Camera controls are on the main screen, under the live picture.** The picture stays in view while you change them.
- **Look at the photos and videos on the camera** in the page Media: play videos, step through bursts, download. Works over
  USB and home Wi-Fi, also while the webcam is turned off.
- **The choices come from the camera itself**, for the webcam picture and for recording to the memory card (such as 4K, 5.3K,
  frames per second, lens). Nothing is limited to 1080p any more: a camera that offers more as a webcam can use it, with a
  note about the extra load. The HERO13 offers 720p and 1080p as a webcam.
- **Keyboard shortcuts work again and can be changed** in Settings. Each key press was handled twice, so Pause, Hide, Live
  preview and Help undid themselves. They also stopped after using a dropdown.
- **New guide for Wi-Fi and Bluetooth**, step by step, and a longer list of problems and what to do about them.
- The page asked the camera for everything twice. It no longer does.
- Switching to Wi-Fi by hand is no longer undone while the USB cable is plugged in.

## 2.1.1

Wi-Fi and the Bluetooth remote were tried on a real camera for the first time, a HERO13 Black. The Wi-Fi setup of 2.1.0 did
not work on it. Fixed:

- **Many Wi-Fi names and passwords could not be sent**, depending on their length together.
- **The setup stopped when the camera's Wi-Fi hung.** It is restarted now, and a camera that just woke up is asked again.
- **The setup never finished for a camera that was set up before**, here or with another app. It gets new access now if it
  does not tell its address. Other apps that use the old access need to be set up again then.
- **New: Refresh USB** on the main screen searches USB at once and says whether this PC sees the camera.
- **A frozen camera is named as such**, with how to restart it. It was shown as connected before.
- **Connect with Bluetooth** wakes the camera and puts it back on your Wi-Fi, without the password. A camera does not do that
  by itself after sleeping.
- **The app did not reconnect after a crash or a forced shutdown**, because the camera was still streaming and said "busy".
- **A wrong Wi-Fi password is named**, instead of "did not answer".
- Connecting over Bluetooth is faster, searches longer, and tries twice.
- A closed idle connection is no longer shown as "The camera stopped responding".

## 2.1.0

- **The Wi-Fi setup works again.** In 2.0.0 it always failed at its last step. It is rewritten: it needs no extra packages,
  runs on Python 3.14 too, keeps the access other apps have to the camera, and says what is wrong, such as a wrong password.
- **New: Bluetooth remote.** Start and stop a recording, take photos, mark highlights, change the mode, see the battery, and
  put the camera to sleep or wake it. No cable or Wi-Fi needed.
- Both are on the page **Wi-Fi and Bluetooth**. They are **experimental**: tested against a simulated camera, not a real one
  yet. Video over Wi-Fi needs a HERO12 or HERO13.
- The report of **Help test with your GoPro** names the lens the camera says is fitted, such as Macro (issue #1).

## 2.0.0

A rewrite. v1 was called GoProBridge, was shipped as an .exe, and did not run reliably for many people who tried it.

### What was wrong in v1, and what changed

- **It depended on things your PC might not have**: ffmpeg, a separately installed virtual camera, and
  it came only as an .exe. v2 is installed with one Python command and brings its own video decoder and virtual camera.
- **Setup took many steps.** v2 finds the camera, starts the video and opens the dashboard by itself. The main screen always
  shows the one next thing to do.
- **"GoPro Webcam" stayed in the camera list but showed nothing** once the v1 folder was moved or deleted. v2 copies the
  virtual camera to Program Files, and notices when a registered one is dead.
- **The picture could stay away after a disconnect.** v2 keeps retrying, holds the last picture meanwhile, and also notices
  a camera that says it is streaming but sends nothing. A real HERO13 does that now and then.
- **Errors were hard to understand.** Problems are now described in plain language, with what to do about them.

### New

- Dashboard in the browser: live picture, battery, pause, hide, turn off, resolution, field of view, recording, presets
  and files of the camera.
- **Help test with your GoPro**: a guided check of your camera with a short report you can read and email yourself.
- Experimental, untested on a real camera: wireless use over home Wi-Fi (HERO12 and HERO13).
- Runs from Python, so it should also work on macOS and Linux. Untested on real hardware there.

### Tested

HERO13 Black (firmware H24.01.02.14.00) over USB on Windows 11. Other cameras have only been simulated.

### Known limits

- The virtual camera files are not digitally signed.
- The virtual camera does not appear in the Windows Camera app.
- 480p is offered only by cameras that support it; the HERO13 does not.

### Upgrading from v1 (GoProBridge)

1. Quit GoProBridge. If you let it start with Windows, turn that off in Task Manager under **Startup apps**.
2. Install v2 as described in the [README](README.md#install-on-windows). Your v1 settings are not carried over.
3. Press **Install virtual camera** in the dashboard, even if a "GoPro Webcam" is already in your camera list.
4. Choose **GoMaxWebcam** in Zoom, Teams or OBS. An old "GoPro Webcam" or "GoProBridge" entry may stay in the list;
   it no longer shows a picture.
5. Delete the v1 folder, and `%APPDATA%\GoProBridge` with its old settings.

Charge mode is now **Turn webcam off**: the camera leaves webcam mode and stays powered over USB.

## 1.0.1 and 1.0.0

GoProBridge, the first version for Windows.
