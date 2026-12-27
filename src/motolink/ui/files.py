"""Files page: phone browser, uploads, downloads and the transfer list."""

from __future__ import annotations

import os

from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from ..context import AppContext
from ..services.files import PHONE_SHORTCUTS, FileEntry, Transfer, human_size
from .widgets import DeviceGate, button, clear_listbox, icon_button, mono_label

_ROOT = "/sdcard"
_ICONS = {
    "Download": "folder-download-symbolic",
    "Camera": "camera-photo-symbolic",
    "Pictures": "folder-pictures-symbolic",
    "Documents": "folder-documents-symbolic",
}
_ACTIVE_STATES = ("queued", "running")


def entry_icon(entry: FileEntry) -> str:
    if entry.is_dir:
        return "folder-symbolic"
    content_type, _uncertain = Gio.content_type_guess(entry.name, None)
    for prefix, icon in (
        ("image/", "image-x-generic-symbolic"),
        ("video/", "video-x-generic-symbolic"),
        ("audio/", "audio-x-generic-symbolic"),
        ("application/zip", "package-x-generic-symbolic"),
        ("application/vnd.android", "package-x-generic-symbolic"),
    ):
        if content_type.startswith(prefix):
            return icon
    return "text-x-generic-symbolic"


class FileItem(GObject.Object):
    def __init__(self, entry: FileEntry) -> None:
        super().__init__()
        self.entry = entry


class FilesPage(Adw.Bin):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self._ctx = ctx
        self.path = PHONE_SHORTCUTS[0][1]
        self.loaded = ("", "")  # serial and path of the listing on screen
        self.error = ""
        self._cancellable: Gio.Cancellable | None = None

        browser = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        browser.append(self._build_shortcuts())
        browser.append(self._build_path_bar())
        browser.append(Gtk.Separator())
        browser.append(self._build_listing())
        browser.append(Gtk.Separator())
        browser.append(self._build_actions())

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(DeviceGate(ctx, browser, "Connect a phone to browse its files.", "folder-symbolic"))
        content.append(TransfersPanel(ctx))
        self.set_child(content)

        ctx.connect("active-changed", self._on_device)
        ctx.connect("uploaded", self._on_uploaded)
        self.connect("map", lambda *_args: self._load_if_needed())
        self._show_path()

    # -- construction ------------------------------------------------------

    def _build_shortcuts(self) -> Gtk.Widget:
        bar = Adw.WrapBox(
            child_spacing=6, line_spacing=6, margin_top=12, margin_bottom=6, margin_start=12, margin_end=12
        )
        for name, path in PHONE_SHORTCUTS:
            bar.append(
                button(name, lambda path=path: self.open_path(path), icon=_ICONS.get(name, "folder-symbolic"))
            )
        return bar

    def _build_path_bar(self) -> Gtk.Widget:
        self._up = icon_button("go-up-symbolic", "Parent folder", self._go_up)
        self._crumbs = Gtk.Box()
        self._crumb_scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
            vscrollbar_policy=Gtk.PolicyType.NEVER,
            hexpand=True,
            child=self._crumbs,
        )
        # Keep the end of a long path in view.
        self._crumb_scroller.get_hadjustment().connect(
            "changed", lambda adj: adj.set_value(adj.get_upper() - adj.get_page_size())
        )
        bar = Gtk.Box(spacing=6, margin_bottom=6, margin_start=12, margin_end=12)
        bar.append(self._up)
        bar.append(self._crumb_scroller)
        bar.append(icon_button("view-refresh-symbolic", "Refresh", self.reload))
        return bar

    def _build_listing(self) -> Gtk.Widget:
        self._store = Gio.ListStore(item_type=FileItem)
        self._selection = Gtk.MultiSelection(model=self._store)
        self._selection.connect("selection-changed", self._update_actions)
        view = Gtk.ColumnView(model=self._selection, enable_rubberband=True)
        view.add_css_class("data-table")
        view.connect("activate", self._on_activate)

        name = Gtk.ColumnViewColumn(title="Name", factory=self._factory(self._setup_name, self._bind_name))
        name.set_expand(True)
        size = Gtk.ColumnViewColumn(
            title="Size",
            factory=self._factory(
                self._setup_mono, lambda label, e: label.set_label("" if e.is_dir else human_size(e.size))
            ),
        )
        size.set_fixed_width(110)
        modified = Gtk.ColumnViewColumn(
            title="Modified",
            factory=self._factory(self._setup_mono, lambda label, e: label.set_label(e.mtime[:16])),
        )
        modified.set_fixed_width(170)
        for column in (name, size, modified):
            view.append_column(column)

        spinner = Adw.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        spinner.set_size_request(32, 32)
        self._message = Adw.StatusPage(icon_name="folder-symbolic")
        self._message.add_css_class("compact")
        self._listing = Gtk.Stack(vexpand=True)
        self._listing.add_named(spinner, "loading")
        self._listing.add_named(self._message, "message")
        self._listing.add_named(Gtk.ScrolledWindow(child=view), "list")
        return self._listing

    @staticmethod
    def _factory(setup, bind) -> Gtk.SignalListItemFactory:
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", lambda _factory, cell: cell.set_child(setup()))
        factory.connect("bind", lambda _factory, cell: bind(cell.get_child(), cell.get_item().entry))
        return factory

    @staticmethod
    def _setup_name() -> Gtk.Widget:
        box = Gtk.Box(spacing=8)
        box.append(Gtk.Image())
        box.append(Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE))
        return box

    @staticmethod
    def _bind_name(box: Gtk.Box, entry: FileEntry) -> None:
        box.get_first_child().set_from_icon_name(entry_icon(entry))
        box.get_last_child().set_label(entry.name)

    @staticmethod
    def _setup_mono() -> Gtk.Widget:
        label = mono_label()
        label.set_xalign(0)
        return label

    def _build_actions(self) -> Gtk.Widget:
        self._upload_button = button("Upload files…", self._choose_uploads, icon="document-send-symbolic")
        self._download_button = button("Download selected", self._download, icon="folder-download-symbolic")
        bar = Adw.WrapBox(
            child_spacing=6, line_spacing=6, margin_top=8, margin_bottom=8, margin_start=12, margin_end=12
        )
        bar.append(self._upload_button)
        bar.append(self._download_button)
        bar.append(button("Open download folder", self._open_downloads, icon="folder-open-symbolic"))
        return bar

    # -- browsing ----------------------------------------------------------

    @property
    def loading(self) -> bool:
        return self._cancellable is not None

    @property
    def item_count(self) -> int:
        return len(self._store)

    def open_path(self, path: str) -> None:
        self.path = path
        self._show_path()
        self.reload()

    def _go_up(self) -> None:
        if self.path != _ROOT:
            self.open_path(self.path.rsplit("/", 1)[0])

    def _on_activate(self, _view: Gtk.ColumnView, position: int) -> None:
        entry = self._store[position].entry
        if entry.is_dir:
            self.open_path(entry.path)

    def _show_path(self) -> None:
        while (child := self._crumbs.get_first_child()) is not None:
            self._crumbs.remove(child)
        path = ""
        for name in self.path.strip("/").split("/"):
            path += f"/{name}"
            if path != _ROOT:
                separator = Gtk.Label(label="/")
                separator.add_css_class("dim-label")
                self._crumbs.append(separator)
            crumb = button(name, lambda target=path: self.open_path(target), css=("flat", "mono", "crumb"))
            self._crumbs.append(crumb)
        self._up.set_sensitive(self.path != _ROOT)

    def _on_device(self, *_args: object) -> None:
        if self._cancellable is not None:
            self._cancellable.cancel()
            self._cancellable = None
        self.loaded = ("", "")
        self._store.remove_all()
        self._update_actions()
        if self.get_mapped():
            self._load_if_needed()

    def _on_uploaded(self, _ctx: AppContext, serial: str) -> None:
        if serial == self._ctx.serial:
            if self.get_mapped():
                self.reload()
            else:
                self.loaded = ("", "")

    def _load_if_needed(self) -> None:
        if self._ctx.serial and not self.loading and self.loaded != (self._ctx.serial, self.path):
            self.reload()

    def reload(self) -> None:
        serial, path = self._ctx.serial, self.path
        if not serial:
            return
        if self._cancellable is not None:
            self._cancellable.cancel()
        cancellable = self._cancellable = Gio.Cancellable()
        self._listing.set_visible_child_name("loading")

        def done(entries: list[FileEntry] | None, error: Exception | None) -> None:
            if cancellable is not self._cancellable or serial != self._ctx.serial:
                return
            self._cancellable = None
            self.error = str(error) if error is not None else ""
            self.loaded = (serial, path) if error is None else ("", "")
            items = [FileItem(entry) for entry in entries or []]
            self._store.splice(0, len(self._store), items)
            if error is not None:
                self._message.set_title("Folder could not be opened")
                self._message.set_description(GLib.markup_escape_text(self.error))
            elif not items:
                self._message.set_title("Empty folder")
                self._message.set_description("")
            self._listing.set_visible_child_name("list" if items else "message")
            self._update_actions()

        self._ctx.files.list_dir(serial, path, done, cancellable)

    # -- transfers ---------------------------------------------------------

    def _selected(self) -> list[FileEntry]:
        chosen = self._selection.get_selection()
        return [self._store[chosen.get_nth(i)].entry for i in range(chosen.get_size())]

    def _update_actions(self, *_args: object) -> None:
        self._download_button.set_sensitive(not self._selection.get_selection().is_empty())

    def _download(self) -> None:
        paths = [entry.path for entry in self._selected()]
        if paths and self._ctx.serial:
            self._ctx.download(self._ctx.serial, paths)
            self._ctx.toast(f"Downloading to {self._ctx.config.download_dir}")

    def _choose_uploads(self) -> None:
        def chosen(dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                files = dialog.open_multiple_finish(result)
            except GLib.Error as error:
                if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self._ctx.problem("Files could not be chosen", error.message)
                return
            self.upload([path for file in files if (path := file.get_path())])

        dialog = Gtk.FileDialog(title="Upload to phone", accept_label="Upload")
        dialog.open_multiple(self.get_root(), None, chosen)

    def upload(self, paths: list[str]) -> None:
        """Send local files to the folder on screen; ask before replacing any."""
        serial, folder = self._ctx.serial, self.path
        if not paths or not serial:
            return

        def start() -> None:
            self._ctx.upload(serial, paths, folder)
            count = "1 item" if len(paths) == 1 else f"{len(paths)} items"
            self._ctx.toast(f"Uploading {count} to {folder}")

        def listed(entries: list[FileEntry] | None, error: Exception | None) -> None:
            if error is not None:
                self._ctx.problem("Upload did not start", error)
                return
            existing = {entry.name for entry in entries}
            clashes = [name for name in map(os.path.basename, paths) if name in existing]
            if not clashes:
                start()
                return
            shown = "\n".join(clashes[:8]) + (f"\nand {len(clashes) - 8} more" if len(clashes) > 8 else "")
            dialog = Adw.AlertDialog(
                heading="Replace files on the phone?", body=f"{folder} already contains:\n\n{shown}"
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("replace", "Replace")
            dialog.set_response_appearance("replace", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")
            dialog.connect("response::replace", lambda *_args: start())
            dialog.present(self.get_root())

        self._ctx.files.list_dir(serial, folder, listed)

    def _open_downloads(self) -> None:
        folder = self._ctx.config.download_dir
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as error:
            self._ctx.problem("Folder could not be opened", f"{folder}: {error.strerror}")
            return

        def opened(launcher: Gtk.FileLauncher, result: Gio.AsyncResult) -> None:
            try:
                launcher.launch_finish(result)
            except GLib.Error as error:
                if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self._ctx.problem("Folder could not be opened", error.message)

        Gtk.FileLauncher.new(Gio.File.new_for_path(folder)).launch(self.get_root(), None, opened)


class TransferRow(Gtk.ListBoxRow):
    def __init__(self, ctx: AppContext, transfer: Transfer) -> None:
        super().__init__(activatable=False, selectable=False)
        self.transfer = transfer
        push = transfer.kind == "push"
        icon = Gtk.Image.new_from_icon_name("go-up-symbolic" if push else "go-down-symbolic")
        icon.set_tooltip_text("To phone" if push else "To computer")
        name = Gtk.Label(label=transfer.name, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self._state = mono_label()
        self._state.add_css_class("dim-small")
        top = Gtk.Box(spacing=12)
        top.append(name)
        top.append(self._state)
        self._bar = Gtk.ProgressBar()
        self._error = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self._error.add_css_class("dim-small")
        middle = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.CENTER)
        for child in (top, self._bar, self._error):
            middle.append(child)
        self._cancel = icon_button("process-stop-symbolic", "Cancel", lambda: ctx.files.cancel(transfer))
        box = Gtk.Box(spacing=12, margin_top=6, margin_bottom=6, margin_start=12, margin_end=6)
        for child in (icon, middle, self._cancel):
            box.append(child)
        self.set_child(box)
        self._handler = transfer.connect("changed", self._update)
        self._update()

    def release(self) -> None:
        self.transfer.disconnect(self._handler)

    def _update(self, *_args: object) -> None:
        transfer = self.transfer
        running = transfer.state == "running"
        self._state.set_label(f"{transfer.progress}%" if running else transfer.state)
        self._bar.set_fraction(transfer.progress / 100)
        self._error.set_label(transfer.error)
        self._error.set_visible(bool(transfer.error))
        self._cancel.set_visible(transfer.state in _ACTIVE_STATES)


class TransfersPanel(Gtk.Box):
    """Hidden until there is something to show."""

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._ctx = ctx
        self._rows: list[TransferRow] = []
        title = Gtk.Label(label="Transfers", xalign=0, hexpand=True)
        title.add_css_class("heading")
        header = Gtk.Box(margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
        header.append(title)
        header.append(button("Clear finished", ctx.clear_finished_transfers, css=("flat",)))
        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._list.add_css_class("boxed-list")
        self._list.set_margin_start(12)
        self._list.set_margin_end(12)
        self._list.set_margin_bottom(12)
        self.append(Gtk.Separator())
        self.append(header)
        self.append(
            Gtk.ScrolledWindow(
                hscrollbar_policy=Gtk.PolicyType.NEVER,
                propagate_natural_height=True,
                max_content_height=200,
                child=self._list,
            )
        )
        ctx.transfers.connect("items-changed", self._rebuild)
        self._rebuild()

    def _rebuild(self, *_args: object) -> None:
        for item in self._rows:
            item.release()
        clear_listbox(self._list)
        self._rows = [TransferRow(self._ctx, transfer) for transfer in self._ctx.transfers]
        for item in self._rows:
            self._list.append(item)
        self.set_visible(bool(self._rows))
