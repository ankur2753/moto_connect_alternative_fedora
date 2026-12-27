"""Mirror & Apps page: options, running sessions and the app list."""

from __future__ import annotations

import time

from gi.repository import Adw, Gio, GLib, Gtk

from ..context import AppContext
from ..services.adb import AppEntry, relabel
from ..services.scrcpy import Session
from .widgets import (
    ChoiceRow,
    DeviceGate,
    DynamicGroup,
    button,
    clear_listbox,
    group,
    icon_button,
    mono_label,
    row,
    scroller,
    toggle_row,
)

_KIND_ICONS = {
    "mirror": "video-display-symbolic",
    "desktop": "view-dual-symbolic",
    "app": "view-app-grid-symbolic",
    "camera": "camera-web-symbolic",
}
_KIND_NAMES = {"mirror": "Mirror", "desktop": "Desktop", "app": "App", "camera": "Webcam"}


def format_elapsed(seconds: float) -> str:
    minutes, rest = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{rest:02}" if hours else f"{minutes:02}:{rest:02}"


class SessionRow(Adw.ActionRow):
    def __init__(self, ctx: AppContext, session: Session) -> None:
        super().__init__(use_markup=False)
        self.session = session
        self.set_title(session.title)
        self.add_prefix(Gtk.Image.new_from_icon_name(_KIND_ICONS.get(session.kind, "video-display-symbolic")))
        self._pid = mono_label()
        self._pid.add_css_class("dim-label")
        self._elapsed = mono_label()
        self.add_suffix(self._pid)
        self.add_suffix(self._elapsed)
        self.add_suffix(
            icon_button("media-playback-stop-symbolic", "Stop", lambda: ctx.manager.stop(session))
        )
        self.refresh()

    def refresh(self) -> None:
        session = self.session
        self.set_subtitle(f"{_KIND_NAMES.get(session.kind, session.kind)}, {session.state}")
        self._pid.set_label(f"pid {session.pid}" if session.pid else "")
        running = session.state == "running"
        self._elapsed.set_label(format_elapsed(time.monotonic() - session.started) if running else "--:--")


class MirrorPage(Adw.Bin):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self._ctx = ctx
        self._session_rows: list[SessionRow] = []
        self._tick_timer = 0

        views = Adw.ViewStack(vexpand=True)
        views.add_titled(self._build_screen(), "screen", "Screen")
        self.apps = AppsView(ctx)
        views.add_titled(self.apps, "apps", "Apps")
        self.views = views
        switcher = Adw.InlineViewSwitcher(stack=views, halign=Gtk.Align.CENTER, margin_top=12)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(switcher)
        content.append(views)
        self.set_child(
            DeviceGate(ctx, content, "Connect a phone to mirror its screen or open its apps.", "video-display-symbolic")
        )

        ctx.connect("sessions-changed", self._update_sessions)
        for name in ("active-changed", "scrcpy-changed"):
            ctx.connect(name, self._update_buttons)
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)
        self._update_sessions()
        self._update_buttons()

    def _build_screen(self) -> Gtk.Widget:
        ctx = self._ctx
        self._mirror_button = button(
            "Start mirror", ctx.start_mirror, icon="media-playback-start-symbolic", css=("pill", "suggested-action")
        )
        self._desktop_button = button(
            "Start desktop mode", ctx.start_desktop, icon="view-dual-symbolic", css=("pill",)
        )
        buttons = Adw.WrapBox(child_spacing=12, line_spacing=12, align=0.5)
        buttons.append(self._mirror_button)
        buttons.append(self._desktop_button)

        self._sessions_group = group("Active sessions")
        self._stop_all = button("Stop all", ctx.stop_sessions, css=("flat",))
        self._sessions_group.set_header_suffix(self._stop_all)
        self._dynamic = DynamicGroup(self._sessions_group)

        options = group("Options", "Applied the next time a session starts.")
        for item in (
            ChoiceRow(ctx, "resolution_cap", "Resolution", ((0, "Native"), (1080, "1080p"), (720, "720p")),
                      subtitle="The phone may use a slightly lower size.", mono=True),
            ChoiceRow(ctx, "max_fps", "Maximum frame rate", ((60, "60 fps"), (30, "30 fps")), mono=True),
            ChoiceRow(ctx, "video_bitrate", "Video bit rate",
                      (("4M", "4 Mbps"), ("8M", "8 Mbps"), ("16M", "16 Mbps")), mono=True),
            ChoiceRow(ctx, "video_codec", "Video codec", (("h264", "H.264"), ("h265", "H.265")), mono=True),
            toggle_row(ctx, "audio", "Forward audio", "Play the phone's sound on this computer."),
            toggle_row(ctx, "stay_awake", "Keep the phone awake", "Only while the phone is charging."),
            toggle_row(ctx, "turn_screen_off", "Turn the phone screen off", "Mirroring continues with the screen dark."),
            toggle_row(ctx, "clipboard_autosync", "Sync clipboard", "Only while a mirror window is open."),
        ):
            options.add(item)
        return scroller(buttons, self._sessions_group, options)

    # -- sessions ----------------------------------------------------------

    def _update_buttons(self, *_args: object) -> None:
        for item in (self._mirror_button, self._desktop_button):
            item.set_sensitive(self._ctx.can_start)

    def _update_sessions(self, *_args: object) -> None:
        sessions = self._ctx.sessions
        self._stop_all.set_visible(bool(sessions))
        if sessions and [r.session for r in self._session_rows] == sessions:
            self._refresh_rows()
        else:
            self._session_rows = [SessionRow(self._ctx, session) for session in sessions]
            empty = row("No active sessions")
            empty.add_css_class("dim-label")
            self._dynamic.set_rows(list(self._session_rows) or [empty])
        self._update_timer()

    def _refresh_rows(self) -> bool:
        for item in self._session_rows:
            item.refresh()
        return GLib.SOURCE_CONTINUE

    def _update_timer(self) -> None:
        wanted = bool(self._session_rows) and self.get_mapped()
        if wanted and not self._tick_timer:
            self._tick_timer = GLib.timeout_add_seconds(1, self._refresh_rows)
        elif not wanted and self._tick_timer:
            GLib.source_remove(self._tick_timer)
            self._tick_timer = 0

    def _on_map(self, *_args: object) -> None:
        self._update_timer()
        self._refresh_rows()
        self.apps.load_once()

    def _on_unmap(self, *_args: object) -> None:
        if self._tick_timer:
            GLib.source_remove(self._tick_timer)
            self._tick_timer = 0


class AppsView(Gtk.Box):
    """Searchable list of the phone's launchable apps."""

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._ctx = ctx
        self._serial = ""
        self._cancellable: Gio.Cancellable | None = None
        self.count = 0
        self.error = ""
        self.named = False  # real app names are shown
        self._apps: list[AppEntry] = []
        self._want_names = False

        self._search = Gtk.SearchEntry(placeholder_text="Search by name or package", hexpand=True)
        self._search.connect("search-changed", self._on_search)
        self._refresh = icon_button("view-refresh-symbolic", "Refresh app list", self.reload)
        bar = Gtk.Box(spacing=6, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        bar.append(self._search)
        bar.append(self._refresh)
        self.append(Adw.Clamp(maximum_size=704, child=bar))

        self._list = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE, valign=Gtk.Align.START, margin_bottom=24,
            margin_start=12, margin_end=12,
        )
        self._list.add_css_class("boxed-list")
        self._list.set_filter_func(self._matches)
        self._list.connect("row-activated", lambda _list, item: self._open(item.entry))

        spinner = Adw.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        spinner.set_size_request(32, 32)
        self._message = Adw.StatusPage(icon_name="view-app-grid-symbolic")
        self._stack = Gtk.Stack(vexpand=True)
        self._stack.add_named(spinner, "loading")
        self._stack.add_named(self._message, "message")
        self._stack.add_named(
            Gtk.ScrolledWindow(
                hscrollbar_policy=Gtk.PolicyType.NEVER, child=Adw.Clamp(maximum_size=704, child=self._list)
            ),
            "list",
        )
        self.append(self._stack)
        ctx.connect("active-changed", self._on_device)
        ctx.connect("scrcpy-changed", self._update_sensitivity)
        ctx.connect("scrcpy-changed", lambda *_args: self._fetch_names())

    @property
    def loading(self) -> bool:
        return self._cancellable is not None

    def load_once(self) -> None:
        if self._ctx.serial and self._ctx.serial != self._serial:
            self.reload()

    def _on_device(self, *_args: object) -> None:
        if self._cancellable is not None:
            self._cancellable.cancel()
            self._cancellable = None
        self._serial = ""
        self.count = 0
        self.named = False
        self._apps = []
        self._want_names = False
        clear_listbox(self._list)
        if self.get_mapped():
            self.load_once()

    def reload(self) -> None:
        # A second load of the same phone is the user asking for fresh names too.
        refresh = self._ctx.serial == self._serial
        serial = self._ctx.serial
        if not serial:
            return
        if self._cancellable is not None:
            self._cancellable.cancel()
        cancellable = self._cancellable = Gio.Cancellable()
        self._serial = serial
        self._refresh.set_sensitive(False)
        self._stack.set_visible_child_name("loading")

        def done(apps: list[AppEntry] | None, error: Exception | None) -> None:
            if cancellable is not self._cancellable or serial != self._ctx.serial:
                return
            self._cancellable = None
            self._refresh.set_sensitive(True)
            self.error = str(error) if error is not None else ""
            if error is not None:
                self._serial = ""  # try again on the next visit
                self._show_message("Apps could not be listed", self.error)
                return
            cached = self._ctx.app_labels(serial)
            self.named = bool(cached)
            self._fill(relabel(apps, cached))
            self._want_names = refresh or any(app.package not in cached for app in apps)
            self._fetch_names()

        self._ctx.adb.launchable_apps(serial, done, cancellable)

    def _fetch_names(self) -> None:
        serial = self._serial
        if not self._want_names or not serial or self.loading:
            return

        def done(labels: dict[str, str]) -> None:
            if serial == self._serial and not self.loading:
                self.named = True
                self._fill(relabel(self._apps, labels))

        self._want_names = not self._ctx.fetch_app_labels(serial, done)

    def _fill(self, apps: list[AppEntry]) -> None:
        self._apps = apps
        clear_listbox(self._list)
        self.count = len(apps)
        for entry in apps:
            item = row(entry.label, entry.package, mono_subtitle=True)
            item.entry = entry
            item.set_activatable(True)
            item.add_suffix(
                icon_button("window-new-symbolic", "Open in its own window", lambda entry=entry: self._open(entry))
            )
            self._list.append(item)
        self._update_sensitivity()
        self._on_search()

    def _update_sensitivity(self, *_args: object) -> None:
        self._list.set_sensitive(self._ctx.can_start)

    def _show_message(self, title: str, text: str = "") -> None:
        self._message.set_title(GLib.markup_escape_text(title))
        self._message.set_description(GLib.markup_escape_text(text))
        self._stack.set_visible_child_name("message")

    def _matches(self, item: Adw.ActionRow) -> bool:
        needle = self._search.get_text().strip().casefold()
        return needle in item.entry.label.casefold() or needle in item.entry.package.casefold()

    def _on_search(self, *_args: object) -> None:
        if self.loading:
            return
        self._list.invalidate_filter()
        index = 0
        while (item := self._list.get_row_at_index(index)) is not None:
            if self._matches(item):
                self._stack.set_visible_child_name("list")
                return
            index += 1
        if self.count:
            self._show_message("No matching apps")
        elif not self.error:
            self._show_message("No apps found")

    def _open(self, entry: AppEntry) -> None:
        self._ctx.toast(f"Opening {entry.label}")
        self._ctx.start_app(entry.package, entry.label)
