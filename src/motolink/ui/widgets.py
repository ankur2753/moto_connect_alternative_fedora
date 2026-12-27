"""Small building blocks shared by the views."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from gi.repository import Adw, GLib, Gtk, Pango

from ..context import AppContext

Choice = tuple[object, str]


def mono_label(text: str = "", *, selectable: bool = False) -> Gtk.Label:
    label = Gtk.Label(label=text, selectable=selectable, ellipsize=Pango.EllipsizeMode.END, xalign=1)
    label.add_css_class("mono")
    return label


def note(text: str) -> Gtk.Label:
    label = Gtk.Label(label=text, wrap=True, xalign=0)
    label.add_css_class("dim-small")
    return label


def group(title: str = "", description: str = "") -> Adw.PreferencesGroup:
    return Adw.PreferencesGroup(
        title=GLib.markup_escape_text(title), description=GLib.markup_escape_text(description)
    )


def row(title: str, subtitle: str = "", *, icon: str = "", mono_subtitle: bool = False) -> Adw.ActionRow:
    """An action row that shows its texts literally, never as markup."""
    result = Adw.ActionRow(use_markup=False)
    result.set_title(title)
    result.set_subtitle(subtitle)
    if icon:
        result.add_prefix(Gtk.Image.new_from_icon_name(icon))
    if mono_subtitle:
        result.add_css_class("mono-subtitle")
    return result


def button(
    label: str,
    on_click: Callable[[], object],
    *,
    icon: str = "",
    css: Sequence[str] = (),
    tooltip: str = "",
) -> Gtk.Button:
    result = Gtk.Button(valign=Gtk.Align.CENTER)
    if icon and label:
        result.set_child(Adw.ButtonContent(icon_name=icon, label=label))
    elif icon:
        result.set_icon_name(icon)
    else:
        result.set_label(label)
    if tooltip:
        result.set_tooltip_text(tooltip)
    for name in css:
        result.add_css_class(name)
    result.connect("clicked", lambda _button: on_click())
    return result


def icon_button(icon: str, tooltip: str, on_click: Callable[[], object]) -> Gtk.Button:
    return button("", on_click, icon=icon, css=("flat",), tooltip=tooltip)


def scroller(*children: Gtk.Widget) -> Gtk.ScrolledWindow:
    """A clamped, scrolling column."""
    box = Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL,
        spacing=24,
        margin_top=24,
        margin_bottom=24,
        margin_start=12,
        margin_end=12,
    )
    for child in children:
        box.append(child)
    clamp = Adw.Clamp(maximum_size=680, child=box)
    return Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=clamp)


def compact_status(icon: str, title: str, text: str) -> Adw.StatusPage:
    """A status page for use inside a scroller, where it would shrink to nothing."""
    page = Adw.StatusPage(icon_name=icon, title=title, description=GLib.markup_escape_text(text))
    page.add_css_class("compact")
    page.set_size_request(-1, 230)
    return page


def clear_listbox(listbox: Gtk.ListBox) -> None:
    while (child := listbox.get_first_child()) is not None:
        listbox.remove(child)


class ValueRow(Adw.ActionRow):
    """Label on the left, monospace value on the right."""

    def __init__(self, title: str) -> None:
        super().__init__(use_markup=False)
        self.set_title(title)
        self._value = mono_label("-", selectable=True)
        self.add_suffix(self._value)

    def set_value(self, value: str) -> None:
        if value != self._value.get_label():
            self._value.set_label(value or "-")


class DynamicGroup:
    """Replaceable rows inside an Adw.PreferencesGroup."""

    def __init__(self, parent: Adw.PreferencesGroup) -> None:
        self._parent = parent
        self._rows: list[Gtk.Widget] = []

    def set_rows(self, rows: list[Gtk.Widget]) -> None:
        for old in self._rows:
            self._parent.remove(old)
        self._rows = rows
        for new in rows:
            self._parent.add(new)


class ChoiceRow(Adw.ComboRow):
    """A combo row bound to one configuration key.

    An unlisted saved value is offered as an extra choice, unless strict is set:
    then the first choice is shown and used, and the saved value is left alone.
    """

    def __init__(
        self,
        ctx: AppContext,
        key: str,
        title: str,
        choices: Sequence[Choice],
        *,
        subtitle: str = "",
        mono: bool = False,
        strict: bool = False,
    ) -> None:
        super().__init__(use_markup=False)
        self.set_title(title)
        self.set_subtitle(subtitle)
        if mono:
            self.add_css_class("mono-value")
        self._ctx = ctx
        self._key = key
        self._strict = strict
        self._updating = False
        self._choices: list[Choice] = []
        self.set_choices(choices)
        self.connect("notify::selected", self._on_selected)
        ctx.connect("config-changed", self._on_config)

    @property
    def value(self) -> object:
        index = self.get_selected()
        return self._choices[index][0] if index < len(self._choices) else None

    def set_choices(self, choices: Sequence[Choice]) -> None:
        choices = list(choices)
        saved = getattr(self._ctx.config, self._key)
        values = [value for value, _label in choices]
        if saved not in values and not self._strict:
            choices.append((saved, str(saved)))
            values.append(saved)
        self._updating = True
        if choices != self._choices:
            self._choices = choices
            self.set_model(Gtk.StringList.new([label for _value, label in choices]))
        if choices:
            self.set_selected(values.index(saved) if saved in values else 0)
        self._updating = False

    def _on_selected(self, *_args: object) -> None:
        if not self._updating and self.value is not None:
            self._ctx.set_config(self._key, self.value)

    def _on_config(self, _ctx: AppContext, key: str) -> None:
        if key == self._key and self.value != getattr(self._ctx.config, key):
            self.set_choices(self._choices)


def toggle_row(ctx: AppContext, key: str, title: str, subtitle: str = "") -> Adw.SwitchRow:
    """A switch row bound to one boolean configuration key."""
    result = Adw.SwitchRow(use_markup=False)
    result.set_title(title)
    result.set_subtitle(subtitle)
    result.set_active(getattr(ctx.config, key))
    result.connect("notify::active", lambda *_args: ctx.set_config(key, result.get_active()))

    def on_config(_ctx: AppContext, changed: str) -> None:
        if changed == key:
            result.set_active(getattr(ctx.config, key))

    ctx.connect("config-changed", on_config)
    return result


def number_row(ctx: AppContext, key: str, title: str, low: int, high: int, step: int) -> Adw.SpinRow:
    """A spin row bound to one integer configuration key."""
    adjustment = Gtk.Adjustment(
        lower=low, upper=high, step_increment=step, page_increment=step * 10, value=getattr(ctx.config, key)
    )
    result = Adw.SpinRow(use_markup=False, adjustment=adjustment, numeric=True)
    result.set_title(title)
    result.add_css_class("mono-value")
    result.connect("notify::value", lambda *_args: ctx.set_config(key, int(result.get_value())))
    return result


def entry_row(title: str, text: str = "", purpose: Gtk.InputPurpose = Gtk.InputPurpose.FREE_FORM) -> Adw.EntryRow:
    result = Adw.EntryRow(use_markup=False, input_purpose=purpose)
    result.set_title(title)
    result.set_text(text)
    result.add_css_class("mono-value")
    result.connect("changed", lambda entry: entry.remove_css_class("error"))
    return result


def parse_port(text: str) -> int | None:
    text = text.strip()
    if not (text.isascii() and text.isdigit()) or len(text) > 5:
        return None
    return int(text) if 1 <= int(text) <= 65535 else None


class DeviceGate(Gtk.Stack):
    """Shows content while a phone is ready and an explanation otherwise."""

    def __init__(self, ctx: AppContext, content: Gtk.Widget, purpose: str, icon: str) -> None:
        super().__init__(vexpand=True, vhomogeneous=False, hhomogeneous=False)
        self._ctx = ctx
        self._purpose = purpose
        setup = button("Connection setup", lambda: ctx.navigate("device"), css=("pill",))
        setup.set_halign(Gtk.Align.CENTER)
        self._status = Adw.StatusPage(icon_name=icon, title="No phone connected", child=setup)
        self.add_named(self._status, "empty")
        self.add_named(content, "content")
        ctx.connect("devices-changed", self._update)
        ctx.connect("active-changed", self._update)
        self._update()

    def _update(self, *_args: object) -> None:
        waiting = next((d for d in self._ctx.poller.devices if not d.ready), None)
        text = waiting.state_hint() if waiting is not None else self._purpose
        self._status.set_description(GLib.markup_escape_text(text))
        self.set_visible_child_name("content" if self._ctx.active is not None else "empty")


def output_view(text: str) -> Gtk.Widget:
    """Scrollable monospace command output for dialogs."""
    label = Gtk.Label(label=text, selectable=True, wrap=True, xalign=0, wrap_mode=Pango.WrapMode.WORD_CHAR)
    label.add_css_class("mono")
    label.add_css_class("dim-small")
    # A dialog focuses the label first, which would select all of it.
    label.connect("map", lambda _label: GLib.idle_add(lambda: label.select_region(0, 0)))
    return Gtk.ScrolledWindow(
        child=label,
        hscrollbar_policy=Gtk.PolicyType.NEVER,
        propagate_natural_height=True,
        max_content_height=260,
    )
