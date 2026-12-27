"""Device page: phone details, quick actions and wireless connection."""

from __future__ import annotations

from collections.abc import Callable

from gi.repository import Adw, Gtk

from ..context import WIFI_ADB_PORT, AppContext
from ..services import integrations
from ..services.adb import Battery, DeviceInfo, Storage, format_target
from ..services.files import human_size
from .widgets import ValueRow, button, compact_status, entry_row, group, icon_button, note, parse_port, row, scroller

_STEPS = (
    ("Enable Developer options", "Settings > About phone: tap Build number 7 times."),
    ("Turn on USB debugging", "Settings > System > Developer options."),
    ("Connect a USB data cable", "Accept the debugging prompt on the phone."),
    ("Or go wireless", "Turn on Wireless debugging in Developer options, then pair below."),
)
_DEBUG_NOTE = (
    "Turn off USB debugging and Wireless debugging when you are finished: UPI and banking apps refuse to "
    "run while they are on. GSConnect keeps notifications, SMS, clipboard and file sharing working over "
    "Wi-Fi without them."
)


def describe_battery(battery: Battery | None) -> str:
    if battery is None:
        return ""
    parts = [f"{battery.level}%", battery.status.lower()]
    if battery.plugged:
        parts.append(f"on {battery.plugged}")
    if battery.temperature_c is not None:
        parts.append(f"{battery.temperature_c:.1f} °C")
    return ", ".join(parts)


def describe_storage(storage: Storage | None) -> str:
    if storage is None:
        return ""
    return f"{human_size(storage.used_bytes)} used, {human_size(storage.free_bytes)} free"


def describe_gsconnect(status: integrations.IntegrationStatus) -> str:
    if not status.gsconnect_installed:
        return "Not installed"
    if not status.gsconnect_enabled:
        return "Installed, not enabled"
    connected = [d.name or d.id for d in status.gsconnect_devices if d.connected]
    return f"Connected to {', '.join(connected)}" if connected else "Enabled, no phone connected"


class HubPage(Adw.Bin):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self._ctx = ctx
        self._gsconnect_busy = False

        self._empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        self._empty.append(
            compact_status("phone-symbolic", "No phone connected", "Set up a cable or wireless connection.")
        )
        steps = group()
        for number, (title, text) in enumerate(_STEPS, 1):
            step = row(title, text)
            label = Gtk.Label(label=str(number))
            label.add_css_class("mono")
            label.add_css_class("dim-label")
            step.add_prefix(label)
            steps.add(step)
        self._empty.append(steps)
        self._gsconnect = row("GSConnect", "Checking")
        self._gsconnect.set_activatable(True)
        self._gsconnect.connect("activated", lambda _row: ctx.navigate("clipboard"))
        self._gsconnect.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        gs_group = group()
        gs_group.add(self._gsconnect)

        self._quick = self._build_quick_actions()
        self._details = self._build_details()
        self._wireless = WirelessGroup(ctx)
        self._gs_group = gs_group
        self.set_child(
            scroller(
                self._empty, self._quick, self._details, self._wireless.widget, gs_group, note(_DEBUG_NOTE)
            )
        )
        for name in ("devices-changed", "active-changed", "info-changed", "scrcpy-changed", "clipboard-changed"):
            ctx.connect(name, self._update)
        self.connect("map", lambda *_args: self._check_gsconnect())
        self._update()

    # -- construction ------------------------------------------------------

    def _build_quick_actions(self) -> Gtk.Widget:
        ctx = self._ctx
        actions = (
            ("Mirror screen", "video-display-symbolic", ctx.start_mirror, True),
            ("Desktop mode", "view-dual-symbolic", ctx.start_desktop, True),
            ("Mirror, screen off", "weather-clear-night-symbolic",
             lambda: ctx.start_mirror(turn_screen_off=True), True),
            ("Webcam", "camera-web-symbolic", lambda: ctx.navigate("webcam"), False),
            ("Send clipboard", "edit-paste-symbolic", ctx.push_clipboard, True),
            ("Browse files", "folder-symbolic", lambda: ctx.navigate("files"), False),
        )
        flow = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            homogeneous=True,
            min_children_per_line=2,
            max_children_per_line=3,
            row_spacing=12,
            column_spacing=12,
        )
        self._session_buttons: list[Gtk.Button] = []
        for label, icon, action, needs_scrcpy in actions:
            item = button(label, action, icon=icon, css=("quick-action",))
            item.set_valign(Gtk.Align.FILL)
            flow.append(item)
            item.get_parent().set_focusable(False)
            if needs_scrcpy:
                self._session_buttons.append(item)
            if label == "Send clipboard":
                self._clipboard_button = item
        result = group("Quick actions")
        result.add(flow)
        return result

    def _build_details(self) -> Adw.PreferencesGroup:
        result = group("Phone")
        result.set_header_suffix(icon_button("view-refresh-symbolic", "Refresh", self._ctx.refresh_info))
        self._error_row = row("Details could not be read", icon="dialog-warning-symbolic")
        result.add(self._error_row)
        self._rows: dict[str, ValueRow] = {}
        for key, title in (
            ("model", "Model"),
            ("android", "Android version"),
            ("screen", "Screen"),
            ("battery", "Battery"),
            ("ip", "Wi-Fi address"),
            ("storage", "Storage"),
            ("connection", "Connection"),
            ("serial", "Serial"),
        ):
            self._rows[key] = ValueRow(title)
            result.add(self._rows[key])
        return result

    # -- state -------------------------------------------------------------

    def _update(self, *_args: object) -> None:
        ctx = self._ctx
        device = ctx.active
        connected = device is not None
        self._empty.set_visible(not connected)
        self._gs_group.set_visible(not connected)
        self._quick.set_visible(connected)
        self._details.set_visible(connected)
        for item in self._session_buttons:
            item.set_sensitive(ctx.can_start)
        self._clipboard_button.set_sensitive(ctx.can_start and not ctx.clipboard_busy)
        if not connected:
            return
        info = ctx.info
        self._error_row.set_visible(bool(ctx.info_error))
        self._error_row.set_subtitle(ctx.info_error)
        values = self._describe(info) if info is not None else {}
        values["connection"] = "USB" if device.transport == "USB" else "Wi-Fi"
        values["serial"] = device.serial
        for key, item in self._rows.items():
            item.set_value(values.get(key, ""))

    @staticmethod
    def _describe(info: DeviceInfo) -> dict[str, str]:
        maker = info.manufacturer.capitalize()
        return {
            "model": info.model if info.model.lower().startswith(maker.lower()) else f"{maker} {info.model}",
            "android": f"{info.android_release} (SDK {info.sdk})" if info.android_release else "",
            "screen": f"{info.width}x{info.height}, {info.density} dpi" if info.width else "",
            "battery": describe_battery(info.battery),
            "ip": info.wifi_ip or "Not on Wi-Fi",
            "storage": describe_storage(info.storage),
        }

    def _check_gsconnect(self) -> None:
        if self._gsconnect_busy:
            return
        self._gsconnect_busy = True

        def done(status: integrations.IntegrationStatus, _error: Exception | None) -> None:
            self._gsconnect_busy = False
            self._gsconnect.set_subtitle(describe_gsconnect(status))

        integrations.query(done)


class WirelessGroup:
    """Switching to Wi-Fi, connecting to an address and pairing."""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._busy = False
        self.widget = group("Wireless")

        self._switch = row("Switch to Wi-Fi", f"Uses the USB connection to start wireless adb on port {WIFI_ADB_PORT}.")
        self._switch_button = button("Switch", self._on_switch)
        self._switch.add_suffix(self._switch_button)
        self.widget.add(self._switch)

        digits = Gtk.InputPurpose.DIGITS
        self._connect = Adw.ExpanderRow(use_markup=False)
        self._connect.set_title("Connect to an address")
        self._connect.set_subtitle("For a phone that is already paired or switched to Wi-Fi.")
        self._host = entry_row("Phone IP address or host name", ctx.config.wireless_host)
        self._port = entry_row("Port", str(ctx.config.wireless_port), digits)
        self._connect_button = Adw.ButtonRow(title="Connect")
        self._connect_button.connect("activated", lambda _row: self._on_connect())
        for child in (self._host, self._port, self._connect_button):
            self._connect.add_row(child)
        self.widget.add(self._connect)

        self._pair = Adw.ExpanderRow(use_markup=False)
        self._pair.set_title("Pair with a code")
        self._pair.set_subtitle("On the phone: Wireless debugging > Pair device with pairing code.")
        self._pair_host = entry_row("Phone IP address", ctx.config.wireless_host)
        self._pair_port = entry_row("Pairing port", "", digits)
        self._code = entry_row("6-digit pairing code", "", digits)
        self._pair_connect_port = entry_row("Connection port, from the main Wireless debugging screen", "", digits)
        self._pair_button = Adw.ButtonRow(title="Pair and connect")
        self._pair_button.connect("activated", lambda _row: self._on_pair())
        for child in (self._pair_host, self._pair_port, self._code, self._pair_connect_port, self._pair_button):
            self._pair.add_row(child)
        self.widget.add(self._pair)

        for name in ("devices-changed", "active-changed"):
            ctx.connect(name, self._update)
        ctx.connect("config-changed", self._on_config)
        self._update()

    def _on_config(self, _ctx: AppContext, key: str) -> None:
        if key == "wireless_host":
            self._host.set_text(self._ctx.config.wireless_host)
        elif key == "wireless_port":
            self._port.set_text(str(self._ctx.config.wireless_port))

    def _update(self, *_args: object) -> None:
        device = self._ctx.active
        self._switch.set_visible(device is not None and device.transport == "USB")
        self._switch_button.set_sensitive(not self._busy)
        for item in (self._connect_button, self._pair_button):
            item.set_sensitive(self._ctx.adb.available and not self._busy)

    def _begin(self, item: Gtk.Button | Adw.ButtonRow, text: str) -> Callable[..., None]:
        """Show progress on the pressed button; the returned function restores it."""
        self._busy = True
        is_row = isinstance(item, Adw.ButtonRow)
        original = item.get_title() if is_row else item.get_label()
        setter = item.set_title if is_row else item.set_label
        setter(text)
        self._update()

        def finish(_ok: bool = True) -> None:
            self._busy = False
            setter(original)
            self._update()

        return finish

    @staticmethod
    def _check_address(host: Adw.EntryRow, port: Adw.EntryRow) -> tuple[str, int] | None:
        address = host.get_text().strip()
        number = parse_port(port.get_text())
        if number is None:
            port.add_css_class("error")
        try:
            format_target(address, number or 1)
        except ValueError:
            host.add_css_class("error")
            return None
        return (address, number) if number is not None else None

    def _on_switch(self) -> None:
        self._ctx.switch_to_wifi(self._begin(self._switch_button, "Switching…"))

    def _on_connect(self) -> None:
        target = self._check_address(self._host, self._port)
        if target is not None:
            self._ctx.connect_wireless(*target, self._begin(self._connect_button, "Connecting…"))

    def _on_pair(self) -> None:
        target = self._check_address(self._pair_host, self._pair_port)
        code = self._code.get_text().strip()
        valid_code = len(code) == 6 and code.isascii() and code.isdigit()
        if not valid_code:
            self._code.add_css_class("error")
        connect_port = parse_port(self._pair_connect_port.get_text())
        if connect_port is None:
            self._pair_connect_port.add_css_class("error")
        if target is None or not valid_code or connect_port is None:
            return
        host, port = target
        finish = self._begin(self._pair_button, "Pairing…")

        def paired(_result: object, error: Exception | None) -> None:
            if error is not None:
                self._ctx.problem("Could not pair", error)
                finish()
                return
            self._code.set_text("")
            self._pair_port.set_text("")
            self._ctx.connect_wireless(host, connect_port, finish)

        self._ctx.adb.pair(host, port, code, paired)
