"""Persistent user settings stored as JSON."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields


def _config_home() -> str:
    base = os.environ.get("XDG_CONFIG_HOME", "")
    return base if os.path.isabs(base) else os.path.expanduser("~/.config")


CONFIG_PATH = os.path.join(_config_home(), "motolink", "config.json")


def _default_download_dir() -> str:
    return os.path.expanduser("~/Downloads/MotoLink")


@dataclass
class Config:
    resolution_cap: int = 0
    max_fps: int = 60
    video_bitrate: str = "8M"
    video_codec: str = "h264"
    audio: bool = True
    stay_awake: bool = True
    turn_screen_off: bool = False
    clipboard_autosync: bool = True
    download_dir: str = field(default_factory=_default_download_dir)
    wireless_host: str = ""
    wireless_port: int = 5555
    vd_width: int = 1920
    vd_height: int = 1080
    vd_dpi: int = 240
    cam_facing: str = "back"
    cam_size: str = "1920x1080"
    cam_fps: int = 30
    cam_orientation: int = 0
    v4l2_device: str = ""
    scrcpy_path: str = ""


def _one_of(*choices: object) -> Callable[[object], bool]:
    return lambda value: value in choices


def _between(low: int, high: int) -> Callable[[object], bool]:
    return lambda value: low <= value <= high


def _matches(pattern: str) -> Callable[[object], bool]:
    return lambda value: re.fullmatch(pattern, value) is not None


_VALIDATORS: dict[str, Callable[[object], bool]] = {
    "resolution_cap": _one_of(0, 720, 1080),
    "max_fps": _one_of(30, 60),
    "video_bitrate": _matches(r"[0-9]+[KM]"),
    "video_codec": _one_of("h264", "h265"),
    "download_dir": lambda value: bool(value) and "\0" not in value,
    "wireless_host": _matches(r"|[A-Za-z0-9_\[][A-Za-z0-9_.:%\-\]]*|:[0-9A-Fa-f:.]+"),
    "wireless_port": _between(1, 65535),
    "vd_width": _between(100, 7680),
    "vd_height": _between(100, 7680),
    "vd_dpi": _between(40, 1000),
    "cam_facing": _one_of("front", "back"),
    "cam_size": _matches(r"[1-9][0-9]*x[1-9][0-9]*"),
    "cam_fps": _one_of(30, 60),
    "cam_orientation": _one_of(0, 90, 180, 270),
}


def load(path: str | os.PathLike[str] = CONFIG_PATH) -> Config:
    """Read the settings; never raises for a missing, unreadable or corrupt file."""
    path = os.fspath(path)
    config = Config()
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return config
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("top level is not an object")
    except (ValueError, RecursionError):
        try:
            os.replace(path, path + ".bad")
        except OSError:
            pass
        return config
    for item in fields(Config):
        if item.name not in data:
            continue
        value = data[item.name]
        if type(value) is not type(getattr(config, item.name)):
            continue
        validator = _VALIDATORS.get(item.name)
        if validator is not None and not validator(value):
            continue
        if item.name == "download_dir":
            value = os.path.expanduser(value)
        setattr(config, item.name, value)
    return config


def save(cfg: Config, path: str | os.PathLike[str] = CONFIG_PATH) -> None:
    """Atomically write the settings with mode 0600; raises OSError on failure."""
    path = os.path.abspath(os.fspath(path))
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(asdict(cfg), handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise
