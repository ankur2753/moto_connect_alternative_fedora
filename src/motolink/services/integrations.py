"""Detection of GSConnect / KDE Connect."""

from __future__ import annotations

from dataclasses import dataclass, field

from gi.repository import Gio, GLib

from . import proc
from .proc import Callback

GSCONNECT_UUID = "gsconnect@andyholmes.github.io"
_BUS_NAME = "org.gnome.Shell.Extensions.GSConnect"
_OBJECT_PATH = "/org/gnome/Shell/Extensions/GSConnect"
_DEVICE_INTERFACE = "org.gnome.Shell.Extensions.GSConnect.Device"


@dataclass
class GSConnectDevice:
    id: str
    name: str
    connected: bool
    paired: bool


@dataclass
class IntegrationStatus:
    gsconnect_installed: bool = False
    gsconnect_enabled: bool = False
    gsconnect_devices: list[GSConnectDevice] = field(default_factory=list)
    kdeconnect_cli: bool = False


def _parse_devices(objects: dict) -> list[GSConnectDevice]:
    devices = []
    for path, interfaces in objects.items():
        properties = interfaces.get(_DEVICE_INTERFACE)
        if properties is None:
            continue
        identifier = properties.get("Id") or path.rsplit("/", 1)[-1]
        devices.append(
            GSConnectDevice(
                id=identifier,
                name=properties.get("Name", ""),
                connected=bool(properties.get("Connected", False)),
                paired=bool(properties.get("Paired", False)),
            )
        )
    return sorted(devices, key=lambda d: (d.name.casefold(), d.id))


def _query_bus(callback: Callback) -> None:
    """callback(list of devices, None); every failure yields an empty list."""

    def _called(connection: Gio.DBusConnection, res: Gio.AsyncResult) -> None:
        try:
            devices = _parse_devices(connection.call_finish(res).unpack()[0])
        except (GLib.Error, AttributeError, TypeError, IndexError):
            devices = []
        callback(devices, None)

    def _connected(_source: object, res: Gio.AsyncResult) -> None:
        try:
            connection = Gio.bus_get_finish(res)
        except GLib.Error:
            callback([], None)
            return
        connection.call(
            _BUS_NAME,
            _OBJECT_PATH,
            "org.freedesktop.DBus.ObjectManager",
            "GetManagedObjects",
            None,
            GLib.VariantType.new("(a{oa{sa{sv}}})"),
            Gio.DBusCallFlags.NO_AUTO_START,
            3000,
            None,
            _called,
        )

    Gio.bus_get(Gio.BusType.SESSION, None, _connected)


def query(callback: Callback) -> None:
    """Result is an IntegrationStatus; problems degrade to False / empty values."""
    status = IntegrationStatus(kdeconnect_cli=proc.which("kdeconnect-cli") is not None)

    def _devices(devices: list[GSConnectDevice], _error: Exception | None) -> None:
        status.gsconnect_devices = devices
        callback(status, None)

    def _info(result: tuple[str, str] | None, error: Exception | None) -> None:
        if error is None:
            status.gsconnect_installed = True
            status.gsconnect_enabled = "Enabled: Yes" in result[0]
        _query_bus(_devices)

    tool = proc.which("gnome-extensions") or "gnome-extensions"
    proc.run_async([tool, "info", GSCONNECT_UUID], _info, timeout=5, env={"LC_ALL": "C.UTF-8"})


def open_gsconnect_settings() -> bool:
    """Open the extension preferences; False if that could not be started."""
    tool = proc.which("gnome-extensions")
    if tool is None:
        return False
    flags = Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE
    try:
        process = Gio.Subprocess.new([tool, "prefs", GSCONNECT_UUID], flags)
    except GLib.Error:
        return False
    process.wait_async(None, lambda source, res: source.wait_finish(res))
    return True
