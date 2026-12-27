"""Shared application state: services, active device, configuration and actions.

Views never talk to each other. They call methods here and listen to signals.
All methods must be called from the main thread.
"""

from __future__ import annotations

import dataclasses
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from gi.repository import Gio, GLib, GObject

from .services import clipboard, config, deps, proc, scrcpy
from .services.adb import Adb, Battery, Device, DeviceInfo, DevicePoller
from .services.files import FileService, Transfer
from .services.proc import CommandError

_log = logging.getLogger(__name__)

BATTERY_SECONDS = 15
SAVE_DELAY_MS = 300
WIFI_ADB_PORT = 5555
DEFAULT_SCREEN = (1080, 2400)
PREVIEW_CHARS = 80


@dataclass
class ClipboardResult:
    ok: bool
    text: str
    preview: str
    when: str


def _preview(text: str) -> str:
    line = " ".join(text[: PREVIEW_CHARS * 4].split())
    return line if len(line) <= PREVIEW_CHARS else line[: PREVIEW_CHARS - 1] + "…"


class AppContext(GObject.Object):
    __gsignals__ = {
        # The device list or the state of any device changed.
        "devices-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # Another device became active, or there is no active device any more.
        "active-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "info-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "scrcpy-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "sessions-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "config-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "clipboard-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # Some files reached the phone: (serial,)
        "uploaded": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "toast": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # (title, message, details)
        "problem": (GObject.SignalFlags.RUN_FIRST, None, (str, str, str)),
        "navigate": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self, app: Gio.Application) -> None:
        super().__init__()
        self.app = app
        self.config = config.load()
        self.adb = Adb()
        self.poller = DevicePoller(self.adb)
        self.files = FileService(self.adb)
        self.files.on_queue_idle = self._on_queue_idle
        self.transfers = Gio.ListStore(item_type=Transfer)

        self.active: Device | None = None
        self.info: DeviceInfo | None = None
        self.info_error = ""

        self.manager: scrcpy.SessionManager | None = None
        self.scrcpy_state = "checking"  # checking, ready, missing, broken
        self.scrcpy_error = ""

        self.clipboard_busy = False
        self.clipboard_results: dict[str, ClipboardResult] = {}

        self._preferred = ""
        self._save_timer = 0
        self._battery_timer = 0
        self._watch_timer = 0
        self._poll_error = ""
        self._window_visible = False
        self._scrcpy_check = 0
        self._info_cancellable: Gio.Cancellable | None = None
        self._upload_serials: set[str] = set()
        # serial -> receiver of the app-name listing that is running for it
        self._label_requests: dict[str, Callable[[dict[str, str]], None]] = {}
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self.poller.connect("devices-changed", self._on_devices_changed)
        self.poller.start()
        self._watch_timer = GLib.timeout_add_seconds(DevicePoller.INTERVAL_SECONDS, self._watch_poll_errors)
        self.reload_scrcpy()

    def shutdown(self) -> None:
        """Stop every child process before the application exits."""
        if self._closed:
            return
        self._closed = True
        self._flush_config()
        for name in ("_battery_timer", "_watch_timer"):
            if getattr(self, name):
                GLib.source_remove(getattr(self, name))
                setattr(self, name, 0)
        if self._info_cancellable is not None:
            self._info_cancellable.cancel()
        self.poller.stop()
        self.files.on_queue_idle = None
        self.files.cancel_all()
        # A cancelled download removes its partial file once adb has exited.
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and any(
            t.state in ("queued", "running") for t in self.transfers
        ):
            GLib.MainContext.default().iteration(False)
            time.sleep(0.01)
        if self.manager is not None:
            self.manager.stop_all()

    # -- messages ----------------------------------------------------------

    def toast(self, message: str) -> None:
        self.emit("toast", message)

    def problem(self, title: str, error: Exception | str, details: str = "") -> None:
        """Report a failure; the message is shown exactly as the service worded it."""
        if isinstance(error, CommandError) and error.cancelled:
            return
        self.emit("problem", title, str(error), details)

    def navigate(self, page: str) -> None:
        self.emit("navigate", page)

    # -- configuration -----------------------------------------------------

    def set_config(self, key: str, value: object) -> None:
        if getattr(self.config, key) == value:
            return
        setattr(self.config, key, value)
        if self._save_timer:
            GLib.source_remove(self._save_timer)
        self._save_timer = GLib.timeout_add(SAVE_DELAY_MS, self._save_config)
        self.emit("config-changed", key)

    def _save_config(self) -> bool:
        self._save_timer = 0
        try:
            config.save(self.config)
        except OSError as error:
            _log.error("Could not save settings: %s", error)
            if not self._closed:
                self.problem("Settings were not saved", str(error))
        return GLib.SOURCE_REMOVE

    def _flush_config(self) -> None:
        if self._save_timer:
            GLib.source_remove(self._save_timer)
            self._save_config()

    # -- devices -----------------------------------------------------------

    @property
    def serial(self) -> str:
        return self.active.serial if self.active is not None else ""

    @property
    def ready_devices(self) -> list[Device]:
        return [device for device in self.poller.devices if device.ready]

    @property
    def device_name(self) -> str:
        if self.info is not None and self.info.model:
            return self.info.model
        return (self.active.model or self.active.serial) if self.active is not None else ""

    @property
    def screen_size(self) -> tuple[int, int]:
        if self.info is not None and self.info.width and self.info.height:
            return self.info.width, self.info.height
        return DEFAULT_SCREEN

    def select_device(self, serial: str) -> None:
        self._preferred = ""
        for device in self.ready_devices:
            if device.serial == serial:
                self._set_active(device)

    def prefer_device(self, serial: str) -> None:
        """Make a device active as soon as it is connected."""
        self._preferred = serial
        self.poller.refresh_now()
        self._choose_active()

    def _on_devices_changed(self, _poller: DevicePoller) -> None:
        self._choose_active()
        self.emit("devices-changed")

    def _choose_active(self) -> None:
        ready = {device.serial: device for device in self.ready_devices}
        if self._preferred in ready:
            choice, self._preferred = ready[self._preferred], ""
        elif self.serial in ready:
            choice = ready[self.serial]
        else:
            by_cable = sorted(ready.values(), key=lambda device: device.transport != "USB")
            choice = by_cable[0] if by_cable else None
        self._set_active(choice)

    def _set_active(self, device: Device | None) -> None:
        previous, self.active = self.serial, device
        if self.serial == previous:
            return
        self.info = None
        self.info_error = ""
        self.emit("active-changed")
        self.emit("info-changed")
        self.refresh_info()
        self._update_battery_timer()

    def _watch_poll_errors(self) -> bool:
        # The poller is silent when its very first polls fail.
        message = str(self.poller.last_error or "")
        if message != self._poll_error:
            self._poll_error = message
            self.emit("devices-changed")
        return GLib.SOURCE_CONTINUE

    def refresh_info(self) -> None:
        if self._info_cancellable is not None:
            self._info_cancellable.cancel()
            self._info_cancellable = None
        serial = self.serial
        if not serial:
            return
        cancellable = self._info_cancellable = Gio.Cancellable()

        def done(info: DeviceInfo | None, error: Exception | None) -> None:
            if cancellable is not self._info_cancellable or serial != self.serial:
                return
            self._info_cancellable = None
            if error is None:
                self.info = info
            self.info_error = str(error) if error is not None else ""
            self.emit("info-changed")

        self.adb.device_info(serial, done, cancellable)

    def set_window_visible(self, visible: bool) -> None:
        if visible != self._window_visible:
            self._window_visible = visible
            self._update_battery_timer()
            if visible and self.info is not None:
                self._refresh_battery()

    def _update_battery_timer(self) -> None:
        wanted = self._window_visible and bool(self.serial) and not self._closed
        if wanted and not self._battery_timer:
            self._battery_timer = GLib.timeout_add_seconds(BATTERY_SECONDS, self._refresh_battery)
        elif not wanted and self._battery_timer:
            GLib.source_remove(self._battery_timer)
            self._battery_timer = 0

    def _refresh_battery(self) -> bool:
        serial = self.serial

        def done(battery: Battery | None, error: Exception | None) -> None:
            # A failure here means the phone is going away; the poller reports that.
            if error is None and serial == self.serial and self.info is not None:
                self.info.battery = battery
                self.emit("info-changed")

        if self.info is None:
            self.refresh_info()
        else:
            self.adb.battery(serial, done)
        return GLib.SOURCE_CONTINUE

    def connect_wireless(self, host: str, port: int, on_done: Callable[[bool], None], quiet: bool = False) -> None:
        """adb connect, then remember the address and make the device active."""

        def done(_result: object, error: Exception | None) -> None:
            if error is None:
                self.set_config("wireless_host", host)
                self.set_config("wireless_port", port)
                bare = host.strip("[]")
                self.prefer_device(f"[{bare}]:{port}" if ":" in bare else f"{bare}:{port}")
                self.toast(f"Connected to {host}:{port}")
            elif not quiet:
                self.problem("Could not connect", error)
            on_done(error is None)

        self.adb.connect(host, port, done)

    def switch_to_wifi(self, on_done: Callable[[bool], None]) -> None:
        """Restart adbd on the USB phone in TCP mode and connect to its address."""
        serial = self.serial
        if not serial:
            self.problem("Could not switch to Wi-Fi", "No phone is connected.")
            on_done(False)
            return

        def fail(message: Exception | str) -> None:
            self.problem("Could not switch to Wi-Fi", message)
            on_done(False)

        def informed(info: DeviceInfo | None, error: Exception | None) -> None:
            if error is not None:
                fail(error)
            elif not info.wifi_ip:
                fail("The phone has no Wi-Fi address. Connect it to the same network as this computer.")
            else:
                self.adb.tcpip(serial, WIFI_ADB_PORT, lambda _r, err: restarted(info.wifi_ip, err))

        def restarted(address: str, error: Exception | None) -> None:
            if error is not None:
                fail(error)
            else:
                GLib.timeout_add(2000, attempt, address, 1)

        def attempt(address: str, retries: int) -> bool:
            def connected(ok: bool) -> None:
                if ok or not retries:
                    on_done(ok)
                else:
                    GLib.timeout_add(2000, attempt, address, retries - 1)

            if not self._closed:
                self.connect_wireless(address, WIFI_ADB_PORT, connected, quiet=retries > 0)
            return GLib.SOURCE_REMOVE

        self.adb.device_info(serial, informed)

    def disconnect_active(self) -> None:
        device = self.active
        if device is None:
            return
        self.stop_sessions(device.serial)
        if device.transport == "USB":
            self.toast("Sessions stopped. To disconnect USB, unplug the cable or turn off USB debugging.")
            return

        def done(_result: object, error: Exception | None) -> None:
            if error is not None:
                self.problem("Could not disconnect", error)
            else:
                self.toast(f"Disconnected {device.serial}")
            self.poller.refresh_now()

        self.adb.disconnect(device.serial, done)

    # -- tools -------------------------------------------------------------

    def recheck_tools(self) -> None:
        if not self.adb.available:
            self.adb.path = proc.which("adb")
            self.adb.available = self.adb.path is not None
        self.poller.refresh_now()
        self.emit("devices-changed")
        self.reload_scrcpy()

    def reload_scrcpy(self) -> None:
        """Locate scrcpy and read its capabilities; running sessions are kept."""
        self._scrcpy_check += 1
        check = self._scrcpy_check
        path = deps.find_scrcpy(self.config.scrcpy_path)
        if path is None:
            self._set_scrcpy_state("missing")
            return
        self._set_scrcpy_state("checking")

        def detected(caps: scrcpy.Capabilities | None, error: Exception | None) -> None:
            if check != self._scrcpy_check or self._closed:
                return
            if error is not None:
                self._set_scrcpy_state("broken", str(error))
                return
            adb_path = self.adb.path or "/usr/bin/adb"
            if self.manager is None:
                self.manager = scrcpy.SessionManager(path, adb_path, caps)
                self.manager.device_present = lambda serial: any(
                    device.serial == serial for device in self.ready_devices
                )
                self.manager.connect("session-added", self._on_session_added)
                self.manager.connect("session-removed", lambda *_args: self.emit("sessions-changed"))
                self.manager.connect("session-failed", self._on_session_failed)
            else:
                self.manager.scrcpy_path = path
                self.manager.adb_path = adb_path
                self.manager.capabilities = caps
            self._set_scrcpy_state("ready")

        scrcpy.detect_capabilities(path, detected, self.adb.path or "/usr/bin/adb")

    def _set_scrcpy_state(self, state: str, error: str = "") -> None:
        self.scrcpy_state = state
        self.scrcpy_error = error
        self.emit("scrcpy-changed")

    # -- scrcpy sessions ---------------------------------------------------

    @property
    def can_start(self) -> bool:
        return self.active is not None and self.manager is not None and self.scrcpy_state == "ready"

    @property
    def sessions(self) -> list[scrcpy.Session]:
        return list(self.manager.sessions) if self.manager is not None else []

    @property
    def camera_session(self) -> scrcpy.Session | None:
        return next((s for s in self.sessions if s.kind == "camera"), None)

    def _on_session_added(self, _manager: scrcpy.SessionManager, session: scrcpy.Session) -> None:
        session.connect("changed", lambda *_args: self.emit("sessions-changed"))
        self.emit("sessions-changed")

    def _on_session_failed(
        self, _manager: scrcpy.SessionManager, session: scrcpy.Session, message: str
    ) -> None:
        self.problem(f"{session.title} stopped", message, session.stderr_tail)

    def mirror_options(self, **overrides: object) -> scrcpy.MirrorOptions:
        cfg = self.config
        options = scrcpy.MirrorOptions(
            resolution_cap=cfg.resolution_cap,
            max_fps=cfg.max_fps,
            video_bitrate=cfg.video_bitrate,
            video_codec=cfg.video_codec,
            audio=cfg.audio,
            stay_awake=cfg.stay_awake,
            turn_screen_off=cfg.turn_screen_off,
            clipboard_autosync=cfg.clipboard_autosync,
            window_title=self.device_name,
        )
        return dataclasses.replace(options, **overrides)

    def display_options(self) -> scrcpy.VirtualDisplayOptions:
        cfg = self.config
        return scrcpy.VirtualDisplayOptions(
            width=cfg.vd_width,
            height=cfg.vd_height,
            dpi=cfg.vd_dpi,
            max_fps=cfg.max_fps,
            video_bitrate=cfg.video_bitrate,
            video_codec=cfg.video_codec,
            audio=cfg.audio,
        )

    def _ensure_can_start(self) -> bool:
        if not self.can_start:
            self.toast("Connect a phone first" if self.active is None else "scrcpy is not ready")
        return self.can_start

    def start_mirror(self, **overrides: object) -> scrcpy.Session | None:
        if not self._ensure_can_start():
            return None
        return self.manager.start_mirror(self.serial, self.mirror_options(**overrides), self.screen_size)

    def start_desktop(self) -> scrcpy.Session | None:
        if not self._ensure_can_start():
            return None
        return self.manager.start_desktop(self.serial, self.display_options())

    def start_camera(self, options: scrcpy.CameraOptions) -> scrcpy.Session | None:
        if not self._ensure_can_start():
            return None
        return self.manager.start_camera(self.serial, options)

    def start_app(self, package: str, title: str) -> None:
        if not self._ensure_can_start():
            return

        def opened(_session: scrcpy.Session, how: str) -> None:
            if how == "virtual-display":
                self.toast(f"{title} opened in its own window")
            else:
                self.toast(f"{title} opened on the phone and mirrored: no separate display available")

        self.manager.start_app(
            self.serial,
            package,
            self.display_options(),
            self.mirror_options(),
            self.screen_size,
            self.adb.start_app,
            opened,
            title,
        )

    def stop_sessions(self, serial: str = "") -> None:
        if self.manager is not None:
            self.manager.cancel_pending(serial)
        for session in self.sessions:
            if not serial or session.serial == serial:
                self.manager.stop(session)

    def app_labels(self, serial: str) -> dict[str, str]:
        return scrcpy.load_label_cache(serial)

    def fetch_app_labels(self, serial: str, on_done: Callable[[dict[str, str]], None]) -> bool:
        """Read real app names in the background; False if scrcpy is not ready.

        Only one listing per phone runs at a time: a request made meanwhile
        takes over its result, and the earlier on_done is dropped.
        Failures are only logged: the list keeps the names guessed from packages.
        """
        if self.manager is None or self.scrcpy_state != "ready":
            return False

        running = serial in self._label_requests
        self._label_requests[serial] = on_done
        if running:
            return True

        def done(labels: dict[str, str] | None, error: Exception | None) -> None:
            receiver = self._label_requests.pop(serial)
            if self._closed:
                return
            if error is not None:
                _log.info("Could not read app names: %s", error)
            else:
                receiver(labels)

        self.manager.list_apps(serial, done)
        return True

    # -- clipboard ---------------------------------------------------------

    def _finish_clipboard(self, direction: str, text: str | None, error: Exception | None) -> None:
        self.clipboard_busy = False
        when = time.strftime("%H:%M:%S")
        if error is not None:
            self.clipboard_results[direction] = ClipboardResult(False, str(error), "", when)
            title = "Clipboard was not sent" if direction == "push" else "Clipboard was not read"
            self.problem(title, error)
        else:
            count = f"{len(text)} character" + ("" if len(text) == 1 else "s")
            done = "sent to phone" if direction == "push" else "copied from phone"
            self.clipboard_results[direction] = ClipboardResult(True, f"{count} {done}", _preview(text), when)
            self.toast(f"Clipboard {done} ({count})")
        self.emit("clipboard-changed")

    def _begin_clipboard(self) -> bool:
        if self.clipboard_busy or not self._ensure_can_start():
            return False
        self.clipboard_busy = True
        self.emit("clipboard-changed")
        return True

    def push_clipboard(self) -> None:
        if not self._begin_clipboard():
            return
        serial = self.serial

        def read(text: str | None, error: Exception | None) -> None:
            if error is None and not text:
                error = CommandError("The computer's clipboard is empty or holds no text.")
            if error is not None:
                self._finish_clipboard("push", None, error)
                return
            self.manager.push_clipboard(
                serial, text, lambda _ok, err: self._finish_clipboard("push", text, err)
            )

        clipboard.get_text(read)

    def pull_clipboard(self) -> None:
        if not self._begin_clipboard():
            return

        def pulled(text: str | None, error: Exception | None) -> None:
            if error is not None:
                self._finish_clipboard("pull", None, error)
                return
            clipboard.set_text(text, lambda _ok, err: self._finish_clipboard("pull", text, err))

        self.manager.pull_clipboard(self.serial, pulled)

    # -- transfers ---------------------------------------------------------

    def upload(self, serial: str, local_paths: list[str], remote_dir: str) -> None:
        self._upload_serials.add(serial)
        self.transfers.splice(0, 0, self.files.push(serial, local_paths, remote_dir))

    def download(self, serial: str, remote_paths: list[str]) -> None:
        self.transfers.splice(0, 0, self.files.pull(serial, remote_paths, self.config.download_dir))

    def clear_finished_transfers(self) -> None:
        for position in reversed(range(len(self.transfers))):
            if self.transfers[position].state not in ("queued", "running"):
                self.transfers.remove(position)

    def _on_queue_idle(self, ok: int, failed: int) -> None:
        uploads, self._upload_serials = self._upload_serials, set()
        for serial in uploads:
            self.emit("uploaded", serial)
        if not ok and not failed:
            return  # everything was cancelled
        parts = []
        if ok:
            parts.append(f"{ok} completed")
        if failed:
            parts.append(f"{failed} failed")
        summary = ", ".join(parts)
        self.toast(f"File transfers: {summary}")
        notification = Gio.Notification.new("File transfers finished")
        notification.set_body(summary)
        notification.set_default_action("app.show-files")
        self.app.send_notification("transfers", notification)
