"""Detection of the external tools MotoLink relies on."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from . import proc
from .integrations import GSCONNECT_UUID
from .proc import Callback

_LOADED_MODULE = "/sys/module/v4l2loopback"


@dataclass
class Dep:
    name: str
    path: str | None
    version: str
    required: bool
    hint: str


def _executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _local_scrcpy() -> str:
    """Where install.sh --with-scrcpy puts it."""
    data = os.environ.get("XDG_DATA_HOME", "")
    if not os.path.isabs(data):
        data = os.path.expanduser("~/.local/share")
    return os.path.join(data, "motolink/scrcpy/scrcpy")


def find_scrcpy(configured: str = "") -> str | None:
    if configured:
        expanded = os.path.expanduser(configured)
        if _executable(expanded):
            return expanded
    found = proc.which("scrcpy")
    if found:
        return found
    local = _local_scrcpy()
    return local if _executable(local) else None


def _first(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.MULTILINE)
    return match[1] if match else ""


def check_all(callback: Callback, scrcpy_configured: str = "") -> None:
    """Result is list[Dep] in a fixed order; a missing tool has path None."""
    wl_hint = "sudo dnf install wl-clipboard"
    # name, path, version arguments, version pattern, required, hint
    tools = [
        ("adb", proc.which("adb"), ["version"], r"^Version (\S+)", True, "sudo dnf install android-tools"),
        ("scrcpy", find_scrcpy(scrcpy_configured), ["--version"], r"^scrcpy v?(\S+)", True,
         "./install.sh --with-scrcpy"),
        ("wl-copy", proc.which("wl-copy"), ["--version"], r"^wl-clipboard (\S+)", False, wl_hint),
        ("wl-paste", proc.which("wl-paste"), ["--version"], r"^wl-clipboard (\S+)", False, wl_hint),
        ("ffmpeg", proc.which("ffmpeg"), ["-version"], r"^ffmpeg version (\S+)", False,
         "sudo dnf install ffmpeg-free"),
        ("pkexec", proc.which("pkexec"), ["--version"], r"^pkexec version (\S+)", False,
         "sudo dnf install polkit"),
    ]
    results: dict[str, Dep] = {}
    order = [tool[0] for tool in tools] + ["v4l2loopback", "gsconnect"]

    def _add(dep: Dep) -> None:
        results[dep.name] = dep
        if len(results) == len(order):
            callback([results[name] for name in order], None)

    def _probe(name: str, path: str, args: list[str], pattern: str, required: bool, hint: str) -> None:
        def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
            version = "" if error else _first(pattern, "\n".join(result))
            _add(Dep(name, path, version, required, hint))

        proc.run_async([path, *args], _done, timeout=8, env={"LC_ALL": "C.UTF-8"})

    for name, path, args, pattern, required, hint in tools:
        if path is None:
            _add(Dep(name, None, "", required, hint))
        else:
            _probe(name, path, args, pattern, required, hint)

    _check_v4l2loopback(_add)
    _check_gsconnect(_add)


def _check_v4l2loopback(add) -> None:
    if os.path.isdir(_LOADED_MODULE):
        try:
            with open(os.path.join(_LOADED_MODULE, "version"), encoding="utf-8") as handle:
                version = handle.read().strip()
        except OSError:
            version = ""
        add(Dep("v4l2loopback", _LOADED_MODULE, f"{version} (loaded)".strip(), False, ""))
        return

    def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
        if error is not None:
            hint = "sudo dnf install akmod-v4l2loopback (from RPM Fusion), then reboot"
            add(Dep("v4l2loopback", None, "", False, hint))
            return
        path = _first(r"^filename:\s+(\S+)", result[0])
        version = _first(r"^version:\s+(\S+)", result[0])
        add(Dep("v4l2loopback", path or "v4l2loopback", f"{version} (not loaded)".strip(), False,
                "pkexec modprobe v4l2loopback"))

    proc.run_async([proc.which("modinfo") or "/usr/sbin/modinfo", "v4l2loopback"], _done, timeout=8)


def _check_gsconnect(add) -> None:
    hint = "sudo dnf install gnome-shell-extension-gsconnect, then enable it in Extensions"

    def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
        if error is not None:
            add(Dep("gsconnect", None, "", False, hint))
            return
        path = _first(r"^\s*Path: (.+)$", result[0]) or GSCONNECT_UUID
        version = _first(r"^\s*Version: (\S+)", result[0])
        enabled = "Enabled: Yes" in result[0]
        add(Dep("gsconnect", path, version, False, "" if enabled else f"gnome-extensions enable {GSCONNECT_UUID}"))

    tool = proc.which("gnome-extensions") or "gnome-extensions"
    proc.run_async([tool, "info", GSCONNECT_UUID], _done, timeout=8, env={"LC_ALL": "C.UTF-8"})
