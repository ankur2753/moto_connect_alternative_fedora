"""adb wrapper: pure output parsers, asynchronous commands and a device poller.

Parsers raise ValueError (parse_battery, parse_df) or return an empty value
((0, 0), 0, "", []) when the expected information is missing.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass

from gi.repository import Gio, GLib, GObject

from . import proc
from .proc import Callback, CommandError

PACKAGE_RE = re.compile(r"[A-Za-z0-9_.]+")
_HOST_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*|[0-9A-Fa-f:][0-9A-Fa-f:.]*(%[A-Za-z0-9_.\-]+)?")
_CODE_RE = re.compile(r"[0-9]{6}")
_DEVICE_RE = re.compile(
    r"^(?P<serial>.+?)\s+(?P<state>no permissions|device|offline|unauthorized|authorizing|connecting|"
    r"bootloader|recovery|rescue|sideload|host|unknown)\b(?P<rest>.*)$"
)
_WIFI_SERIAL_RE = re.compile(r"(\[[0-9A-Fa-f:.%\w]+\]|[^\s:\[\]]+):\d+")
_ACTIVITY_RE = re.compile(r"^\s*([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)\s*$")
_BATTERY_STATUS = {1: "Unknown", 2: "Charging", 3: "Discharging", 4: "Not charging", 5: "Full"}
_SEPARATOR = "__MOTOLINK_SEP__"
_LABEL_NOISE = frozenset(
    "com org net in io co de uk www android apps app google motorola mobile client free main "
    "activity application launcher thirdpartyclient".split()
)


@dataclass
class Device:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    transport_id: str = ""
    transport: str = "USB"

    @property
    def ready(self) -> bool:
        return self.state == "device"

    def state_hint(self) -> str:
        if self.ready:
            return ""
        if self.state == "unauthorized":
            return 'Unlock the phone and accept the "Allow USB debugging" prompt.'
        if self.state == "offline":
            return "Replug the USB cable, or turn USB debugging off and on again on the phone."
        if self.state == "no permissions":
            return "Add an Android udev rule for this phone, then replug it and run `adb kill-server`."
        if self.state in ("authorizing", "connecting"):
            return "Wait a moment while the connection is established, and check the phone for a prompt."
        return f'The phone reports "{self.state}"; restart it into Android and replug the cable.'


@dataclass
class Battery:
    level: int
    status: str
    plugged: str
    temperature_c: float | None


@dataclass
class Storage:
    total_bytes: int
    used_bytes: int
    free_bytes: int


@dataclass
class DeviceInfo:
    serial: str
    model: str
    manufacturer: str
    android_release: str
    sdk: int
    width: int
    height: int
    density: int
    battery: Battery | None
    wifi_ip: str
    storage: Storage | None


@dataclass
class AppEntry:
    package: str
    activity: str = ""
    label: str = ""

    def __post_init__(self) -> None:
        if not self.label:
            self.label = guess_label(self.package)


def guess_label(package: str) -> str:
    """A readable name derived from the package, as real labels are costly to get over adb."""
    segments = [s for s in package.split(".") if s]
    useful = [s for s in segments if s.lower() not in _LABEL_NOISE] or segments[-1:]
    words: list[str] = []
    for segment in useful[-2:]:
        for word in re.sub(r"(?<=[a-z])(?=[A-Z])", " ", segment).replace("_", " ").split():
            word = word[0].upper() + word[1:]
            if word.lower() not in (w.lower() for w in words):
                words.append(word)
    return " ".join(words) or package


def parse_devices(text: str) -> list[Device]:
    devices: list[Device] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("*", "List of devices", "adb server")):
            continue
        match = _DEVICE_RE.match(line)
        if match:
            serial, state, rest = match["serial"], match["state"], match["rest"]
        else:
            parts = line.split(None, 2)
            if len(parts) < 2:
                continue
            serial, state, rest = parts[0], parts[1], parts[2] if len(parts) > 2 else ""
        fields = dict(re.findall(r"\b(product|model|device|transport_id|usb):(\S+)", rest))
        wifi = "._adb-tls-connect._tcp" in serial or bool(_WIFI_SERIAL_RE.fullmatch(serial))
        devices.append(
            Device(
                serial=serial,
                state=state,
                model=fields.get("model", "").replace("_", " "),
                product=fields.get("product", ""),
                transport_id=fields.get("transport_id", ""),
                transport="WIFI" if wifi else "USB",
            )
        )
    return devices


def parse_battery(text: str) -> Battery:
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition(":")
        if sep:
            values.setdefault(key, value.strip())
    try:
        level = int(values["level"])
    except (KeyError, ValueError):
        raise ValueError("no battery level in dumpsys output") from None

    def _number(key: str) -> int | None:
        try:
            return int(values[key])
        except (KeyError, ValueError):
            return None

    scale = _number("scale")
    if scale and scale != 100:
        level = round(level * 100 / scale)
    plugged = next(
        (name for name in ("AC", "USB", "Wireless", "Dock") if values.get(f"{name} powered") == "true"), ""
    )
    temperature = _number("temperature")
    return Battery(
        level=level,
        status=_BATTERY_STATUS.get(_number("status") or 1, "Unknown"),
        plugged=plugged,
        temperature_c=None if temperature is None else temperature / 10,
    )


def parse_wm_size(text: str) -> tuple[int, int]:
    sizes = {kind: (int(w), int(h)) for kind, w, h in re.findall(r"(Physical|Override) size:\s*(\d+)x(\d+)", text)}
    return sizes.get("Override") or sizes.get("Physical") or (0, 0)


def parse_wm_density(text: str) -> int:
    values = dict(re.findall(r"(Physical|Override) density:\s*(\d+)", text))
    return int(values.get("Override") or values.get("Physical") or 0)


def parse_wlan_ip(text: str) -> str:
    match = re.search(r"^\s*inet\s+(\d{1,3}(?:\.\d{1,3}){3})(?=[/\s]|$)", text, re.MULTILINE)
    return match[1] if match else ""


def parse_df(text: str) -> Storage:
    match = re.search(r"^.*?\s(\d+)\s+(\d+)\s+(\d+)\s+\d+%", text, re.MULTILINE)
    if not match:
        raise ValueError("unrecognised df output")
    total, used, free = (int(v) * 1024 for v in match.groups())
    return Storage(total, used, free)


def unique_sorted_apps(entries: list[AppEntry]) -> list[AppEntry]:
    seen: dict[str, AppEntry] = {}
    for entry in entries:
        seen.setdefault(entry.package, entry)
    return sorted(seen.values(), key=lambda e: (e.label.casefold(), e.package))


def relabel(apps: list[AppEntry], labels: dict[str, str]) -> list[AppEntry]:
    """The same apps with real names where known, sorted by those names."""
    return unique_sorted_apps(
        [AppEntry(app.package, app.activity, labels.get(app.package) or app.label) for app in apps]
    )


def parse_launcher_activities(text: str) -> list[AppEntry]:
    """One entry per activity, in output order; a package may appear more than once."""
    matches = (_ACTIVITY_RE.match(line) for line in text.splitlines())
    return [AppEntry(m[1], m[2]) for m in matches if m]


def parse_packages(text: str) -> list[AppEntry]:
    return unique_sorted_apps([AppEntry(name) for name in re.findall(r"^package:([A-Za-z0-9_.]+)\s*$", text, re.MULTILINE)])


def format_target(host: str, port: int) -> str:
    """Validate host and port and join them; raises ValueError."""
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if not _HOST_RE.fullmatch(bare):
        raise ValueError(f"Invalid host name or address: {host!r}")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError(f"Invalid port: {port!r} (expected 1-65535)")
    return f"[{bare}]:{port}" if ":" in bare else f"{bare}:{port}"


class Adb:
    def __init__(self, adb_path: str | None = None) -> None:
        self.path: str | None = adb_path or proc.which("adb")
        self.available: bool = self.path is not None

    def argv(self, *args: str, serial: str | None = None) -> list[str]:
        prefix = [self.path or "adb"]
        if serial is not None:
            prefix += ["-s", serial]
        return prefix + list(args)

    def _run(
        self,
        argv: list[str],
        callback: Callback,
        *,
        timeout: float = 15.0,
        stdin_text: str | None = None,
        cancellable: Gio.Cancellable | None = None,
    ) -> None:
        if not self.available:
            error = CommandError("adb is not installed (sudo dnf install android-tools)", argv)
            proc.deliver(callback, None, error)
            return
        proc.run_async(argv, callback, timeout=timeout, stdin_text=stdin_text, cancellable=cancellable)

    def _parsed(
        self,
        argv: list[str],
        parser: Callable[[str], object],
        callback: Callback,
        cancellable: Gio.Cancellable | None = None,
    ) -> None:
        def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
            if error is not None:
                callback(None, error)
                return
            try:
                value = parser(result[0])
            except ValueError as exc:
                callback(None, CommandError(str(exc), argv, 0, result[1]))
                return
            callback(value, None)

        self._run(argv, _done, cancellable=cancellable)

    def shell(
        self,
        serial: str,
        args: list[str],
        callback: Callback,
        timeout: float = 15,
        cancellable: Gio.Cancellable | None = None,
    ) -> None:
        """Run `adb -s serial shell args...`; the result is (stdout, stderr).

        adb joins args with spaces into one string that the phone's shell parses.
        The caller MUST apply shlex.quote to every path, filename, package name or
        other non-constant value before passing it in.
        """
        self._run(self.argv("shell", *args, serial=serial), callback, timeout=timeout, cancellable=cancellable)

    def devices(self, callback: Callback, cancellable: Gio.Cancellable | None = None) -> None:
        self._parsed(self.argv("devices", "-l"), parse_devices, callback, cancellable)

    def battery(self, serial: str, callback: Callback, cancellable: Gio.Cancellable | None = None) -> None:
        self._parsed(self.argv("shell", "dumpsys", "battery", serial=serial), parse_battery, callback, cancellable)

    def device_info(self, serial: str, callback: Callback, cancellable: Gio.Cancellable | None = None) -> None:
        commands = (
            "getprop ro.product.model",
            "getprop ro.product.manufacturer",
            "getprop ro.build.version.release",
            "getprop ro.build.version.sdk",
            "wm size",
            "wm density",
            "dumpsys battery",
            "ip -f inet addr show wlan0",
            "df -k /sdcard",
        )
        script = f"; echo {_SEPARATOR}; ".join(commands) + f"; echo {_SEPARATOR}"

        def _optional(parser: Callable[[str], object], text: str) -> object:
            try:
                return parser(text)
            except ValueError:
                return None

        def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
            if error is not None:
                callback(None, error)
                return
            parts = result[0].split(_SEPARATOR)
            parts += [""] * (len(commands) - len(parts))
            model, maker, release, sdk, size, density, battery, ip, df = parts[: len(commands)]
            width, height = parse_wm_size(size)
            callback(
                DeviceInfo(
                    serial=serial,
                    model=model.strip(),
                    manufacturer=maker.strip(),
                    android_release=release.strip(),
                    sdk=int(sdk.strip()) if sdk.strip().isdigit() else 0,
                    width=width,
                    height=height,
                    density=parse_wm_density(density),
                    battery=_optional(parse_battery, battery),
                    wifi_ip=parse_wlan_ip(ip),
                    storage=_optional(parse_df, df),
                ),
                None,
            )

        self.shell(serial, [script], _done, timeout=20, cancellable=cancellable)

    def launchable_apps(self, serial: str, callback: Callback, cancellable: Gio.Cancellable | None = None) -> None:
        def _fallback(result: tuple[str, str] | None, error: Exception | None) -> None:
            if error is not None:
                callback(None, error)
            else:
                callback(parse_packages(result[0]), None)

        def _query(result: tuple[str, str] | None, error: Exception | None) -> None:
            apps = parse_launcher_activities(result[0]) if error is None else []
            if apps:
                callback(unique_sorted_apps(apps), None)
            elif isinstance(error, CommandError) and error.cancelled:
                callback(None, error)
            else:
                self.shell(serial, ["pm", "list", "packages", "-3"], _fallback, cancellable=cancellable)

        query = "cmd package query-activities --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER"
        self.shell(serial, query.split(), _query, cancellable=cancellable)

    def start_app(
        self, serial: str, package: str, callback: Callback, cancellable: Gio.Cancellable | None = None
    ) -> None:
        if not PACKAGE_RE.fullmatch(package):
            proc.deliver(callback, None, CommandError(f"Invalid package name: {package!r}"))
            return
        args = ["monkey", "-p", shlex.quote(package), "-c", "android.intent.category.LAUNCHER", "1"]

        def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
            if error is None and "monkey aborted" not in "".join(result):
                callback(result, None)
                return
            status = error.status if isinstance(error, CommandError) else 0
            stderr = error.stderr if isinstance(error, CommandError) else "".join(result)
            if "No activities found" in stderr:
                error = CommandError(f"{package} cannot be launched", self.argv("shell", *args), status, stderr)
            elif error is None:
                error = CommandError(f"Could not start {package}", self.argv("shell", *args), status, stderr)
            callback(None, error)

        self.shell(serial, args, _done, cancellable=cancellable)

    def tcpip(self, serial: str, port: int, callback: Callback, cancellable: Gio.Cancellable | None = None) -> None:
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            proc.deliver(callback, None, CommandError(f"Invalid port: {port!r} (expected 1-65535)"))
            return
        self._run(self.argv("tcpip", str(port), serial=serial), callback, cancellable=cancellable)

    def _network(
        self,
        argv: list[str],
        target: str,
        callback: Callback,
        stdin_text: str | None,
        cancellable: Gio.Cancellable | None,
    ) -> None:
        """Run connect/pair, which may exit 0 even when they failed."""

        def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
            if error is None:
                output = "\n".join(part.strip() for part in result if part.strip())
                if re.search(r"failed|cannot|unable", output.replace(target, ""), re.IGNORECASE):
                    error = CommandError(proc.error_summary(argv, 0, output, ""), argv, 0, output)
                    result = None
            callback(result, error)

        self._run(argv, _done, timeout=30, stdin_text=stdin_text, cancellable=cancellable)

    def connect(
        self, host: str, port: int, callback: Callback, cancellable: Gio.Cancellable | None = None
    ) -> None:
        try:
            target = format_target(host, port)
        except ValueError as exc:
            proc.deliver(callback, None, CommandError(str(exc)))
            return
        self._network(self.argv("connect", target), target, callback, None, cancellable)

    def pair(
        self, host: str, port: int, code: str, callback: Callback, cancellable: Gio.Cancellable | None = None
    ) -> None:
        try:
            target = format_target(host, port)
            if not _CODE_RE.fullmatch(code):
                raise ValueError("The pairing code must be exactly 6 digits")
        except ValueError as exc:
            proc.deliver(callback, None, CommandError(str(exc)))
            return
        self._network(self.argv("pair", target), target, callback, code + "\n", cancellable)

    def disconnect(
        self, target: str | None, callback: Callback, cancellable: Gio.Cancellable | None = None
    ) -> None:
        if target is not None and (not target or target.startswith("-")):
            proc.deliver(callback, None, CommandError(f"Invalid disconnect target: {target!r}"))
            return
        args = ["disconnect"] if target is None else ["disconnect", target]
        self._run(self.argv(*args), callback, cancellable=cancellable)


class DevicePoller(GObject.Object):
    """Polls `adb devices -l`. `devices` starts empty; a failed poll counts as no devices."""

    __gsignals__ = {"devices-changed": (GObject.SignalFlags.RUN_FIRST, None, ())}
    INTERVAL_SECONDS = 3

    def __init__(self, adb: Adb | None = None) -> None:
        super().__init__()
        self.adb = adb or Adb()
        self.devices: list[Device] = []
        self.last_error: Exception | None = None
        self._timer = 0
        self._busy = False
        self._again = False
        self._cancellable: Gio.Cancellable | None = None

    def start(self) -> None:
        if self._timer:
            return
        self._timer = GLib.timeout_add_seconds(self.INTERVAL_SECONDS, self._tick)
        self.refresh_now()

    def stop(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if self._cancellable is not None:
            self._cancellable.cancel()
            self._cancellable = None
        self._busy = False
        self._again = False

    def refresh_now(self) -> None:
        if self._busy:
            self._again = True
        else:
            self._poll()

    def _tick(self) -> bool:
        if not self._busy:
            self._poll()
        return GLib.SOURCE_CONTINUE

    def _poll(self) -> None:
        self._busy = True
        cancellable = self._cancellable = Gio.Cancellable()

        def _done(result: list[Device] | None, error: Exception | None) -> None:
            if cancellable is not self._cancellable:
                return
            self._busy = False
            self.last_error = error
            devices = result or []
            if devices != self.devices:
                self.devices = devices
                self.emit("devices-changed")
            if self._again and not self._busy and cancellable is self._cancellable:
                self._again = False
                self._poll()

        self.adb.devices(_done, cancellable)
