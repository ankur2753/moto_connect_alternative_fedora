"""Application object: command line, styling, lifecycle and shutdown."""

from __future__ import annotations

import argparse
import logging
import signal
from pathlib import Path

import gi

gi.require_version("GLibUnix", "2.0")
from gi.repository import Adw, Gdk, Gio, GLib, GLibUnix, Gtk  # noqa: E402

from . import APP_ID, __version__  # noqa: E402
from .context import AppContext  # noqa: E402
from .ui.window import MainWindow  # noqa: E402

_PACKAGE_DIR = Path(__file__).resolve().parent
_log = logging.getLogger(__name__)


def data_dir() -> Path | None:
    """<app>/data when installed by install.sh, <root>/data in the source tree."""
    for base in (_PACKAGE_DIR.parent, _PACKAGE_DIR.parent.parent):
        if (base / "data" / "style.css").is_file():
            return base / "data"
    return None


class MotoLinkApp(Adw.Application):
    def __init__(self, self_test: bool = False, screenshot_dir: str = "") -> None:
        # The smoke test must not hand over to a copy the user has open.
        flags = Gio.ApplicationFlags.NON_UNIQUE if self_test else Gio.ApplicationFlags.DEFAULT_FLAGS
        super().__init__(application_id=APP_ID, flags=flags)
        self.self_test = self_test
        self.screenshot_dir = screenshot_dir
        self.exit_code = 0
        self.ctx: AppContext | None = None
        self.window: MainWindow | None = None
        for number in (signal.SIGINT, signal.SIGTERM):
            GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, number, self._on_signal)

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self.get_style_manager().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self._load_data()
        Gtk.Window.set_default_icon_name(APP_ID)

        for name, handler, accels in (
            ("quit", self._on_quit, ["<Control>q"]),
            ("show-files", self._on_show_files, []),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", handler)
            self.add_action(action)
            self.set_accels_for_action(f"app.{name}", accels)

        self.ctx = AppContext(self)
        self.ctx.start()

    def do_activate(self) -> None:
        if self.window is None:
            self.window = MainWindow(self, self.ctx)
            self.window.present()
            if self.self_test:
                from .selftest import SelfTest

                SelfTest(self, self.screenshot_dir).start()
        else:
            self.window.present()

    def do_shutdown(self) -> None:
        if self.ctx is not None:
            self.ctx.shutdown()
        Adw.Application.do_shutdown(self)

    def _load_data(self) -> None:
        data = data_dir()
        display = Gdk.Display.get_default()
        if data is None or display is None:
            _log.error("data/style.css was not found next to the application")
            return
        provider = Gtk.CssProvider()
        provider.load_from_path(str(data / "style.css"))
        Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.IconTheme.get_for_display(display).add_search_path(str(data / "icons"))

    def _on_signal(self, *_args: object) -> bool:
        self.quit()
        return GLib.SOURCE_CONTINUE

    def _on_quit(self, *_args: object) -> None:
        self.quit()

    def _on_show_files(self, *_args: object) -> None:
        self.activate()
        self.ctx.navigate("files")


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="motolink", description="Phone companion for Fedora")
    parser.add_argument("--version", action="version", version=f"MotoLink {__version__}")
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--screenshot-dir", default="", help=argparse.SUPPRESS)
    options = parser.parse_args(argv[1:])

    logging.basicConfig(format="motolink: %(levelname)s: %(message)s")
    GLib.set_application_name("MotoLink")
    GLib.set_prgname(APP_ID)
    app = MotoLinkApp(options.self_test, options.screenshot_dir)
    status = app.run([argv[0]])
    return app.exit_code or status
