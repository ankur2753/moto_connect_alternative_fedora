"""Clipboard & Sync page: push, pull, autosync and GSConnect status."""

from __future__ import annotations

from gi.repository import Adw, Gtk

from ..context import AppContext
from ..services import clipboard, integrations
from .widgets import DynamicGroup, button, compact_status, group, icon_button, note, row, scroller, toggle_row

_AUTOSYNC_NOTE = (
    "Text copied on the phone reaches this computer automatically while a mirror window is open. "
    "Text copied on this computer is sent when you paste in that window, or with Push clipboard to phone."
)
_PAIR_NOTE = (
    "Install the KDE Connect app on the phone and pair it in the GSConnect settings while both are on the "
    "same network. Notifications, SMS, clipboard and file sharing then work with USB debugging turned off."
)


class ClipboardPage(Adw.Bin):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self._ctx = ctx
        self.integrations: integrations.IntegrationStatus | None = None
        self._querying = False

        self._empty = compact_status(
            "edit-paste-symbolic", "No phone connected", "Connect a phone to send or read its clipboard."
        )

        self._group = group("Clipboard", "Plain text only. The phone must be unlocked.")
        self._push, self._push_button = self._action_row(
            "Push clipboard to phone", "document-send-symbolic", "Push", ctx.push_clipboard
        )
        self._pull, self._pull_button = self._action_row(
            "Pull clipboard from phone", "document-save-symbolic", "Pull", ctx.pull_clipboard
        )
        self._missing = row(
            "wl-clipboard is not installed", "sudo dnf install wl-clipboard",
            icon="dialog-warning-symbolic", mono_subtitle=True,
        )
        self._missing.set_subtitle_selectable(True)
        for item in (self._missing, self._push, self._pull):
            self._group.add(item)

        sync = group("Background sync")
        sync.add(toggle_row(ctx, "clipboard_autosync", "Sync while mirroring", "Applies to the next mirror session."))
        sync_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        sync_box.append(sync)
        sync_box.append(note(_AUTOSYNC_NOTE))

        self._integrations = group("Integrations")
        self._integrations.set_header_suffix(icon_button("view-refresh-symbolic", "Check again", self.refresh))
        self._rows = DynamicGroup(self._integrations)
        self._rows.set_rows([row("Checking")])
        integration_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        integration_box.append(self._integrations)
        integration_box.append(note(_PAIR_NOTE))

        self.set_child(scroller(self._empty, self._group, sync_box, integration_box))
        for name in ("active-changed", "scrcpy-changed", "clipboard-changed"):
            ctx.connect(name, self._update)
        self.connect("map", self._on_map)
        self._update()

    @staticmethod
    def _action_row(title: str, icon: str, label: str, action) -> tuple[Adw.ActionRow, Gtk.Button]:
        result = row(title, "Not used yet", icon=icon)
        trigger = button(label, action)
        result.add_suffix(trigger)
        return result, trigger

    def _on_map(self, *_args: object) -> None:
        self._update()
        self.refresh()

    def _update(self, *_args: object) -> None:
        ctx = self._ctx
        connected = ctx.active is not None
        installed = clipboard.available()
        self._empty.set_visible(not connected)
        self._group.set_visible(connected)
        self._missing.set_visible(not installed)
        for direction, item, trigger in (
            ("push", self._push, self._push_button),
            ("pull", self._pull, self._pull_button),
        ):
            trigger.set_sensitive(ctx.can_start and installed and not ctx.clipboard_busy)
            result = ctx.clipboard_results.get(direction)
            if result is not None:
                preview = f"\n{result.preview}" if result.preview else ""
                item.set_subtitle(f"{result.when}  {result.text}{preview}")

    # -- integrations ------------------------------------------------------

    def refresh(self) -> None:
        if not self._querying:
            self._querying = True
            integrations.query(self._on_status)

    def _on_status(self, status: integrations.IntegrationStatus, _error: Exception | None) -> None:
        self._querying = False
        self.integrations = status

        def state_row(title: str, good: bool, text: str) -> Adw.ActionRow:
            return row(title, text, icon="object-select-symbolic" if good else "dialog-information-symbolic")

        if not status.gsconnect_installed:
            text = "Not installed. Run: sudo dnf install gnome-shell-extension-gsconnect"
        else:
            text = "Installed and enabled" if status.gsconnect_enabled else "Installed, but not enabled in Extensions"
        rows: list[Gtk.Widget] = [state_row("GSConnect extension", status.gsconnect_enabled, text)]
        for device in status.gsconnect_devices:
            if device.paired:
                state = "Paired, connected" if device.connected else "Paired, not connected"
                rows.append(row(device.name or device.id, state, icon="phone-symbolic"))
        if status.gsconnect_enabled and not any(d.paired for d in status.gsconnect_devices):
            rows.append(row("No paired phones", icon="phone-symbolic"))
        rows.append(
            state_row("KDE Connect command line tool", status.kdeconnect_cli,
                      "Installed" if status.kdeconnect_cli else "Not installed, not needed with GSConnect")
        )
        settings = row("GSConnect settings", "Pair a phone and choose what it may do.")
        opener = button("Open", self._open_settings)
        opener.set_sensitive(status.gsconnect_installed)
        settings.add_suffix(opener)
        rows.append(settings)
        self._rows.set_rows(rows)

    def _open_settings(self) -> None:
        if not integrations.open_gsconnect_settings():
            self._ctx.problem("GSConnect settings", "GSConnect settings could not be opened.")
