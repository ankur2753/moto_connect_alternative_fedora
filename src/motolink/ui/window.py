"""Main window: navigation, status strip, banner, toasts and file drops."""

from __future__ import annotations

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from .. import APP_ID
from ..context import AppContext
from ..services.adb import Battery
from .clipboard import ClipboardPage
from .files import FilesPage
from .hub import HubPage
from .mirror import MirrorPage
from .settings import SettingsPage
from .webcam import WebcamPage
from .widgets import icon_button, output_view

_PAGES = (
    ("device", "Device", "phone-symbolic", HubPage),
    ("mirror", "Mirror & Apps", "video-display-symbolic", MirrorPage),
    ("webcam", "Webcam", "camera-web-symbolic", WebcamPage),
    ("files", "Files", "folder-symbolic", FilesPage),
    ("clipboard", "Clipboard & Sync", "edit-paste-symbolic", ClipboardPage),
    ("settings", "Settings", "preferences-system-symbolic", SettingsPage),
)
_TOAST_CHARS = 60


def battery_icon(battery: Battery | None) -> str:
    if battery is None:
        return "battery-missing-symbolic"
    level = min(100, max(0, round(battery.level / 10) * 10))
    if battery.status not in ("Charging", "Full"):
        return f"battery-level-{level}-symbolic"
    return "battery-level-100-charged-symbolic" if level == 100 else f"battery-level-{level}-charging-symbolic"


class StatusStrip(Gtk.Box):
    """Active device, battery level and connection type."""

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(spacing=8)
        self._ctx = ctx
        self._serials: list[str] = []
        self._updating = False
        self._model = Gtk.Label(ellipsize=Pango.EllipsizeMode.END, max_width_chars=22)
        self._chooser = Gtk.DropDown(tooltip_text="Active device")
        # The popup keeps the standard rows; the button may shrink in a narrow window.
        shrinking = Gtk.SignalListItemFactory()
        shrinking.connect(
            "setup", lambda _f, cell: cell.set_child(Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END))
        )
        shrinking.connect("bind", lambda _f, cell: cell.get_child().set_label(cell.get_item().get_string()))
        self._chooser.set_list_factory(self._chooser.get_factory())
        self._chooser.set_factory(shrinking)
        self._chooser.connect("notify::selected", self._on_chosen)
        self._battery_icon = Gtk.Image()
        self._battery = Gtk.Label()
        self._battery.add_css_class("mono")
        self._badge = Gtk.Label(valign=Gtk.Align.CENTER)
        self._badge.add_css_class("badge")
        for child in (self._model, self._chooser, self._battery_icon, self._battery, self._badge):
            self.append(child)
        for name in ("devices-changed", "active-changed", "info-changed"):
            ctx.connect(name, self._update)
        self._update()

    def _on_chosen(self, *_args: object) -> None:
        index = self._chooser.get_selected()
        if not self._updating and index < len(self._serials):
            self._ctx.select_device(self._serials[index])

    def _update(self, *_args: object) -> None:
        ctx = self._ctx
        devices = ctx.ready_devices
        many = len(devices) > 1
        self._chooser.set_visible(many)
        self._model.set_visible(ctx.active is not None and not many)
        self._model.set_label(ctx.device_name)

        self._updating = True
        serials = [device.serial for device in devices]
        if serials != self._serials:
            self._serials = serials
            names = [f"{d.model or d.serial} ({'USB' if d.transport == 'USB' else 'Wi-Fi'})" for d in devices]
            self._chooser.set_model(Gtk.StringList.new(names))
        if ctx.serial in serials:
            self._chooser.set_selected(serials.index(ctx.serial))
        self._updating = False

        battery = ctx.info.battery if ctx.info is not None else None
        for widget in (self._battery, self._battery_icon):
            widget.set_visible(battery is not None)
        if battery is not None:
            self._battery.set_label(f"{battery.level}%")
            self._battery_icon.set_from_icon_name(battery_icon(battery))
            self._battery_icon.set_tooltip_text(battery.status)

        kind = "disconnected" if ctx.active is None else ctx.active.transport.lower()
        for name in ("usb", "wifi", "disconnected"):
            self._badge.remove_css_class(name)
        self._badge.add_css_class(kind)
        self._badge.set_label(kind.upper())


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, ctx: AppContext) -> None:
        super().__init__(
            application=app, title="MotoLink", default_width=1040, default_height=700, icon_name=APP_ID
        )
        self.set_size_request(360, 420)
        self.ctx = ctx
        self.pages: dict[str, Gtk.Widget] = {}
        self._titles = {name: title for name, title, _icon, _cls in _PAGES}

        self._stack = Gtk.Stack(vexpand=True, vhomogeneous=False, hhomogeneous=False)
        self._sidebar = Gtk.ListBox(selection_mode=Gtk.SelectionMode.BROWSE)
        self._sidebar.add_css_class("navigation-sidebar")
        for name, title, icon, page_class in _PAGES:
            page = page_class(ctx)
            self.pages[name] = page
            self._stack.add_named(page, name)
            self._sidebar.append(self._sidebar_row(title, icon))
        self._sidebar.connect("row-selected", self._on_row_selected)
        self._sidebar.connect("row-activated", lambda *_args: self._split.set_show_content(True))

        side_view = Adw.ToolbarView(
            content=Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=self._sidebar)
        )
        side_view.add_top_bar(Adw.HeaderBar())

        self._title = Adw.WindowTitle()
        header = Adw.HeaderBar(title_widget=self._title)
        header.pack_start(StatusStrip(ctx))
        self._disconnect = icon_button("media-eject-symbolic", "Disconnect", ctx.disconnect_active)
        header.pack_end(self._disconnect)

        self._banner = Adw.Banner(use_markup=False)
        self._banner.connect("button-clicked", lambda *_args: ctx.recheck_tools())
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        body.append(self._banner)
        body.append(self._stack)
        content_view = Adw.ToolbarView(content=body)
        content_view.add_top_bar(header)

        self._content_page = Adw.NavigationPage(title="Device", child=content_view)
        self._split = Adw.NavigationSplitView(
            sidebar=Adw.NavigationPage(title="MotoLink", child=side_view),
            content=self._content_page,
            min_sidebar_width=200,
            max_sidebar_width=240,
        )
        self._toast: Adw.Toast | None = None
        self._toasts = Adw.ToastOverlay(child=self._split)
        self.set_content(self._toasts)

        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 760sp"))
        narrow.add_setter(self._split, "collapsed", True)
        narrow.add_setter(header, "show-title", False)
        self.add_breakpoint(narrow)

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

        ctx.connect("toast", lambda _ctx, text: self._show_toast(text))
        ctx.connect("problem", self._on_problem)
        ctx.connect("navigate", lambda _ctx, name: self.show_page(name))
        for name in ("devices-changed", "active-changed", "scrcpy-changed"):
            ctx.connect(name, self._update)

        self.connect("close-request", self._on_close)
        for event in ("map", "unmap", "notify::suspended"):
            self.connect(event, self._on_visibility)

        self.show_page("device")
        self._split.set_show_content(True)
        self._update()

    @staticmethod
    def _sidebar_row(title: str, icon: str) -> Gtk.ListBoxRow:
        box = Gtk.Box(spacing=12, margin_top=8, margin_bottom=8)
        box.append(Gtk.Image.new_from_icon_name(icon))
        label = Gtk.Label(label=title, xalign=0)
        box.append(label)
        result = Gtk.ListBoxRow(child=box)
        result.update_property([Gtk.AccessibleProperty.LABEL], [title])
        return result

    # -- navigation --------------------------------------------------------

    @property
    def current_page(self) -> str:
        return self._stack.get_visible_child_name()

    def show_page(self, name: str) -> None:
        index = [page[0] for page in _PAGES].index(name)
        self._sidebar.select_row(self._sidebar.get_row_at_index(index))
        self._split.set_show_content(True)

    def _on_row_selected(self, _listbox: Gtk.ListBox, selected: Gtk.ListBoxRow | None) -> None:
        if selected is None:
            return
        name = _PAGES[selected.get_index()][0]
        self._stack.set_visible_child_name(name)
        self._title.set_title(self._titles[name])
        self._content_page.set_title(self._titles[name])

    # -- state -------------------------------------------------------------

    def _on_visibility(self, *_args: object) -> None:
        self.ctx.set_window_visible(self.get_mapped() and not self.is_suspended())

    def _banner_text(self) -> str:
        ctx = self.ctx
        if not ctx.adb.available:
            return "adb is not installed. Run: sudo dnf install android-tools"
        if ctx.active is None:
            waiting = next((d for d in ctx.poller.devices if not d.ready), None)
            if waiting is not None:
                return f"{waiting.model or waiting.serial} is {waiting.state}. {waiting.state_hint()}"
            if ctx.poller.last_error is not None:
                return f"Could not look for devices. {ctx.poller.last_error}"
        if ctx.scrcpy_state == "missing":
            return "scrcpy is not installed. Run: ./install.sh --with-scrcpy"
        if ctx.scrcpy_state == "broken":
            return ctx.scrcpy_error
        return ""

    def _update(self, *_args: object) -> None:
        self._disconnect.set_visible(self.ctx.active is not None)
        text = self._banner_text()
        if text:
            self._banner.set_title(text)
            self._banner.set_button_label("Check again")
        self._banner.set_revealed(bool(text))

    # -- messages ----------------------------------------------------------

    def _show_toast(self, text: str, on_details=None) -> None:
        toast = Adw.Toast(use_markup=False, timeout=6 if on_details else 4)
        toast.set_title(text)
        if on_details is not None:
            toast.set_button_label("Details")
            toast.connect("button-clicked", lambda _toast: on_details())
        toast.connect("dismissed", self._on_toast_dismissed)
        # Show the latest news at once, but never drop a failure that has details.
        if self._toast is not None and self._toast.get_button_label() is None:
            self._toast.dismiss()
        self._toast = toast
        self._toasts.add_toast(toast)

    def _on_toast_dismissed(self, toast: Adw.Toast) -> None:
        if toast is self._toast:
            self._toast = None

    def _on_problem(self, _ctx: AppContext, title: str, message: str, details: str) -> None:
        """Long messages do not fit a toast, so the toast leads to a dialog."""
        if not details and len(message) <= _TOAST_CHARS:
            self._show_toast(message)
            return

        def show() -> None:
            dialog = Adw.AlertDialog(heading=title, body=message)
            if details:
                dialog.set_extra_child(output_view(details))
            dialog.add_response("close", "Close")
            dialog.present(self)

        self._show_toast(title, show)

    # -- drag and drop -----------------------------------------------------

    def _on_drop(self, _target: Gtk.DropTarget, value: GObject.Value, _x: float, _y: float) -> bool:
        if self.ctx.active is None:
            self.ctx.toast("Connect a phone before dropping files")
            return False
        paths = [path for file in value.get_files() if (path := file.get_path())]
        if not paths:
            self.ctx.toast("Only files stored on this computer can be sent")
            return False
        self.show_page("files")
        self.pages["files"].upload(paths)
        return True

    # -- closing -----------------------------------------------------------

    def _on_close(self, *_args: object) -> bool:
        # Hide first: stopping the sessions can take a few seconds.
        self.set_visible(False)
        GLib.idle_add(self._quit)
        return True

    def _quit(self) -> bool:
        self.get_application().quit()
        return GLib.SOURCE_REMOVE
