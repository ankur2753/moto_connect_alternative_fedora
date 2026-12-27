"""Settings page."""

from __future__ import annotations

import os
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .. import APP_ID, __version__
from ..context import AppContext
from ..services import deps, proc
from ..services.adb import format_target
from .widgets import (
    DynamicGroup,
    button,
    entry_row,
    group,
    icon_button,
    number_row,
    output_view,
    parse_port,
    row,
    scroller,
)


def installer_path() -> Path | None:
    """install.sh of the source tree this package runs from, if any."""
    package = Path(__file__).resolve().parent.parent
    root = package.parent.parent
    script = root / "install.sh"
    return script if package == root / "src" / "motolink" and script.is_file() else None


class SettingsPage(Adw.Bin):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self._ctx = ctx
        self.deps: list[deps.Dep] = []
        self._checking = False

        files = group("Files")
        self._folder = row("Download folder", ctx.config.download_dir, mono_subtitle=True)
        self._folder.add_suffix(button("Change…", self._choose_folder))
        files.add(self._folder)

        display = group("Virtual display", "Used by desktop mode and for apps opened in their own window.")
        display.add(number_row(ctx, "vd_width", "Width", 100, 7680, 10))
        display.add(number_row(ctx, "vd_height", "Height", 100, 7680, 10))
        display.add(number_row(ctx, "vd_dpi", "Density (dpi)", 40, 1000, 10))

        wireless = group("Wireless", "Filled in on the Device page.")
        self._host = entry_row("Default phone address", ctx.config.wireless_host)
        self._port = entry_row("Default port", str(ctx.config.wireless_port), Gtk.InputPurpose.DIGITS)
        for item, handler in ((self._host, self._apply_host), (self._port, self._apply_port)):
            item.set_show_apply_button(True)
            item.connect("apply", handler)
            wireless.add(item)

        tools = group("scrcpy")
        self._scrcpy = entry_row("Custom scrcpy path, empty for automatic", ctx.config.scrcpy_path)
        self._scrcpy.set_show_apply_button(True)
        self._scrcpy.connect("apply", self._apply_scrcpy)
        tools.add(self._scrcpy)

        dependencies = group("Dependencies")
        dependencies.set_header_suffix(icon_button("view-refresh-symbolic", "Check again", self._recheck))
        self._deps = DynamicGroup(dependencies)
        self._deps.set_rows([row("Checking")])

        about = group("Application")
        self._install_script = installer_path()
        if self._install_script is not None:
            install = row("Install launcher", "Adds MotoLink to the application grid for your user.")
            self._install_button = button("Install", self._install)
            install.add_suffix(self._install_button)
            about.add(install)
        about_row = row("About MotoLink")
        about_row.set_activatable(True)
        about_row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        about_row.connect("activated", lambda _row: self._show_about())
        about.add(about_row)

        self.set_child(scroller(files, display, wireless, tools, dependencies, about))
        ctx.connect("config-changed", self._on_config)
        self.connect("map", lambda *_args: self.check_deps())

    def _on_config(self, _ctx: AppContext, key: str) -> None:
        config = self._ctx.config
        if key == "download_dir":
            self._folder.set_subtitle(config.download_dir)
        elif key == "wireless_host":
            self._host.set_text(config.wireless_host)
        elif key == "wireless_port":
            self._port.set_text(str(config.wireless_port))

    # -- values ------------------------------------------------------------

    def _choose_folder(self) -> None:
        def chosen(dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                folder = dialog.select_folder_finish(result)
            except GLib.Error as error:
                if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self._ctx.problem("The folder was not changed", error.message)
                return
            path = folder.get_path()
            if path is None or not os.access(path, os.W_OK):
                self._ctx.problem("The folder was not changed", "Choose a folder on this computer you can write to.")
                return
            self._ctx.set_config("download_dir", path)

        dialog = Gtk.FileDialog(title="Download folder")
        current = self._ctx.config.download_dir
        if os.path.isdir(current):
            dialog.set_initial_folder(Gio.File.new_for_path(current))
        dialog.select_folder(self.get_root(), None, chosen)

    def _apply_host(self, item: Adw.EntryRow) -> None:
        host = item.get_text().strip()
        try:
            if host:
                format_target(host, 1)
        except ValueError:
            item.add_css_class("error")
            self._ctx.toast("That is not a valid address")
            return
        self._ctx.set_config("wireless_host", host)

    def _apply_port(self, item: Adw.EntryRow) -> None:
        port = parse_port(item.get_text())
        if port is None:
            item.add_css_class("error")
            self._ctx.toast("The port must be between 1 and 65535")
            return
        self._ctx.set_config("wireless_port", port)

    def _apply_scrcpy(self, item: Adw.EntryRow) -> None:
        path = item.get_text().strip()
        expanded = os.path.expanduser(path)
        if path and not (os.path.isabs(expanded) and os.path.isfile(expanded) and os.access(expanded, os.X_OK)):
            item.add_css_class("error")
            self._ctx.toast("That path is not an executable file")
            return
        self._ctx.set_config("scrcpy_path", expanded)
        self._ctx.reload_scrcpy()
        self.check_deps()

    # -- dependencies ------------------------------------------------------

    def _recheck(self) -> None:
        self._ctx.recheck_tools()
        self.check_deps()

    def check_deps(self) -> None:
        if not self._checking:
            self._checking = True
            deps.check_all(self._on_deps, self._ctx.config.scrcpy_path)

    def _on_deps(self, results: list[deps.Dep], _error: Exception | None) -> None:
        self._checking = False
        self.deps = results
        rows = []
        for dep in results:
            found = dep.path is not None
            if found:
                details = "  ".join(part for part in (dep.version, dep.path) if part)
            else:
                details = dep.hint
            item = row(dep.name, details, mono_subtitle=True)
            item.set_subtitle_selectable(True)
            item.add_prefix(
                Gtk.Image.new_from_icon_name("object-select-symbolic" if found else "dialog-warning-symbolic")
            )
            if not found:
                state = Gtk.Label(label="Required" if dep.required else "Optional")
                state.add_css_class("dim-label")
                item.add_suffix(state)
            rows.append(item)
        self._deps.set_rows(rows)

    # -- application -------------------------------------------------------

    def _install(self) -> None:
        self._install_button.set_sensitive(False)

        def done(result: tuple[str, str] | None, error: Exception | None) -> None:
            self._install_button.set_sensitive(True)
            if error is None:
                heading, output = "Launcher installed", "\n".join(part.strip() for part in result if part.strip())
            else:
                heading, output = "Installation failed", getattr(error, "stderr", "") or str(error)
            dialog = Adw.AlertDialog(heading=heading)
            dialog.set_extra_child(output_view(output))
            dialog.add_response("close", "Close")
            dialog.present(self.get_root())

        proc.run_async(["bash", str(self._install_script)], done, timeout=60)

    def _show_about(self) -> None:
        dialog = Adw.AboutDialog(
            application_name="MotoLink",
            application_icon=APP_ID,
            version=__version__,
            comments="Connects a Motorola phone to this computer: screen mirroring, apps in their own window, "
            "webcam, files and clipboard. Built on adb and scrcpy.",
        )
        dialog.add_link("scrcpy project", "https://github.com/Genymobile/scrcpy")
        dialog.add_link("GSConnect project", "https://github.com/GSConnect/gnome-shell-extension-gsconnect")
        dialog.present(self.get_root())
