"""The local Wayland clipboard through wl-clipboard."""

from __future__ import annotations

from gi.repository import Gio

from . import proc
from .proc import Callback, CommandError

_EMPTY_MARKERS = ("Nothing is copied", "No selection", "No suitable type of content copied")
_MISSING = "wl-clipboard is not installed (sudo dnf install wl-clipboard)"


def available() -> bool:
    return proc.which("wl-copy") is not None and proc.which("wl-paste") is not None


def get_text(callback: Callback, cancellable: Gio.Cancellable | None = None) -> None:
    """Result is the clipboard text, or "" when it is empty or holds no text."""
    path = proc.which("wl-paste")
    if path is None:
        proc.deliver(callback, None, CommandError(_MISSING))
        return

    def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
        if error is None:
            callback(result[0], None)
        elif isinstance(error, CommandError) and any(marker in error.stderr for marker in _EMPTY_MARKERS):
            callback("", None)
        else:
            callback(None, error)

    argv = [path, "--no-newline", "--type", "text/plain"]
    proc.run_async(argv, _done, timeout=5, cancellable=cancellable)


def set_text(text: str, callback: Callback, cancellable: Gio.Cancellable | None = None) -> None:
    """Result is True once wl-copy has taken ownership of the clipboard."""
    path = proc.which("wl-copy")
    if path is None:
        proc.deliver(callback, None, CommandError(_MISSING))
        return

    def _done(_result: tuple[str, str] | None, error: Exception | None) -> None:
        callback(None if error else True, error)

    # wl-copy forks a server that would hold any output pipe open.
    proc.run_async([path], _done, timeout=5, stdin_text=text, cancellable=cancellable, capture_output=False)
