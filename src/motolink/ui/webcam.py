"""Webcam page: virtual camera status, options and the camera session."""

from __future__ import annotations

from gi.repository import Adw, Gdk, Gtk

from ..context import AppContext
from ..services import scrcpy, webcam
from .widgets import (
    ChoiceRow,
    DeviceGate,
    DynamicGroup,
    button,
    group,
    icon_button,
    note,
    row,
    scroller,
)

_SIZES = ("1920x1080", "1280x720", "640x480")
_FPS = (30, 60)


def _area(size: str) -> tuple[int, int]:
    width, height = size.split("x")
    return int(width), int(height)


class WebcamPage(Adw.Bin):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self._ctx = ctx
        self.status: webcam.WebcamStatus | None = None
        self.status_error = ""
        self._status_busy = False
        self._loading_module = False
        self.cameras: list[scrcpy.Camera] = []
        self._cameras_serial = ""
        self._cameras_busy = False

        self._status_group = group("Virtual camera")
        self._status_group.set_header_suffix(
            icon_button("view-refresh-symbolic", "Check again", self.refresh_status)
        )
        self._status_rows = DynamicGroup(self._status_group)
        self._status_rows.set_rows([row("Checking")])

        options = group("Options")
        self._sink = ChoiceRow(ctx, "v4l2_device", "Virtual camera", (), mono=True, strict=True)
        self._facing = ChoiceRow(ctx, "cam_facing", "Phone camera", (("back", "Back"), ("front", "Front")))
        self._size = ChoiceRow(ctx, "cam_size", "Size", [(size, size) for size in _SIZES], mono=True)
        self._fps = ChoiceRow(ctx, "cam_fps", "Frame rate", [(30, "30 fps")], mono=True, strict=True)
        self._orientation = ChoiceRow(
            ctx, "cam_orientation", "Rotation", [(angle, f"{angle}°") for angle in (0, 90, 180, 270)], mono=True
        )
        self._preview = Adw.SwitchRow(title="Show a preview window")
        for item in (self._sink, self._facing, self._size, self._fps, self._orientation, self._preview):
            options.add(item)

        self._toggle = button("Start webcam", self._on_toggle, css=("pill", "suggested-action"))
        self._toggle.set_halign(Gtk.Align.CENTER)
        self._label_note = note("")
        self._label_note.set_justify(Gtk.Justification.CENTER)
        self._label_note.set_xalign(0.5)
        control = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        control.append(self._toggle)
        control.append(self._label_note)

        self.set_child(
            DeviceGate(
                ctx,
                scroller(control, self._status_group, options),
                "Connect a phone to use its camera as a webcam.",
                "camera-web-symbolic",
            )
        )
        self._sink.connect("notify::selected", self._update)
        ctx.connect("config-changed", self._on_config)
        ctx.connect("sessions-changed", self._update)
        ctx.connect("scrcpy-changed", self._on_context)
        ctx.connect("active-changed", self._on_context)
        self.connect("map", self._on_map)
        self._update()

    def _on_map(self, *_args: object) -> None:
        self.refresh_status()
        self._load_cameras()

    def _on_context(self, *_args: object) -> None:
        if self._ctx.serial != self._cameras_serial:
            self._cameras_serial = ""
            self.cameras = []
            self._update_modes()
        if self.get_mapped():
            self._load_cameras()
        self._update()

    # -- virtual camera ----------------------------------------------------

    def refresh_status(self) -> None:
        if self._status_busy:
            return
        self._status_busy = True
        webcam.status(self._on_status)

    def _on_status(self, status: webcam.WebcamStatus | None, error: Exception | None) -> None:
        self._status_busy = False
        self.status = status
        self.status_error = str(error) if error is not None else ""
        self._show_status()
        self._update()

    def _show_status(self) -> None:
        status = self.status
        if status is None:
            self._status_rows.set_rows(
                [row("Status could not be read", self.status_error, icon="dialog-warning-symbolic")]
            )
            return
        rows: list[Gtk.Widget] = []
        if status.module_loaded:
            state = "Loaded"
        elif status.module_installed:
            state = "Installed, not loaded"
        else:
            state = "Not installed"
        good = "object-select-symbolic" if status.module_loaded else "dialog-warning-symbolic"
        rows.append(row("v4l2loopback module", state, icon=good))
        for device in status.devices:
            item = row(device.name, device.path, mono_subtitle=True, icon="camera-web-symbolic")
            access = Gtk.Label(label="Writable" if device.writable else "Not writable")
            access.add_css_class("dim-label" if device.writable else "warning")
            item.add_suffix(access)
            rows.append(item)
        if not status.ready and (status.module_loaded or not status.module_installed):
            rows.append(row("What to do", status.hint, icon="dialog-information-symbolic"))
        if not status.module_loaded:
            command = row("Load it from a terminal", webcam.modprobe_command_text(), mono_subtitle=True)
            command.set_subtitle_selectable(True)
            command.add_suffix(icon_button("edit-copy-symbolic", "Copy command", self._copy_command))
            rows.append(command)
            load = row("Load it here", "Asks for your administrator password.")
            load_button = button("Loading…" if self._loading_module else "Load module", self._confirm_load)
            load_button.set_sensitive(status.module_installed and not self._loading_module)
            load.add_suffix(load_button)
            rows.append(load)
        self._status_rows.set_rows(rows)

        # Without a saved choice the first entry is used, so writable ones come first.
        devices = sorted(status.devices, key=lambda device: not device.writable)
        self._sink.set_choices([(d.path, d.path) for d in devices])

    def _copy_command(self) -> None:
        Gdk.Display.get_default().get_clipboard().set(webcam.modprobe_command_text())
        self._ctx.toast("Command copied")

    def _confirm_load(self) -> None:
        dialog = Adw.AlertDialog(
            heading="Load the virtual camera?",
            body="This runs the command below as administrator. The module stays loaded until you restart.",
        )
        command = Gtk.Label(label=webcam.modprobe_command_text().removeprefix("sudo "), wrap=True)
        command.add_css_class("mono")
        dialog.set_extra_child(command)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("load", "Load module")
        dialog.set_response_appearance("load", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response::load", lambda *_args: self._load_module())
        dialog.present(self.get_root())

    def _load_module(self) -> None:
        self._loading_module = True
        self._show_status()

        def done(_status: webcam.WebcamStatus | None, error: Exception | None) -> None:
            self._loading_module = False
            if error is not None:
                self._ctx.problem("The module was not loaded", error, getattr(error, "stderr_tail", ""))
            else:
                self._ctx.toast("Virtual camera module loaded")
            self._show_status()
            self.refresh_status()

        webcam.load_module_pkexec(done)

    # -- camera modes ------------------------------------------------------

    def _load_cameras(self) -> None:
        ctx = self._ctx
        if self._cameras_busy or not ctx.can_start or self._cameras_serial == ctx.serial:
            return
        serial = ctx.serial
        self._cameras_busy = True

        def done(cameras: list[scrcpy.Camera] | None, error: Exception | None) -> None:
            self._cameras_busy = False
            if serial != ctx.serial:
                if self.get_mapped():
                    self._load_cameras()
                return
            # Without the list the presets still work; scrcpy reports bad choices.
            self._cameras_serial = serial if error is None else ""
            self.cameras = cameras or []
            self._update_modes()

        scrcpy.list_cameras(ctx.manager.scrcpy_path, serial, done, ctx.manager.adb_path)

    def _on_config(self, _ctx: AppContext, key: str) -> None:
        if key == "cam_facing":
            self._update_modes()

    def _update_modes(self) -> None:
        """Offer only what the selected camera reports."""
        camera = next((c for c in self.cameras if c.facing == self._ctx.config.cam_facing), None)
        sizes, rates = list(_SIZES), [30]
        if camera is not None:
            width, height = _area(camera.native_size)
            sizes = [s for s in _SIZES if _area(s)[0] <= width and _area(s)[1] <= height] or [camera.native_size]
            rates = [fps for fps in _FPS if fps in camera.fps_list] or [30]
        self._size.set_choices([(size, size) for size in sizes])
        self._fps.set_choices([(fps, f"{fps} fps") for fps in rates])

    # -- session -----------------------------------------------------------

    def _selected_device(self) -> webcam.LoopbackDevice | None:
        devices = self.status.devices if self.status is not None else []
        return next((d for d in devices if d.path == self._sink.value), None)

    def _update(self, *_args: object) -> None:
        session = self._ctx.camera_session
        device = self._selected_device()
        self._sink.set_sensitive(device is not None)
        self._sink.set_subtitle(device.name if device is not None else "No virtual camera available")
        for name in ("suggested-action", "destructive-action"):
            self._toggle.remove_css_class(name)
        if session is not None:
            self._toggle.add_css_class("destructive-action")
            self._toggle.set_label("Stop webcam" if session.state == "running" else "Starting… press to stop")
            self._toggle.set_sensitive(True)
            sink = next((a.split("=", 1)[1] for a in session.argv if a.startswith("--v4l2-sink=")), "")
            devices = self.status.devices if self.status is not None else []
            device = next((d for d in devices if d.path == sink), device)
        else:
            self._toggle.add_css_class("suggested-action")
            self._toggle.set_label("Start webcam")
            self._toggle.set_sensitive(self._ctx.can_start and device is not None and device.writable)
        if device is None:
            text = "Load the virtual camera first."
        elif not device.writable:
            text = f"Your user cannot write to {device.path}."
        else:
            text = f"Video apps list the phone camera as “{device.name}”."
        self._label_note.set_label(text)

    def _on_toggle(self) -> None:
        session = self._ctx.camera_session
        if session is not None:
            self._ctx.manager.stop(session)
            return
        device = self._selected_device()
        if device is None:
            return
        self._ctx.start_camera(
            scrcpy.CameraOptions(
                facing=self._facing.value,
                size=self._size.value,
                fps=self._fps.value,
                orientation=self._orientation.value,
                v4l2_device=device.path,
                preview=self._preview.get_active(),
                video_bitrate=self._ctx.config.video_bitrate,
            )
        )
