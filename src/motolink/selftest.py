"""Smoke test behind the hidden --self-test option.

Read-only for the phone: no transfers, no clipboard access, no settings, no
tcpip switch and no root commands. The mirror session runs with stay-awake,
screen-off, audio and clipboard sync disabled.
"""

from __future__ import annotations

import os
import sys
import threading
import traceback
from collections.abc import Callable, Generator

from gi.repository import GLib, Graphene, Gtk

_POLL_MS = 50
Step = Generator["float | tuple[Callable[[], object], float]", bool, None]


class SelfTest:
    """Runs a generator that yields a pause in seconds or (condition, timeout)."""

    def __init__(self, app, screenshot_dir: str) -> None:
        self._app = app
        self._ctx = app.ctx
        self._window = app.window
        self._shots = screenshot_dir
        self._failed = False
        self._exceptions = 0
        self._problems: list[str] = []

    def start(self) -> None:
        sys.excepthook = self._on_exception
        sys.unraisablehook = lambda info: self._on_exception(info.exc_type, info.exc_value, info.exc_traceback)
        threading.excepthook = lambda info: self._on_exception(info.exc_type, info.exc_value, info.exc_traceback)
        self._ctx.connect("problem", lambda _ctx, title, text, _details: self._problems.append(f"{title}: {text}"))
        if self._shots:
            os.makedirs(self._shots, exist_ok=True)
        GLib.timeout_add_seconds(120, self._on_deadline)
        self._advance(self._steps(), None)

    def _on_exception(self, kind, value, trace) -> None:
        self._exceptions += 1
        traceback.print_exception(kind, value, trace)

    def _on_deadline(self) -> bool:
        self._report(False, "finished within 120 s")
        self._finish()
        return GLib.SOURCE_REMOVE

    def _report(self, ok: object, name: str, detail: str = "") -> None:
        self._failed = self._failed or not ok
        print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" ({detail})" if detail else ""), flush=True)

    def _finish(self) -> None:
        self._report(not self._exceptions, "no Python exceptions", f"{self._exceptions} raised")
        self._app.exit_code = 1 if self._failed else 0
        self._app.quit()

    def _advance(self, steps: Step, value: bool | None) -> None:
        try:
            wait = steps.send(value)
        except StopIteration:
            self._finish()
            return
        except Exception:
            self._on_exception(*sys.exc_info())
            self._report(False, "self-test completed")
            self._finish()
            return
        if isinstance(wait, tuple):
            condition, timeout = wait
            self._poll(steps, condition, GLib.get_monotonic_time() + int(timeout * 1e6))
        else:
            GLib.timeout_add(int(wait * 1000), self._resume, steps)

    def _resume(self, steps: Step) -> bool:
        self._advance(steps, True)
        return GLib.SOURCE_REMOVE

    def _poll(self, steps: Step, condition: Callable[[], object], deadline: int) -> None:
        def check() -> bool:
            met = bool(condition())
            if not met and GLib.get_monotonic_time() < deadline:
                return GLib.SOURCE_CONTINUE
            self._advance(steps, met)
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(_POLL_MS, check)

    def _shot(self, name: str) -> None:
        if not self._shots:
            return
        window = self._window
        width, height = window.get_width(), window.get_height()
        snapshot = Gtk.Snapshot()
        Gtk.WidgetPaintable.new(window).snapshot(snapshot, width, height)
        node = snapshot.to_node()
        renderer = window.get_renderer()
        if node is None or renderer is None:
            # GTK does not draw a window that is fully covered by another one.
            print(f"SKIP screenshot {name} (the window is hidden)", flush=True)
            return
        texture = renderer.render_texture(node, Graphene.Rect().init(0, 0, width, height))
        path = os.path.join(self._shots, f"{name}.png")
        self._report(texture.save_to_png(path), f"screenshot {name}", f"{width}x{height}")

    def _steps(self) -> Step:
        ctx, window = self._ctx, self._window
        pages = window.pages
        ok = yield (window.get_mapped, 10)
        self._report(ok, "window shown")
        ok = yield (lambda: ctx.active, 15)
        self._report(ok, "device ready", ctx.serial)
        ok = yield (lambda: ctx.info is not None, 20)
        self._report(ok, "device details", ctx.info_error or ctx.device_name)
        ok = yield (lambda: ctx.scrcpy_state != "checking", 15)
        self._report(ctx.can_start, "scrcpy ready", ctx.scrcpy_error or ctx.scrcpy_state)

        for name in pages:
            window.show_page(name)
            yield 0.4
            self._report(window.current_page == name and pages[name].get_mapped(), f"page {name}")

            if name == "mirror":
                apps = pages[name].apps
                yield (lambda: apps.count or apps.error, 20)
                self._report(apps.count, "app list", apps.error or f"{apps.count} apps")
                pages[name].views.set_visible_child_name("apps")
                yield 0.5
                self._shot("mirror-apps")
                pages[name].views.set_visible_child_name("screen")
            elif name == "webcam":
                page = pages[name]
                yield (lambda: page.status or page.status_error, 15)
                self._report(page.status, "webcam status", page.status_error or page.status.hint)
                yield (lambda: page.cameras, 25)
                self._report(page.cameras, "camera list", f"{len(page.cameras)} cameras")
            elif name == "files":
                page = pages[name]
                yield (lambda: page.loaded[1] or page.error, 20)
                self._report(page.loaded[1] == "/sdcard/Download", "file listing",
                             page.error or f"{page.item_count} items in {page.path}")
            elif name == "clipboard":
                yield (lambda: pages["clipboard"].integrations, 15)
                self._report(pages[name].integrations, "integrations")
            elif name == "settings":
                yield (lambda: pages["settings"].deps, 15)
                self._report(pages[name].deps, "dependencies", f"{len(pages[name].deps)} checked")
            yield 0.4
            self._shot(name)

        window.show_page("mirror")
        session = ctx.start_mirror(
            stay_awake=False, turn_screen_off=False, clipboard_autosync=False, audio=False
        )
        if session is None:
            self._report(False, "mirror started", "scrcpy is not ready")
            return
        ok = yield (lambda: session.state != "starting", 25)
        self._report(session.state == "running", "mirror started", f"pid {session.pid}")
        yield 5
        self._report(session.state == "running", "mirror still running after 5 s")
        self._shot("mirror-session")
        ctx.stop_sessions()
        ok = yield (lambda: session.state == "exited" and not ctx.sessions, 6)
        self._report(ok, "mirror stopped")
        self._report(not self._problems, "no error messages", "; ".join(self._problems))
