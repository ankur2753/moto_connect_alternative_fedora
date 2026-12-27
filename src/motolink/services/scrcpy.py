"""scrcpy service layer: argv builders, session management and phone clipboard.

Everything here was checked against scrcpy 5.2 and a moto g85 5G on Android 16.

Threading and callbacks
-----------------------
Public methods must be called from the GLib main thread. Nothing blocks the
main loop except ``SessionManager.stop_all``, which is meant for shutdown.
Every ``callback(result, error)`` runs exactly once on the main loop.

``start_*`` always return a ``Session`` immediately, in state "starting" with
pid 0; the process is launched from the main loop. All failures, including bad
options, therefore arrive through the "session-failed" signal. Sessions started
together are launched one after the other, about two seconds apart, because
scrcpy clients interfere with each other while starting (_ServerFileGate).

Clipboard: what works and what does not
---------------------------------------
* A scrcpy window with autosync copies the phone clipboard to the laptop when
  it changes. The other direction only happens when Ctrl+V (or MOD+v) is
  pressed inside that window; changing the laptop clipboard alone sends nothing.
* A windowless scrcpy (``--no-video --no-audio --no-window``) logs "Device
  clipboard copied", but on GNOME/Wayland the laptop clipboard does not change,
  so it is not used.
* ``push_clipboard`` and ``pull_clipboard`` therefore start the scrcpy server
  for about a second in control-only mode and exchange the scrcpy control
  messages SET_CLIPBOARD and GET_CLIPBOARD directly. The server runs as the
  Android shell user, which holds READ_CLIPBOARD_IN_BACKGROUND. No mirroring
  session or window is needed and the phone screen is not turned on.
* A push is confirmed by the phone and then read back before success is
  reported.
* Limits: plain text only, up to 256 KiB. While the
  phone is locked Android does not let the server read the clipboard, so both
  directions fail with an error. The server sends no reply when there is no text, so a pull cannot
  tell "locked", "empty" and "not text" apart.
* The control protocol is private to scrcpy. The server verifies that the
  client version matches its own, and the two message types used here have to
  be rechecked when scrcpy is upgraded.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import re
import secrets
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("GObject", "2.0")
from gi.repository import Gio, GLib, GObject  # noqa: E402

Callback = Callable[[Any, "Exception | None"], None]

_log = logging.getLogger(__name__)

EARLY_EXIT_SECONDS = 4.0
APP_LOOKUP_SECONDS = 10.0
LIST_APPS_SECONDS = 20.0
CLIPBOARD_JOIN_SECONDS = 5.0
STDERR_TAIL_LINES = 40
CLIPBOARD_MAX_BYTES = (1 << 18) - 14

_PACKAGE_RE = re.compile(r"[A-Za-z0-9_.]+")
_VIDEO_DEVICE_RE = re.compile(r"/dev/video\d+", re.ASCII)
# Spaces and () occur in mDNS serials: "adb-XXXX-yyy (2)._adb-tls-connect._tcp".
_SERIAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:%\[\] ()-]*")
_BITRATE_RE = re.compile(r"[1-9]\d*[KM]?", re.ASCII)
_SIZE_RE = re.compile(r"[1-9]\d*x[1-9]\d*", re.ASCII)
_VIDEO_CODECS = ("h264", "h265", "av1", "vp8", "vp9")


class ScrcpyError(Exception):
    """A failure with a short message that can be shown to the user."""

    def __init__(self, message: str, stderr_tail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.stderr_tail = stderr_tail


# --------------------------------------------------------------------------
# Capabilities


@dataclass(frozen=True)
class Capabilities:
    version: tuple[int, ...]
    version_str: str
    flags: frozenset[str]

    def has(self, flag: str) -> bool:
        return flag in self.flags

    @property
    def virtual_display(self) -> bool:
        return self.has("--new-display")

    @property
    def start_app(self) -> bool:
        return self.has("--start-app")

    @property
    def camera(self) -> bool:
        return self.has("--video-source") and self.has("--camera-facing")

    @property
    def v4l2(self) -> bool:
        return self.has("--v4l2-sink")

    @property
    def audio(self) -> bool:
        return self.has("--no-audio")


def parse_capabilities(version_text: str, help_text: str) -> Capabilities:
    match = re.search(r"\bscrcpy v?(\d+(?:\.\d+)*)", version_text)
    if match is None:
        raise ScrcpyError("Could not determine the scrcpy version.", version_text[-2000:])
    # Definitions are indented by exactly four spaces; prose is deeper.
    flags = re.findall(r"^    (?:-\w, )?(--[a-z0-9][a-z0-9-]*)", help_text, re.MULTILINE)
    if not flags:
        raise ScrcpyError("Could not read the scrcpy option list.", help_text[-2000:])
    version_str = match.group(1)
    return Capabilities(
        tuple(int(part) for part in version_str.split(".")), version_str, frozenset(flags)
    )


# --------------------------------------------------------------------------
# Options


@dataclass
class MirrorOptions:
    resolution_cap: int = 0
    max_fps: int = 60
    video_bitrate: str = "8M"
    video_codec: str = "h264"
    audio: bool = True
    stay_awake: bool = True
    turn_screen_off: bool = False
    clipboard_autosync: bool = True
    window_title: str = ""


@dataclass
class VirtualDisplayOptions:
    width: int = 1920
    height: int = 1080
    dpi: int = 240
    max_fps: int = 60
    video_bitrate: str = "8M"
    video_codec: str = "h264"
    audio: bool = True


@dataclass
class CameraOptions:
    facing: str = "back"
    size: str = "1920x1080"
    fps: int = 30
    orientation: int = 0
    v4l2_device: str = "/dev/video0"
    preview: bool = False
    video_codec: str = "h264"
    video_bitrate: str = "8M"


# --------------------------------------------------------------------------
# Validation and argv builders


def validate_package(package: str) -> str:
    if not _PACKAGE_RE.fullmatch(package):
        raise ScrcpyError(f"Invalid Android package name: {package!r}")
    return package


def validate_v4l2_device(path: str) -> str:
    if not _VIDEO_DEVICE_RE.fullmatch(path):
        raise ScrcpyError(f"Invalid video device path: {path!r}")
    return path


def validate_serial(serial: str) -> str:
    if not _SERIAL_RE.fullmatch(serial):
        raise ScrcpyError(f"Invalid device serial: {serial!r}")
    return serial


def max_size_for_cap(cap: int, device_width: int, device_height: int) -> int:
    """Translate a short-side cap ("1080p", "720p") into a --max-size value.

    --max-size limits the LONGER side of the video, while the cap names the
    shorter one. For a 1080x2400 phone, passing 1080 directly would give a tiny
    486x1080 picture. Scaling the long side by cap / short side gives
    720 -> 1600 (720x1600) and 1080 -> 2400 (1080x2400). The result never
    exceeds the native long side, because scrcpy does not upscale. 0 = no limit.
    """
    if cap <= 0:
        return 0
    short, long = sorted((device_width, device_height))
    if short <= 0:
        return cap
    return min(long, round(long * cap / short))


def _require(caps: Capabilities, flag: str, feature: str) -> None:
    if not caps.has(flag):
        raise ScrcpyError(
            f"{feature} needs a newer scrcpy: version {caps.version_str} "
            f"does not support {flag}. Update scrcpy and try again."
        )


def _positive(value: int, name: str) -> int:
    if value <= 0:
        raise ScrcpyError(f"{name} must be greater than zero.")
    return int(value)


def _add(args: list[str], caps: Capabilities, flag: str, value: object = None) -> None:
    if caps.has(flag):
        args.append(flag if value is None else f"{flag}={value}")


def _base_args(scrcpy_path: str, serial: str) -> list[str]:
    return [scrcpy_path, f"--serial={validate_serial(serial)}"]


def _add_encoding(args: list[str], caps: Capabilities, codec: str, bitrate: str) -> None:
    if codec not in _VIDEO_CODECS:
        raise ScrcpyError(f"Unsupported video codec: {codec!r}")
    if not _BITRATE_RE.fullmatch(bitrate):
        raise ScrcpyError(f"Invalid video bit rate: {bitrate!r}")
    _add(args, caps, "--video-codec", codec)
    _add(args, caps, "--video-bit-rate", bitrate)


def _add_max_fps(args: list[str], caps: Capabilities, fps: int) -> None:
    if fps > 0:  # 0 means "no limit"
        _add(args, caps, "--max-fps", fps)


def mirror_args(
    scrcpy_path: str,
    serial: str,
    options: MirrorOptions,
    caps: Capabilities,
    device_size: tuple[int, int] = (1080, 2400),
) -> list[str]:
    """Mirror the phone's main display.

    --stay-awake and --turn-screen-off are control actions: scrcpy rejects them
    together with --no-control, so control always stays enabled here. The help
    limits --stay-awake to a phone that is plugged in; over Wi-Fi on battery it
    is accepted and has no effect.
    """
    args = _base_args(scrcpy_path, serial)
    max_size = max_size_for_cap(options.resolution_cap, *device_size)
    if max_size:
        _add(args, caps, "--max-size", max_size)
    _add_max_fps(args, caps, options.max_fps)
    _add_encoding(args, caps, options.video_codec, options.video_bitrate)
    if not options.audio:
        _add(args, caps, "--no-audio")
    if options.stay_awake:
        _add(args, caps, "--stay-awake")
    if options.turn_screen_off:
        _add(args, caps, "--turn-screen-off")
    if not options.clipboard_autosync:
        _add(args, caps, "--no-clipboard-autosync")
    if options.window_title:
        _add(args, caps, "--window-title", options.window_title)
    return args


def _virtual_display_args(
    scrcpy_path: str,
    serial: str,
    options: VirtualDisplayOptions,
    caps: Capabilities,
    title: str,
) -> list[str]:
    _require(caps, "--new-display", "A separate virtual display")
    width = _positive(options.width, "Display width")
    height = _positive(options.height, "Display height")
    dpi = _positive(options.dpi, "Display density")
    args = _base_args(scrcpy_path, serial)
    args.append(f"--new-display={width}x{height}/{dpi}")
    _add_max_fps(args, caps, options.max_fps)
    _add_encoding(args, caps, options.video_codec, options.video_bitrate)
    if not options.audio:
        _add(args, caps, "--no-audio")
    _add(args, caps, "--window-title", title)
    return args


def desktop_args(
    scrcpy_path: str, serial: str, options: VirtualDisplayOptions, caps: Capabilities
) -> list[str]:
    """An empty secondary desktop on a new virtual display.

    --new-display cannot be combined with --display-id, --no-video or the
    camera source, so none of them is emitted here.
    """
    return _virtual_display_args(scrcpy_path, serial, options, caps, "MotoLink Desktop")


def app_args(
    scrcpy_path: str,
    serial: str,
    options: VirtualDisplayOptions,
    caps: Capabilities,
    package: str,
    title: str = "",
) -> list[str]:
    """One app on its own virtual display. --start-app needs control enabled."""
    validate_package(package)
    _require(caps, "--start-app", "Opening an app in its own window")
    args = _virtual_display_args(scrcpy_path, serial, options, caps, title or package)
    args.append(f"--start-app={package}")
    return args


def camera_args(
    scrcpy_path: str, serial: str, options: CameraOptions, caps: Capabilities
) -> list[str]:
    """Send a phone camera to a v4l2loopback device.

    Rules taken from the help text and scrcpy's own checks:
    * --camera-size excludes --max-size and --camera-ar; --camera-facing
      excludes --camera-id.
    * Input, clipboard and power options do nothing for the camera source, so
      stay-awake and turn-screen-off are not offered. Control only drives torch
      and zoom shortcuts, which need a window: without one it is disabled.
    * With the camera source scrcpy would record the microphone by default. A
      v4l2 device carries no sound, so audio is always off.
    * --orientation and --display-orientation do not affect the v4l2 sink; only
      --capture-orientation rotates the frames themselves.
    """
    _require(caps, "--video-source", "Using the phone as a webcam")
    _require(caps, "--camera-facing", "Using the phone as a webcam")
    _require(caps, "--v4l2-sink", "Using the phone as a webcam")
    if options.facing not in ("back", "front"):
        raise ScrcpyError(f"Unknown camera: {options.facing!r}")
    if options.orientation not in (0, 90, 180, 270):
        raise ScrcpyError(f"Unsupported camera rotation: {options.orientation!r}")
    if not _SIZE_RE.fullmatch(options.size):
        raise ScrcpyError(f"Invalid camera size: {options.size!r}")
    device = validate_v4l2_device(options.v4l2_device)

    args = _base_args(scrcpy_path, serial)
    args += ["--video-source=camera", f"--camera-facing={options.facing}"]
    _add(args, caps, "--camera-size", options.size)
    _add(args, caps, "--camera-fps", _positive(options.fps, "Camera frame rate"))
    if options.orientation:
        _require(caps, "--capture-orientation", "Rotating the camera")
        args.append(f"--capture-orientation={options.orientation}")
    _add_encoding(args, caps, options.video_codec, options.video_bitrate)
    _add(args, caps, "--no-audio")
    args.append(f"--v4l2-sink={device}")
    if options.preview:
        _add(args, caps, "--window-title", "MotoLink Camera")
    else:
        # --no-window appeared after --no-video-playback; either is enough.
        if caps.has("--no-window"):
            args.append("--no-window")
        else:
            _require(caps, "--no-video-playback", "A webcam without a preview window")
            args.append("--no-video-playback")
        _add(args, caps, "--no-control")
    return args


# --------------------------------------------------------------------------
# Cameras


@dataclass(frozen=True)
class Camera:
    id: str
    facing: str
    native_size: str
    fps_list: tuple[int, ...]


_CAMERA_RE = re.compile(
    r"--camera-id=(\S+)\s+\((\w+), (\d+x\d+)(?:, fps=[\[{]([\d, ]*)[\]}])?"
)


def _parse_camera_line(line: str) -> Camera | None:
    match = _CAMERA_RE.search(line)
    if match is None:
        return None
    fps = tuple(int(value) for value in re.findall(r"\d+", match.group(4) or ""))
    return Camera(match.group(1), match.group(2), match.group(3), fps)


def parse_cameras(text: str) -> list[Camera]:
    """Parse --list-cameras or --list-camera-sizes output, one entry per id."""
    cameras: dict[str, Camera] = {}
    for line in text.splitlines():
        camera = _parse_camera_line(line)
        if camera is not None:
            cameras.setdefault(camera.id, camera)
    return list(cameras.values())


def parse_camera_sizes(text: str) -> dict[str, list[str]]:
    """Map camera id to its normal (not high-speed) sizes."""
    sizes: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        camera = _parse_camera_line(line)
        if camera is not None:
            current = sizes.setdefault(camera.id, [])
            continue
        match = re.fullmatch(r"\s+- (\d+x\d+)\s*", line)
        if match is None:
            current = None  # high-speed section or unrelated output
        elif current is not None and match.group(1) not in current:
            current.append(match.group(1))
    return sizes


# --------------------------------------------------------------------------
# App names

# "--list-apps" prints " * Name   package" (system) or " - Name   package".
# A name of 30 characters or more pushes the package onto the next line.
_APP_LINE_RE = re.compile(r"^ [*-] (.+?)\s{2,}([A-Za-z0-9_.]+)$")
_APP_NAME_RE = re.compile(r"^ [*-] (.+)$")
_APP_WRAPPED_RE = re.compile(r"^\s{20,}([A-Za-z0-9_.]+)$")


def _clean_label(name: str) -> str:
    """Drop invisible characters, which would break searching and sorting."""
    return "".join(c for c in name if unicodedata.category(c) not in ("Cc", "Cf")).strip()


def parse_app_list(text: str) -> dict[str, str]:
    """Map package name to the app's real name."""
    labels: dict[str, str] = {}
    pending = ""
    listing = False
    for line in text.split("\n"):
        line = line.rstrip()
        if "List of apps:" in line:
            listing = True
            continue
        if not listing:
            continue
        wrapped = _APP_WRAPPED_RE.match(line) if pending else None
        if wrapped:
            name, package, pending = pending, wrapped[1], ""
        else:
            match = _APP_LINE_RE.match(line)
            if match is None:
                start = _APP_NAME_RE.match(line)
                pending = start[1] if start else ""
                continue
            name, package, pending = match[1], match[2], ""
        label = _clean_label(name)
        if label and "." in package:
            labels[package] = label
    return labels


def label_cache_path(serial: str) -> Path:
    base = os.environ.get("XDG_CACHE_HOME", "")
    root = Path(base) if os.path.isabs(base) else Path.home() / ".cache"
    return root / "motolink" / f"labels-{re.sub(r'[^A-Za-z0-9._-]', '_', serial)}.json"


def load_label_cache(serial: str) -> dict[str, str]:
    """The names saved by the last listing; empty if missing or damaged."""
    try:
        data = json.loads(label_cache_path(serial).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if isinstance(value, str) and value}


def save_label_cache(serial: str, labels: dict[str, str]) -> None:
    path = label_cache_path(serial)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".labels-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(labels, handle, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


# --------------------------------------------------------------------------
# Failure messages

# First match wins, so specific causes come before generic consequences.
_FAILURE_HINTS: tuple[tuple[str, str], ...] = (
    (
        r"unauthorized",
        "The phone has not authorised this computer. Unlock the phone and accept "
        "the USB debugging prompt.",
    ),
    (
        r"Could not find (any )?ADB device|no devices/emulators found|device '.*' not found"
        r"|device offline|Device could not be connected",
        "The phone was not found. Check the cable or Wi-Fi connection and that USB "
        "debugging is on.",
    ),
    (r"Multiple \(\d+\) ADB devices", "Several phones match. Disconnect the others."),
    (
        r"Failed to open output device: /dev/video|Failed to write header to /dev/video"
        r"|Could not (open codec for|start) v4l2",
        "The virtual webcam device could not be opened. It may be missing, in use by "
        "another program, or not writable by your user.",
    ),
    (r"Failed to write v4l2 frame|Could not send .*v4l2", "Writing to the virtual webcam failed."),
    (
        r"Camera disconnected|CAMERA_IN_USE|CAMERA_DISABLED|MAX_CAMERAS_IN_USE"
        r"|CameraAccessException|Camera error",
        "The phone camera is unavailable. Another app may be using it, or camera access "
        "is turned off in the phone's privacy settings.",
    ),
    (
        r"No matching camera found|Camera id not found|Could not select camera size",
        "The phone has no camera matching the selected settings.",
    ),
    (r"SecurityException.*camera|camera.*permission", "The phone denied access to the camera."),
    (
        r"Video encoder .* not found|Unknown encoder|Incorrect encoder type"
        r"|Could not create (default )?video encoder",
        "The phone does not support the selected video codec. Choose H.264 and try again.",
    ),
    (
        r"secure (virtual )?display|FLAG_SECURE",
        "Android blocked a secure screen. Unlock the phone and try again.",
    ),
    (
        r"Could not create (virtual ?)?display|virtual display.*not supported"
        r"|New virtual display requires",
        "This phone does not allow a separate virtual display.",
    ),
    (
        r"Aborted|ClassNotFoundException",
        "The scrcpy helper could not start on the phone. Try again.",
    ),
)

# The bundled scrcpy tries VA-API first and falls back to software decoding.
# A capture error is normally followed by a successful retry at a lower size.
_HARMLESS_RE = re.compile(r"\[FFmpeg\]|window icon|Capture/encoding error")


def describe_failure(output: str, exit_status: int | None = None, kind: str = "") -> str:
    """Turn scrcpy output into one short sentence for the user."""
    for pattern, message in _FAILURE_HINTS:
        if re.search(pattern, output, re.IGNORECASE):
            return message
    if exit_status is not None and exit_status < 0:
        return f"scrcpy was terminated by signal {-exit_status}."
    if kind == "camera" and re.search(
        r"Capture/encoding error|Demuxer 'video': stream disabled", output
    ):
        return (
            "The phone camera did not start with these settings. Try another size, "
            "frame rate or camera."
        )
    if exit_status == 2 or "Device disconnected" in output:
        return "The phone was disconnected."
    errors = [
        line.split("ERROR:", 1)[1].strip()
        for line in output.splitlines()
        if "ERROR:" in line and not _HARMLESS_RE.search(line)
    ]
    if errors:
        return f"scrcpy failed: {errors[0]}"
    if "Capture/encoding error" in output:
        return (
            "The phone could not encode its screen with these settings. Try a lower "
            "resolution or H.264."
        )
    return f"scrcpy stopped unexpectedly (exit status {exit_status})."


# --------------------------------------------------------------------------
# Background helpers


def _deliver(callback: Callback, result: Any, error: Exception | None) -> None:
    def run() -> bool:
        callback(result, error)
        return GLib.SOURCE_REMOVE

    GLib.idle_add(run)


def _in_thread(work: Callable[[], Any], callback: Callback) -> threading.Thread:
    """Run blocking work in a thread; report once on the main loop."""

    def run() -> None:
        try:
            result = work()
        except ScrcpyError as error:
            _deliver(callback, None, error)
        except Exception as error:  # the callback must run whatever happens
            _deliver(callback, None, ScrcpyError(f"Unexpected error: {error}"))
        else:
            _deliver(callback, result, None)

    thread = threading.Thread(target=run, name="motolink-scrcpy", daemon=True)
    thread.start()
    return thread


def _run(argv: Sequence[str], timeout: float, adb_path: str = "/usr/bin/adb") -> tuple[int, str]:
    try:
        done = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            env={**os.environ, "ADB": adb_path},
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise ScrcpyError(f"{os.path.basename(argv[0])} did not answer in time.") from error
    except OSError as error:
        raise ScrcpyError(
            f"Could not run {os.path.basename(argv[0])}: {error.strerror}."
        ) from error
    return done.returncode, done.stdout.decode("utf-8", "replace")


class _ServerFileGate:
    """Lets one scrcpy at a time go through its start-up phase.

    All scrcpy clients push their server to the same path on the phone, and a
    cleanup process deletes that file about half a second after each start. If
    two starts overlap, the second one either aborts or silently runs without
    its cleanup process, which leaves "stay awake" enabled on the phone.
    """

    _HOLD_LIMIT = 10.0  # a start that never connects must not block others

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: object = None
        self._free_at = 0.0

    def try_acquire(self, owner: object) -> bool:
        with self._lock:
            now = time.monotonic()
            if now < self._free_at:
                return False
            self._owner = owner
            self._free_at = now + self._HOLD_LIMIT
            return True

    def release(self, owner: object, settle: float) -> None:
        with self._lock:
            if self._owner is owner:
                self._owner = None
                self._free_at = time.monotonic() + settle


_SETTLE_SECONDS = 1.5
_server_file = _ServerFileGate()


def _detect(scrcpy_path: str, adb_path: str = "/usr/bin/adb") -> Capabilities:
    outputs = []
    for flag in ("--version", "--help"):
        status, output = _run([scrcpy_path, flag], 10, adb_path)
        if status != 0:
            raise ScrcpyError("scrcpy is installed but does not run.", output[-2000:])
        outputs.append(output)
    return parse_capabilities(outputs[0], outputs[1])


def detect_capabilities(
    scrcpy_path: str, callback: Callback, adb_path: str = "/usr/bin/adb"
) -> None:
    _in_thread(lambda: _detect(scrcpy_path, adb_path), callback)


def list_cameras(
    scrcpy_path: str, serial: str, callback: Callback, adb_path: str = "/usr/bin/adb"
) -> None:
    """Report list[Camera]."""

    def work() -> list[Camera]:
        argv = [*_base_args(scrcpy_path, serial), "--list-cameras"]
        while not _server_file.try_acquire(argv):
            time.sleep(0.1)
        try:
            status, output = _run(argv, 20, adb_path)
        finally:
            _server_file.release(argv, _SETTLE_SECONDS)
        cameras = parse_cameras(output)
        if status != 0 or not cameras:
            raise ScrcpyError(describe_failure(output, status, "camera"), output[-2000:])
        return cameras

    _in_thread(work, callback)


# --------------------------------------------------------------------------
# Clipboard

_CLIPBOARD_JAR = "/data/local/tmp/motolink-scrcpy-server.jar"
_MSG_GET_CLIPBOARD = 8
_MSG_SET_CLIPBOARD = 9
_DEVICE_MSG_CLIPBOARD = 0
_DEVICE_MSG_ACK_CLIPBOARD = 1
_CLIPBOARD_REPLY_SECONDS = 2.0


def encode_set_clipboard(text: str, sequence: int) -> bytes:
    data = text.encode("utf-8")
    if len(data) > CLIPBOARD_MAX_BYTES:
        raise ScrcpyError("The clipboard text is too long to send (limit 256 KiB).")
    return struct.pack(">BQBI", _MSG_SET_CLIPBOARD, sequence, 0, len(data)) + data


def _find_server(scrcpy_path: str) -> str:
    resolved = Path(scrcpy_path).resolve()
    candidates = [
        Path(os.environ.get("SCRCPY_SERVER_PATH") or resolved.parent / "scrcpy-server"),
        resolved.parent.parent / "share/scrcpy/scrcpy-server",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise ScrcpyError("The scrcpy-server file was not found next to scrcpy.")


class _ClipboardClient:
    """A short control-only conversation with the scrcpy server (blocking)."""

    def __init__(
        self, adb_path: str, server_path: str, version: str, serial: str, cancel: threading.Event
    ) -> None:
        self._adb_argv = [adb_path, "-s", validate_serial(serial)]
        self._server_path = server_path
        self._version = version
        self._cancel = cancel
        self._scid = f"{secrets.randbits(31):08x}"
        self._port = 0
        self._process: subprocess.Popen[bytes] | None = None
        self._socket: socket.socket | None = None

    def _adb(self, *args: str) -> str:
        status, output = _run([*self._adb_argv, *args], 10)
        if status != 0:
            raise ScrcpyError(describe_failure(output, status), output[-2000:])
        return output

    def __enter__(self) -> _ClipboardClient:
        try:
            self._open()
        except BaseException:
            self.__exit__()
            raise
        return self

    def _open(self) -> None:
        self._adb("push", self._server_path, _CLIPBOARD_JAR)
        self._port = int(self._adb("forward", "tcp:0", f"localabstract:scrcpy_{self._scid}"))
        argv = [
            *self._adb_argv,
            "shell",
            f"CLASSPATH={_CLIPBOARD_JAR}",
            "app_process",
            "/",
            "com.genymobile.scrcpy.Server",
            self._version,
            f"scid={self._scid}",
            "log_level=warn",
            "video=false",
            "audio=false",
            "tunnel_forward=true",
            "clipboard_autosync=false",
            "cleanup=false",
            "power_on=false",
            "send_device_meta=false",
        ]
        self._process = subprocess.Popen(
            _with_parent_death_signal(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        # adb accepts the connection even before the server listens, and closes
        # it again; the server's dummy byte is the proof of a real connection.
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not self._cancel.is_set():
            if self._process.poll() is not None:
                output = self._process.stdout.read().decode("utf-8", "replace")
                raise ScrcpyError(
                    describe_failure(output, self._process.returncode), output[-2000:]
                )
            connection = None
            try:
                connection = socket.create_connection(("127.0.0.1", self._port), 2)
                if connection.recv(1):
                    self._socket = connection
                    return
            except OSError:
                pass
            if connection is not None:
                connection.close()
            time.sleep(0.05)
        raise ScrcpyError("The phone did not open a clipboard connection in time.")

    def __exit__(self, *_exc: object) -> None:
        # Closing the socket makes the server on the phone exit by itself.
        if self._socket is not None:
            self._socket.close()
        if self._process is not None:
            if self._socket is None and self._cancel.is_set():
                self._process.kill()  # never connected, so it will not exit by itself
            try:
                self._process.wait(3)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
            self._process.stdout.close()
        cleanup = [["shell", "rm", "-f", _CLIPBOARD_JAR]]
        if self._port:
            cleanup.append(["forward", "--remove", f"tcp:{self._port}"])
        for args in cleanup:
            try:
                self._adb(*args)
            except ScrcpyError:
                pass  # the phone may be gone; nothing else to undo

    def _receive(self, size: int, deadline: float) -> bytes:
        assert self._socket is not None
        data = b""
        while len(data) < size:
            if self._cancel.is_set():
                raise ScrcpyError("The clipboard transfer was cancelled.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            self._socket.settimeout(min(remaining, 0.2))
            try:
                chunk = self._socket.recv(size - len(data))
            except TimeoutError:
                continue
            if not chunk:
                raise ScrcpyError("The phone closed the clipboard connection.")
            data += chunk
        return data

    def get(self) -> str | None:
        """Return the phone clipboard, or None if Android reports no text."""
        assert self._socket is not None
        self._socket.sendall(bytes((_MSG_GET_CLIPBOARD, 0)))
        try:
            header = self._receive(5, time.monotonic() + _CLIPBOARD_REPLY_SECONDS)
        except TimeoutError:
            return None  # the server sends nothing when there is no text
        kind, length = struct.unpack(">BI", header)
        if kind != _DEVICE_MSG_CLIPBOARD:
            raise ScrcpyError("The phone sent an unexpected clipboard reply.")
        return self._receive(length, time.monotonic() + 10).decode("utf-8", "replace")

    def set(self, text: str) -> None:
        assert self._socket is not None
        self._socket.settimeout(10)
        self._socket.sendall(encode_set_clipboard(text, 1))
        reply = self._receive(9, time.monotonic() + 5)
        if struct.unpack(">BQ", reply) != (_DEVICE_MSG_ACK_CLIPBOARD, 1):
            raise ScrcpyError("The phone sent an unexpected clipboard reply.")


# --------------------------------------------------------------------------
# Sessions

# PR_SET_PDEATHSIG must be set in the child. Running Python between fork() and
# exec() of this multi-threaded process (what Gio's child-setup would do) can
# deadlock, so a tiny interpreter sets it and then execs scrcpy: same pid, and
# the setting survives exec. The getppid() check covers a parent that died
# before prctl() ran.
_PDEATHSIG_LAUNCHER = (
    "import ctypes, os, sys\n"
    "ctypes.CDLL(None).prctl(1, 15, 0, 0, 0)\n"
    "if os.getppid() != int(sys.argv[1]): sys.exit(143)\n"
    "try:\n"
    "    os.execv(sys.argv[2], sys.argv[2:])\n"
    "except OSError as e:\n"
    "    print('ERROR: Could not run', sys.argv[2], e.strerror, flush=True)\n"
    "    sys.exit(127)\n"
)


def _with_parent_death_signal(argv: Sequence[str]) -> list[str]:
    python = sys.executable or "/usr/bin/python3"
    return [python, "-I", "-S", "-c", _PDEATHSIG_LAUNCHER, str(os.getpid()), *argv]


class Session(GObject.Object):
    """One scrcpy process. Attributes are read-only for users of this class."""

    __gtype_name__ = "MotoLinkScrcpySession"
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self, session_id: int, kind: str, title: str, serial: str) -> None:
        super().__init__()
        self.id = session_id
        self.kind = kind
        self.title = title
        self.serial = serial
        self.argv: list[str] = []
        self.pid = 0
        self.started = time.monotonic()
        self.state = "starting"
        self.exit_status: int | None = None
        self._tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._build: Callable[[Capabilities], list[str]] | None = None
        self._process: Gio.Subprocess | None = None
        self._stopping = False
        self._connected = False
        self._app_started = False
        self._retried = False
        self._output_closed = False
        self._fatal = ""
        # start_app only: called instead of "session-failed" on an early failure.
        self._fallback: Callable[[], None] | None = None
        self._on_ready: Callable[[], None] | None = None

    @property
    def stderr_tail(self) -> str:
        """The last lines of scrcpy output (stdout and stderr combined)."""
        return "\n".join(self._tail)


LaunchFallback = Callable[[str, str, Callback], None]


class SessionManager(GObject.Object):
    """Starts, watches and stops scrcpy processes.

    "session-removed" is emitted for every session that ends, and before
    "session-failed" when the end was a failure. Closing the scrcpy window or
    calling ``stop`` is a normal end.
    """

    __gtype_name__ = "MotoLinkScrcpySessionManager"
    __gsignals__ = {
        "session-added": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        "session-removed": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        "session-failed": (GObject.SignalFlags.RUN_LAST, None, (object, str)),
    }

    def __init__(
        self,
        scrcpy_path: str,
        adb_path: str = "/usr/bin/adb",
        capabilities: Capabilities | None = None,
    ) -> None:
        super().__init__()
        self.scrcpy_path = scrcpy_path
        self.adb_path = adb_path
        self.capabilities = capabilities
        self.sessions: list[Session] = []
        self._ids = itertools.count(1)
        self._detecting = False
        self._clipboard_lock = threading.Lock()
        self._clipboard_cancel = threading.Event()
        self._listings: set[subprocess.Popen[bytes]] = set()
        self._clipboard_threads: set[threading.Thread] = set()
        # Bumped by cancel_pending; a pending app fallback compares them.
        self._cancelled_all = 0
        self._cancelled: dict[str, int] = {}
        # Set by the owner to skip a fallback mirror for a phone that has gone.
        self.device_present: Callable[[str], bool] | None = None
        if capabilities is None:
            self._detect_capabilities()

    # -- public API --------------------------------------------------------

    def start_mirror(
        self, serial: str, opts: MirrorOptions, device_size: tuple[int, int] = (1080, 2400)
    ) -> Session:
        return self._start(
            "mirror",
            opts.window_title or "Phone screen",
            serial,
            lambda caps: mirror_args(self.scrcpy_path, serial, opts, caps, device_size),
        )

    def start_desktop(self, serial: str, vd_opts: VirtualDisplayOptions) -> Session:
        return self._start(
            "desktop",
            "Desktop",
            serial,
            lambda caps: desktop_args(self.scrcpy_path, serial, vd_opts, caps),
        )

    def start_camera(self, serial: str, cam_opts: CameraOptions) -> Session:
        """Start the webcam, replacing any running camera session.

        Android hands the camera to the newest client. The older scrcpy keeps
        running with a frozen picture, so it is stopped here.
        """

        def build(caps: Capabilities) -> list[str]:
            argv = camera_args(self.scrcpy_path, serial, cam_opts, caps)
            name = os.path.basename(cam_opts.v4l2_device)
            if not os.path.exists(f"/sys/devices/virtual/video4linux/{name}"):
                raise ScrcpyError(f"{cam_opts.v4l2_device} is not a virtual webcam device.")
            return argv

        for session in list(self.sessions):
            if session.kind == "camera":
                self.stop(session)
        return self._start("camera", f"Webcam ({cam_opts.facing} camera)", serial, build)

    def start_app(
        self,
        serial: str,
        package: str,
        vd_opts: VirtualDisplayOptions,
        mirror_opts: MirrorOptions,
        device_size: tuple[int, int],
        launch_fallback: LaunchFallback,
        on_result: Callable[[Session, str], None],
        title: str = "",
    ) -> None:
        """Open an app on its own display, or launch it and mirror the phone.

        ``on_result`` runs once the session has proved itself: "virtual-display"
        after it survived the first seconds, "fallback-mirror" when the mirror
        is running. If both fail, or the user stops the session first, it is
        not called; failures are reported by "session-failed". An error from
        ``launch_fallback`` does not prevent the mirror from starting.
        """
        session = self._start(
            "app",
            title or package,
            serial,
            lambda caps: app_args(self.scrcpy_path, serial, vd_opts, caps, package, title),
        )
        session._on_ready = lambda: on_result(session, "virtual-display")
        if not _PACKAGE_RE.fullmatch(package):
            return  # reported by the builder; there is nothing to fall back to

        def fallback() -> None:
            generation = self._generation(serial)

            def launched(_result: Any, error: Exception | None) -> None:
                if error is not None:
                    _log.warning("Could not launch %s on the phone: %s", package, error)
                if generation != self._generation(serial):
                    return  # stopped or disconnected while the app was launching
                if self.device_present is not None and not self.device_present(serial):
                    return
                mirror = self.start_mirror(serial, mirror_opts, device_size)
                mirror._on_ready = lambda: on_result(mirror, "fallback-mirror")

            launch_fallback(serial, package, launched)

        session._fallback = fallback

    def stop(self, session: Session) -> None:
        """Ask a session to end; it is killed if it ignores the request."""
        if session.state == "exited" or session._stopping:
            return
        session._stopping = True
        process = session._process
        if process is None:
            self._finalize(session, None)
            return
        process.send_signal(signal.SIGTERM)

        def kill() -> bool:
            if session.state != "exited" and session._process is process:
                process.force_exit()
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(3000, kill)

    def cancel_pending(self, serial: str = "") -> None:
        """Abandon starts that have no session yet, for one phone or for all."""
        if serial:
            self._cancelled[serial] = self._cancelled.get(serial, 0) + 1
        else:
            self._cancelled_all += 1

    def stop_all(self, timeout: float = 2.0) -> None:
        """Stop everything before returning. Needs no running main loop.

        This blocks for up to ``timeout`` seconds, plus a moment for killed
        processes to disappear, so call it only when the application shuts down.
        """
        self.cancel_pending()
        self._clipboard_cancel.set()
        self._clipboard_cancel = threading.Event()
        for listing in list(self._listings):
            listing.terminate()
        sessions = list(self.sessions)
        for session in sessions:
            session._stopping = True
            if session._process is not None:
                session._process.send_signal(signal.SIGTERM)
        self._wait_gone(sessions, timeout)
        for session in sessions:
            if session._process is not None:
                session._process.force_exit()  # no effect once it has exited
        self._wait_gone(sessions, 1.0)
        for session in sessions:
            self._finalize(session, self._exit_status(session))
        # Daemon threads die with the interpreter, which would skip their cleanup.
        deadline = time.monotonic() + CLIPBOARD_JOIN_SECONDS
        for thread in list(self._clipboard_threads):
            thread.join(max(0.0, deadline - time.monotonic()))

    def has_active(self, kind: str | None = None) -> bool:
        return any(kind is None or session.kind == kind for session in self.sessions)

    def push_clipboard(self, serial: str, text: str, callback: Callback) -> None:
        """Set the phone clipboard. The result is True."""

        def talk(client: _ClipboardClient) -> bool:
            client.set(text)
            # The phone acknowledges the message even if Android ignored it.
            if client.get() != text:
                raise ScrcpyError(
                    "The phone clipboard change could not be confirmed. Unlock the phone and "
                    "try again."
                )
            return True

        self._clipboard(serial, talk, callback)

    def pull_clipboard(self, serial: str, callback: Callback) -> None:
        """Read the phone clipboard. The result is the text."""

        def talk(client: _ClipboardClient) -> str:
            text = client.get()
            if text is None:
                raise ScrcpyError(
                    "No text could be read from the phone clipboard. It is empty, holds "
                    "something other than text, or the phone is locked."
                )
            return text

        self._clipboard(serial, talk, callback)

    def list_apps(self, serial: str, callback: Callback) -> None:
        """Read the real app names; the result is {package: name}, also cached.

        This is a full scrcpy start, so it takes its turn with the sessions.
        """

        def work() -> dict[str, str]:
            caps = self.capabilities or _detect(self.scrcpy_path, self.adb_path)
            _require(caps, "--list-apps", "Reading app names")
            argv = [*_base_args(self.scrcpy_path, serial), "--list-apps"]
            while not _server_file.try_acquire(argv):
                time.sleep(0.1)
            try:
                status, output = self._run_listing(argv)
            finally:
                _server_file.release(argv, _SETTLE_SECONDS)
            labels = parse_app_list(output)
            if status != 0 or not labels:
                raise ScrcpyError(describe_failure(output, status), output[-2000:])
            try:
                save_label_cache(serial, labels)
            except OSError as error:
                _log.warning("Could not cache the app names: %s", error)
            return labels

        _in_thread(work, callback)

    # -- internals ---------------------------------------------------------

    def _generation(self, serial: str) -> tuple[int, int]:
        return self._cancelled_all, self._cancelled.get(serial, 0)

    def _run_listing(self, argv: list[str]) -> tuple[int, str]:
        """Like _run, but the child ends with the application."""
        try:
            process = subprocess.Popen(
                _with_parent_death_signal(argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env={**os.environ, "ADB": self.adb_path},
            )
        except OSError as error:
            raise ScrcpyError(f"Could not run scrcpy: {error.strerror}.") from error
        self._listings.add(process)
        try:
            output, _ = process.communicate(timeout=LIST_APPS_SECONDS)
        except subprocess.TimeoutExpired as error:
            process.kill()
            process.communicate()
            raise ScrcpyError("scrcpy did not answer in time.") from error
        finally:
            self._listings.discard(process)
        return process.returncode, output.decode("utf-8", "replace")

    def _clipboard(
        self, serial: str, talk: Callable[[_ClipboardClient], Any], callback: Callback
    ) -> None:
        cancel = self._clipboard_cancel

        def work() -> Any:
            with self._clipboard_lock:  # both directions share one file on the phone
                if cancel.is_set():
                    raise ScrcpyError("The clipboard transfer was cancelled.")
                caps = self.capabilities or _detect(self.scrcpy_path, self.adb_path)
                server = _find_server(self.scrcpy_path)
                try:
                    with _ClipboardClient(
                        self.adb_path, server, caps.version_str, serial, cancel
                    ) as client:
                        return talk(client)
                except TimeoutError as error:
                    raise ScrcpyError("The phone did not confirm the clipboard change.") from error
                except OSError as error:
                    raise ScrcpyError(f"The clipboard connection failed: {error}") from error

        self._clipboard_threads = {t for t in self._clipboard_threads if t.is_alive()}
        self._clipboard_threads.add(_in_thread(work, callback))

    def _detect_capabilities(self) -> None:
        self._detecting = True

        def detected(caps: Capabilities | None, error: Exception | None) -> None:
            self._detecting = False
            self.capabilities = caps
            for session in list(self.sessions):
                if session.state == "starting" and session._process is None:
                    if caps is None:
                        self._fail(session, str(error))
                    else:
                        self._launch(session)

        detect_capabilities(self.scrcpy_path, detected, self.adb_path)

    def _start(
        self, kind: str, title: str, serial: str, build: Callable[[Capabilities], list[str]]
    ) -> Session:
        session = Session(next(self._ids), kind, title, serial)
        session._build = build
        self.sessions.append(session)
        self.emit("session-added", session)

        def begin() -> bool:
            if self.capabilities is not None:
                self._launch(session)
            elif not self._detecting:
                self._detect_capabilities()  # an earlier attempt failed
            return GLib.SOURCE_REMOVE

        GLib.idle_add(begin)
        return session

    def _launch(self, session: Session) -> None:
        if session._stopping or session._process is not None or session.state == "exited":
            return
        assert self.capabilities is not None and session._build is not None
        try:
            session.argv = session._build(self.capabilities)
        except ScrcpyError as error:
            self._fail(session, error.message)
            return
        if not _server_file.try_acquire(session):
            GLib.timeout_add(100, self._relaunch, session)
            return
        try:
            launcher = Gio.SubprocessLauncher.new(
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE
            )
            launcher.setenv("ADB", self.adb_path, True)
            process = launcher.spawnv(_with_parent_death_signal(session.argv))
        except GLib.Error as error:
            _server_file.release(session, 0)
            self._fail(session, f"Could not start scrcpy: {error.message}")
            return
        session._process = process
        session._output_closed = False
        session._connected = False
        session.pid = int(process.get_identifier() or 0)
        session.started = time.monotonic()
        session.emit("changed")
        self._read_output(session, process)
        process.wait_async(None, self._on_exit, session)
        GLib.timeout_add(int(EARLY_EXIT_SECONDS * 1000), self._on_survived, session, process)

    def _read_output(self, session: Session, process: Gio.Subprocess) -> None:
        stream = process.get_stdout_pipe()
        pending = b""

        def on_bytes(source: Gio.InputStream, result: Gio.AsyncResult) -> None:
            nonlocal pending
            try:
                chunk = source.read_bytes_finish(result).get_data() or b""
            except GLib.Error:
                chunk = b""
            *lines, pending = (pending + chunk).split(b"\n")
            if not chunk and pending:
                lines.append(pending)
            for line in lines:
                if session._process is process:
                    self._on_output(session, line.decode("utf-8", "replace").rstrip())
            if chunk:
                source.read_bytes_async(4096, GLib.PRIORITY_DEFAULT, None, on_bytes)
            elif session._process is process:
                session._output_closed = True

        stream.read_bytes_async(4096, GLib.PRIORITY_DEFAULT, None, on_bytes)

    def _on_output(self, session: Session, line: str) -> None:
        session._tail.append(line)
        if "[server] INFO: Device:" in line:
            _server_file.release(session, _SETTLE_SECONDS)
        if session._stopping or session.state == "exited":
            return
        if "[server] INFO: Device:" in line:
            session._connected = True
            self._set_running(session)
        elif session.kind == "camera" and "Camera disconnected" in line:
            # scrcpy keeps running without frames, so end the session.
            self._abort(session, describe_failure(line, kind="camera"))
        elif session.kind == "app" and "INFO: Starting app " in line:
            session._app_started = True
        elif session.kind == "app" and "No app found for package" in line:
            # scrcpy keeps an empty display, and a fallback cannot help either.
            session._fallback = None
            self._abort(session, "This app is not installed on the phone.")

    def _abort(self, session: Session, message: str) -> None:
        session._fatal = message
        self.stop(session)

    def _set_running(self, session: Session) -> None:
        if session.state != "starting":
            return
        session.state = "running"
        session.emit("changed")
        if session.kind != "app":
            self._ready(session)

    def _ready(self, session: Session) -> None:
        on_ready, session._on_ready = session._on_ready, None
        if on_ready is not None:
            on_ready()

    def _on_survived(self, session: Session, process: Gio.Subprocess) -> bool:
        if session._process is process and session.state != "exited" and not session._stopping:
            # Finding the app can take several seconds. Do not wait forever for
            # the log line, in case another scrcpy version words it differently.
            waited = time.monotonic() - session.started
            app_pending = session.kind == "app" and not session._app_started
            if session._connected and not (app_pending and waited < APP_LOOKUP_SECONDS):
                session._fallback = None
                self._ready(session)
            else:
                # Slow phone or link: check again until it is ready or exits.
                GLib.timeout_add(500, self._on_survived, session, process)
        return GLib.SOURCE_REMOVE

    def _on_exit(self, process: Gio.Subprocess, result: Gio.AsyncResult, session: Session) -> None:
        try:
            process.wait_finish(result)
        except GLib.Error:
            pass
        _server_file.release(session, _SETTLE_SECONDS)
        attempts = itertools.count()

        # Give the last output lines, which carry the reason, time to arrive.
        def drain() -> bool:
            if not session._output_closed and next(attempts) < 15:
                return GLib.SOURCE_CONTINUE
            if session._process is process and session.state != "exited":
                self._conclude(session)
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(20, drain)

    def _exit_status(self, session: Session) -> int | None:
        process = session._process
        if process is None or process.get_identifier() is not None:
            return None
        if process.get_if_exited():
            return process.get_exit_status()
        return -process.get_term_sig()

    def _conclude(self, session: Session) -> None:
        status = self._exit_status(session)
        tail = session.stderr_tail
        if session._fatal:
            self._fail(session, session._fatal, status)
        elif session._stopping or (status == 0 and session._connected):
            self._finalize(session, status)
        elif not session._retried and re.search(r"^Aborted|ClassNotFoundException", tail, re.M):
            # Another scrcpy, not started by us, deleted the server file this
            # session had pushed to the phone. Starting again fixes it.
            session._retried = True
            session._process = None
            session._tail.clear()
            session.state = "starting"
            GLib.timeout_add(700, self._relaunch, session)
        else:
            self._fail(session, describe_failure(tail, status, session.kind), status)

    def _relaunch(self, session: Session) -> bool:
        self._launch(session)
        return GLib.SOURCE_REMOVE

    def _fail(self, session: Session, message: str, status: int | None = None) -> None:
        fallback = session._fallback
        self._finalize(session, status)
        if fallback is not None:
            fallback()
        else:
            self.emit("session-failed", session, message)

    def _finalize(self, session: Session, status: int | None) -> None:
        if session.state == "exited":
            return
        session.state = "exited"
        session.exit_status = status
        session._fallback = None
        session._on_ready = None
        if session in self.sessions:
            self.sessions.remove(session)
        session.emit("changed")
        self.emit("session-removed", session)

    @staticmethod
    def _wait_gone(sessions: Sequence[Session], timeout: float) -> None:
        # GLib reaps children in its own worker thread, so the identifier is
        # cleared without iterating the main loop.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if all(s._process is None or s._process.get_identifier() is None for s in sessions):
                return
            time.sleep(0.02)
