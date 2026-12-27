# MotoLink

MotoLink is a Linux companion app for the Motorola Moto G85 5G on Fedora. It gives
you Smart Connect-style features on a GNOME/Wayland desktop using standard tools:
adb for the connection, scrcpy for screen mirroring and app streaming, v4l2loopback
for a webcam, wl-clipboard for the clipboard, and optionally the GSConnect extension
for notifications and file sharing.

MotoLink is written in Python 3 with GTK4 and Libadwaita. It has no pip dependencies.

## Requirements

Fedora packages (system Python with PyGObject):

```sh
sudo dnf install python3-gobject gtk4 libadwaita android-tools wl-clipboard ffmpeg
```

scrcpy 5.2 is installed into your home directory, not from the Fedora repositories:

```sh
./install.sh --with-scrcpy
```

The download is checked against the SHA256SUMS.txt published with the scrcpy release.

Optional, for the webcam feature: v4l2loopback from RPM Fusion. After it is installed,
load the module with:

```sh
sudo modprobe v4l2loopback exclusive_caps=1 card_label="MotoLink Camera"
```

This needs to be run again after each reboot unless you configure it to load
automatically. If the module is already loaded with another label (for example
"OBS Virtual Camera"), MotoLink uses that device, and video apps list the webcam
under that label.

Optional, for notifications, SMS, media control and file sharing: the GSConnect
GNOME Shell extension, plus the KDE Connect app on the phone (see the UPI section).

## Install and launch

Run from the source tree without installing:

```sh
./motolink
```

Or install for your user account only (no root needed):

```sh
./install.sh
```

After installing, start MotoLink with `motolink` in a terminal, or from the
application grid. The launcher is in `~/.local/bin`. If that directory is not on
your PATH, the installer prints a warning.

## Preparing the phone

On the phone:

1. Go to Settings > About phone and tap "Build number" 7 times to enable Developer options.
2. Go to Settings > System > Developer options.
3. Turn on "USB debugging". Connect the phone with a USB data cable and accept the
   RSA fingerprint prompt on the phone.
4. For wireless use, turn on "Wireless debugging" and choose "Pair device with pairing
   code". Enter the pairing code and the IP:port shown on the phone into MotoLink.

## Features

- Device hub: lists USB and Wi-Fi connections with status badges.
- Mirror: shows and controls the phone screen through scrcpy.
- App streaming: runs a single app in a virtual display and streams it to the desktop.
- Webcam: sends the phone camera to a v4l2loopback device, through scrcpy.
- Files: browses and transfers files over adb.
- Clipboard: sends text to the phone or fetches it from the phone on request. No
  mirror window is needed, but the phone must be unlocked.
- Settings: application preferences.

## UPI and banking apps

Many Indian UPI and banking apps refuse to run while USB debugging is on. When you
have finished using MotoLink, switch off "USB debugging" and "Wireless debugging" in
Developer options. Then reopen your banking or UPI app.

GSConnect (the KDE Connect app on the phone) does not need debugging enabled. It keeps
clipboard sync, notifications, SMS, media control and file sharing working over Wi-Fi
with debugging switched off. Use GSConnect for day-to-day phone features, and turn
debugging on only when you need MotoLink's mirror, app streaming or webcam.

## Limits compared with Windows Smart Connect

- There is no cross-device mouse and keyboard sharing.
- Mirror, app streaming and webcam need ADB, so they require debugging to be on.
- Clipboard send and fetch are manual, plain text only, and need the phone unlocked.
- Automatic clipboard sync works only while a mirror window is open: phone to
  laptop on every change, laptop to phone when you press Ctrl+V in that window.
- On this phone the video encoder does not accept the full 1080x2400 screen, so the
  "Native" resolution streams 864x1920.
- The webcam goes through scrcpy and v4l2loopback. It does not use a Motorola driver.
- Call handling is not supported.

## Configuration

MotoLink stores its settings in:

```
~/.config/motolink/config.json
```

Delete this file to reset MotoLink to its defaults.

## Uninstall

```sh
./install.sh --uninstall
```

This removes the app, the launcher, the desktop entry and the icons. It does not
remove `~/.config/motolink`, the cached app names in `~/.cache/motolink`, or the
scrcpy directory (`~/.local/share/motolink/scrcpy`). Delete those by hand if you no longer want them.

## Project layout

```
motolink               development launcher (runs from src/)
install.sh             user-level installer, uninstaller and scrcpy fetcher
pyproject.toml         package metadata (setuptools, src layout)
src/motolink/          application package (python3 -m motolink)
data/                  desktop entry template, icons, GTK CSS
tests/                 unit tests
docs/                  notes and reference material
```

## Running tests

```sh
python3 -m unittest discover -s tests
```

## Verified on

Fedora 44, GNOME on Wayland, moto g85 5G with Android 16, scrcpy 5.2, adb 37, over
USB unless stated:

- Unit tests and the built-in smoke test (from the source tree and the installed copy).
- App list with real app names, search, and opening Settings through the mirroring
  fallback used when a separate display is not available.
- 20 MB file push and pull with matching SHA256.
- Clipboard send and fetch with the phone unlocked.
- Mirroring, including with the phone screen turned off, which is restored afterwards.
- Webcam through v4l2loopback: the front camera delivered a picture. The back camera
  ran but gave black frames in this test.
- Switching to Wi-Fi from USB, mirroring over Wi-Fi and disconnecting.
- Messages for no phone, unauthorized and offline, using a stand-in adb.
- User-level install, and no scrcpy processes left on either side after the app is
  terminated or killed.

Not verified: pairing with a code, loading v4l2loopback from the app, and behaviour
with the phone locked.
