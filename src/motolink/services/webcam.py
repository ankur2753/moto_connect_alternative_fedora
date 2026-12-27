"""v4l2loopback detection and loading, used to expose the phone as a webcam.

Only devices below /sys/devices/virtual/video4linux are considered. Physical
webcams live below their USB or PCI device and are never reported.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

Callback = Callable[[Any, "Exception | None"], None]

MODPROBE_ARGV = ["modprobe", "v4l2loopback", "exclusive_caps=1", "card_label=MotoLink Camera"]
# pkexec must not look the program up in the user's PATH.
_MODPROBE_PATHS = ("/usr/sbin/modprobe", "/sbin/modprobe")

INSTALL_HINT = (
    "The v4l2loopback kernel module is not installed. Enable the RPM Fusion Free "
    "repository, then run: sudo dnf install akmod-v4l2loopback v4l2loopback"
)


class WebcamError(Exception):
    def __init__(self, message: str, stderr_tail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.stderr_tail = stderr_tail


@dataclass(frozen=True)
class LoopbackDevice:
    path: str
    name: str
    writable: bool


@dataclass(frozen=True)
class WebcamStatus:
    module_loaded: bool
    module_installed: bool
    devices: list[LoopbackDevice] = field(default_factory=list)
    in_video_group_needed: bool = False
    hint: str = ""

    @property
    def ready(self) -> bool:
        return any(device.writable for device in self.devices)


def is_module_loaded(sysfs_root: str | Path = "/sys") -> bool:
    return (Path(sysfs_root) / "module/v4l2loopback").is_dir()


def find_loopback_devices(
    sysfs_root: str | Path = "/sys", dev_root: str | Path = "/dev"
) -> list[LoopbackDevice]:
    """List virtual video devices. ``path`` always uses the real /dev prefix."""
    devices: list[tuple[int, LoopbackDevice]] = []
    for entry in (Path(sysfs_root) / "devices/virtual/video4linux").glob("video*"):
        match = re.fullmatch(r"video(\d+)", entry.name, re.ASCII)
        if match is None:
            continue
        try:
            name = (entry / "name").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue  # removed while we were looking
        writable = os.access(Path(dev_root) / entry.name, os.W_OK)
        devices.append(
            (int(match.group(1)), LoopbackDevice(f"/dev/{entry.name}", name, writable))
        )
    return [device for _number, device in sorted(devices, key=lambda item: item[0])]


def build_status(
    module_loaded: bool, module_installed: bool, devices: list[LoopbackDevice]
) -> WebcamStatus:
    group_needed = bool(devices) and not any(device.writable for device in devices)
    writable = next((device for device in devices if device.writable), None)
    if writable is not None:
        hint = f"Ready. Choose “{writable.name}” as the camera in your video app."
    elif group_needed:
        hint = (
            f"{devices[0].path} exists but your user cannot write to it. Run: "
            "sudo usermod -aG video $USER, then log out and back in."
        )
    elif module_loaded:
        hint = (
            "v4l2loopback is loaded but has no video device. Close programs using it, run: "
            f"sudo modprobe -r v4l2loopback, then: {modprobe_command_text()}"
        )
    elif module_installed:
        hint = f"The virtual webcam is not loaded. Load it here or run: {modprobe_command_text()}"
    else:
        hint = INSTALL_HINT
    return WebcamStatus(
        module_loaded, module_loaded or module_installed, devices, group_needed, hint
    )


def _module_available() -> bool:
    for modinfo in ("/usr/sbin/modinfo", "/usr/bin/modinfo", "/sbin/modinfo"):
        if os.path.exists(modinfo):
            try:
                return (
                    subprocess.run(
                        [modinfo, "v4l2loopback"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    ).returncode
                    == 0
                )
            except (OSError, subprocess.TimeoutExpired):
                return False
    return False


def read_status(sysfs_root: str | Path = "/sys", dev_root: str | Path = "/dev") -> WebcamStatus:
    """Blocking version of ``status``."""
    loaded = is_module_loaded(sysfs_root)
    devices = find_loopback_devices(sysfs_root, dev_root) if loaded else []
    return build_status(loaded, loaded or _module_available(), devices)


def _in_thread(work: Callable[[], Any], callback: Callback) -> None:
    def run() -> None:
        result: Any = None
        error: Exception | None = None
        try:
            result = work()
        except Exception as caught:  # the callback must run whatever happens
            error = caught

        def deliver() -> bool:
            callback(result, error)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(deliver)

    threading.Thread(target=run, name="motolink-webcam", daemon=True).start()


def status(callback: Callback) -> None:
    """Report a WebcamStatus on the main loop."""
    _in_thread(read_status, callback)


def modprobe_command_text() -> str:
    """The load command for a terminal, with the label quoted for the shell.

    modprobe joins its arguments into one string that the kernel splits again
    at spaces, but it quotes values containing spaces itself, so shell quoting
    is all that is needed.
    """
    return "sudo " + shlex.join(MODPROBE_ARGV)


def load_module_pkexec(callback: Callback) -> None:
    """Load the module as root. Confirm with the user before calling this.

    Shows the system password dialog. The result is the new WebcamStatus.
    """

    def work() -> WebcamStatus:
        modprobe = next((path for path in _MODPROBE_PATHS if os.path.exists(path)), None)
        if modprobe is None:
            raise WebcamError("modprobe was not found on this computer.")
        try:
            done = subprocess.run(
                ["pkexec", modprobe, *MODPROBE_ARGV[1:]],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
            )
        except OSError as error:
            raise WebcamError(f"Could not run pkexec: {error.strerror}.") from error
        output = done.stdout.decode("utf-8", "replace").strip()
        if done.returncode in (126, 127) and "modprobe:" not in output:
            raise WebcamError("Administrator permission was not granted.", output)
        if done.returncode != 0:
            raise WebcamError("The v4l2loopback module could not be loaded.", output)
        return read_status()

    _in_thread(work, callback)
