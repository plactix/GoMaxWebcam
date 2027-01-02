# Wi-Fi and Bluetooth

With a USB cable you need nothing on this page.

- [What each connection can do](#what-each-connection-can-do)
- [Do I have to pair the GoPro in Windows first?](#do-i-have-to-pair-the-gopro-in-windows-first)
- [Set up video over Wi-Fi](#set-up-video-over-wi-fi)
- [Use the camera over Bluetooth only](#use-the-camera-over-bluetooth-only)
- [Every day after that](#every-day-after-that)
- [Change between USB and Wi-Fi](#change-between-usb-and-wi-fi)
- [When it does not work](#when-it-does-not-work)

All of this is experimental. It was tried with one real camera, a HERO13 Black on Windows 11.

## What each connection can do

| | USB cable | Home Wi-Fi | Bluetooth only |
|---|---|---|---|
| Cameras | HERO9 and newer | HERO12 and HERO13 | Tried with HERO13 |
| Webcam picture | Yes | Yes | No, Bluetooth is too slow |
| Record, take photos, highlights, change mode | Yes, with the webcam off | Yes, with the webcam off | Yes |
| Look at and download files | Yes | Yes | No |
| Wake a sleeping camera | Use its button | Over Bluetooth | Yes |
| Setup | None | Once, over Bluetooth | The camera's pairing screen, once |

## Do I have to pair the GoPro in Windows first?

**No.** Do not add the GoPro in Windows' Bluetooth settings. GoMaxWebcam finds the camera and pairs with it itself.
Afterwards the GoPro appears in Windows' list of Bluetooth devices. That is normal, leave it there.

What is needed:

1. **Bluetooth is switched on in Windows**: Settings > Bluetooth & devices > Bluetooth: **On**.
2. **The camera is on and near the PC**, within a few metres.
3. **The first time, the camera shows its pairing screen**: on the camera, open
   **Preferences > Wireless Connections > Connect Device** (on some models **Pair Device**).
4. **GoPro's phone app is closed.** The camera may be connected to the phone instead.

If Windows shows a message asking to pair or connect, accept it.

## Set up video over Wi-Fi

You need the name and password of your home Wi-Fi. The PC may use a network cable instead of Wi-Fi, as long as it is on the
same router.

1. Do the four things [above](#do-i-have-to-pair-the-gopro-in-windows-first).
2. In GoMaxWebcam, open **Wi-Fi and Bluetooth** and press **Set up the camera**.
3. Press **Search**, choose your GoPro, and continue.
4. Enter the Wi-Fi name and password. Capital letters count. They go to the camera over Bluetooth.
5. Wait until the camera has joined. It can take a minute or two, and sometimes needs a second try.

The picture then starts by itself.

## Use the camera over Bluetooth only

Without a cable or Wi-Fi the camera can still be controlled, but there is no picture.

1. Do the four things [above](#do-i-have-to-pair-the-gopro-in-windows-first).
2. On the **Overview** page, choose **Camera control**.
3. Press **Connect with Bluetooth**. It can take up to half a minute.

The record button, modes, highlights, battery, sleep and wake then work over Bluetooth.

## Every day after that

- Camera on and awake: the app connects over Wi-Fi by itself.
- Camera was asleep or off: a GoPro does not rejoin Wi-Fi by itself. Turn it on, then press
  **Wi-Fi and Bluetooth > Connect with Bluetooth**. It wakes a sleeping camera, puts it back on your Wi-Fi and starts the
  video, without the password.

## Change between USB and Wi-Fi

- **Plug the cable in** while the picture comes over Wi-Fi: the app connects over USB first and only then changes over.
  If the camera does not answer over USB, the picture stays on Wi-Fi.
- **Pull the cable** when the Overview page says **Wi-Fi is ready too, so you can unplug the cable**. The last picture stands
  still for a few seconds, then it goes on.
- To choose by hand: **Settings > Connection > Switch now**, in the Advanced view. Your preferred order is there too.

## When it does not work

**No GoPro found over Bluetooth.**
- Check the four things [above](#do-i-have-to-pair-the-gopro-in-windows-first), the pairing screen first of all.
- Move the camera closer and search again. A camera that was just disconnected can need over 15 seconds to answer.

**Found, but it cannot connect or pair.**
1. Try a second time. The first attempt fails now and then.
2. In Windows, open **Settings > Bluetooth & devices > Devices**, find the GoPro, and choose **Remove device**.
3. Open the pairing screen on the camera again, and connect from GoMaxWebcam, not from Windows.
4. Still not? Turn Bluetooth off and on in Windows, and turn the camera off and on.

**"The camera could not join that Wi-Fi network."** The password is wrong, or the signal is weak. Try the password on a phone
first.

**"The camera cannot see that Wi-Fi network."** Check the name, including capital letters, and move the camera closer to the
router.

**The camera joined, but there is no picture.**
- The PC must be on the same network. Guest networks usually keep devices apart, so do not use one.
- If Windows asks about network access for Python, choose **Allow**. A VPN can also get in the way; try without it.

**"Was not set up before", or "has not joined your Wi-Fi yet".** Use **Set up the camera** once.

**Another app lost its Wi-Fi access to the camera after the setup.** That can happen with a camera that was set up before.
Set it up again in that app.

**"The camera is frozen."** It still connects but does not answer. Hold its **Mode** button, on the side, for 10 seconds until
it turns off, or take the battery out. Then turn it on again. Our HERO13 did this twice during long tests over Wi-Fi; we do
not know why yet.

**Connecting is slow.** Over Bluetooth, up to half a minute is normal, and longer while the camera also streams over Wi-Fi.

More: [general problems](INSTALL.md#problems).
