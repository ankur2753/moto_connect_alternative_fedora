"""Asynchronous subprocess execution on the GLib main loop (argv lists only, never a shell)."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from typing import Any

from gi.repository import Gio, GLib

Callback = Callable[[Any, Exception | None], None]


class CommandError(Exception):
    """A command could not be run, failed, timed out or was cancelled."""

    def __init__(
        self,
        message: str,
        argv: Sequence[str] = (),
        status: int | None = None,
        stderr: str = "",
        *,
        timed_out: bool = False,
        cancelled: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.argv = list(argv)
        self.status = status
        self.stderr = stderr
        self.timed_out = timed_out
        self.cancelled = cancelled


def which(name: str) -> str | None:
    return shutil.which(name)


def deliver(callback: Callback, result: Any, error: Exception | None) -> None:
    """Call callback(result, error) from the main loop on its next iteration."""

    def _run(*_args: object) -> bool:
        callback(result, error)
        return GLib.SOURCE_REMOVE

    source = GLib.idle_source_new()
    source.set_priority(GLib.PRIORITY_DEFAULT)
    source.set_callback(_run)
    source.attach(GLib.MainContext.get_thread_default())


def make_launcher(flags: Gio.SubprocessFlags, env: dict[str, str] | None = None) -> Gio.SubprocessLauncher:
    launcher = Gio.SubprocessLauncher.new(flags)
    for key, value in (env or {}).items():
        launcher.setenv(key, value, True)
    return launcher


def error_summary(argv: Sequence[str], status: int | None, stdout: str, stderr: str) -> str:
    """A short human readable description of a failed command."""
    name = argv[0].rsplit("/", 1)[-1] if argv else "command"
    for text in (stderr, stdout):
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            return f"{name}: {lines[-1][:300]}"
    return f"{name} failed with exit status {status}"


def run_async(
    argv: list[str],
    callback: Callback,
    *,
    timeout: float = 15.0,
    stdin_text: str | None = None,
    cancellable: Gio.Cancellable | None = None,
    env: dict[str, str] | None = None,
    capture_output: bool = True,
) -> None:
    """Run argv; callback((stdout, stderr), None) or callback(None, CommandError).

    env entries are added on top of the current environment. With
    capture_output=False the output is discarded, which is required for
    programs that fork into the background and would keep a pipe open.
    """
    argv = [str(arg) for arg in argv]
    if cancellable is not None and cancellable.is_cancelled():
        deliver(callback, None, CommandError("Cancelled", argv, cancelled=True))
        return

    flags = (
        Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
        if capture_output
        else Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE
    )
    if stdin_text is not None:
        flags |= Gio.SubprocessFlags.STDIN_PIPE
    try:
        process = make_launcher(flags, env).spawnv(argv)
    except (GLib.Error, TypeError, ValueError) as exc:
        reason = getattr(exc, "message", str(exc))
        deliver(callback, None, CommandError(f"Could not start {argv[0] if argv else 'command'}: {reason}", argv))
        return

    internal = Gio.Cancellable()
    state = {"timed_out": False, "cancelled": False}

    def _abort(key: str) -> None:
        state[key] = True
        process.force_exit()
        internal.cancel()

    def _on_timeout(*_args: object) -> bool:
        _abort("timed_out")
        return GLib.SOURCE_REMOVE

    timer = GLib.timeout_source_new(max(1, int(timeout * 1000)))
    timer.set_callback(_on_timeout)
    timer.attach(GLib.MainContext.get_thread_default())
    handler = cancellable.connect(lambda *_args: _abort("cancelled")) if cancellable is not None else 0

    def _done(proc: Gio.Subprocess, res: Gio.AsyncResult) -> None:
        timer.destroy()
        if handler:
            cancellable.disconnect(handler)
        out = err = ""
        failure: str | None = None
        try:
            _ok, out_bytes, err_bytes = proc.communicate_finish(res)
            out = out_bytes.get_data().decode("utf-8", "replace") if out_bytes and out_bytes.get_size() else ""
            err = err_bytes.get_data().decode("utf-8", "replace") if err_bytes and err_bytes.get_size() else ""
        except GLib.Error as exc:
            failure = exc.message
        if state["cancelled"]:
            callback(None, CommandError("Cancelled", argv, stderr=err, cancelled=True))
        elif state["timed_out"]:
            message = f"{argv[0].rsplit('/', 1)[-1]} timed out after {timeout:g} s"
            callback(None, CommandError(message, argv, stderr=err, timed_out=True))
        elif failure is not None:
            process.force_exit()
            callback(None, CommandError(failure, argv, stderr=err))
        elif not proc.get_successful():
            status = proc.get_exit_status() if proc.get_if_exited() else -proc.get_term_sig()
            callback(None, CommandError(error_summary(argv, status, out, err), argv, status, err or out))
        else:
            callback((out, err), None)

    stdin = None if stdin_text is None else GLib.Bytes.new(stdin_text.encode("utf-8"))
    process.communicate_async(stdin, internal, _done)


def run_sync(
    argv: list[str],
    *,
    timeout: float = 15.0,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Blocking variant for tests and scripts. Never call it from the UI."""
    context = GLib.MainContext.new()
    context.push_thread_default()
    try:
        loop = GLib.MainLoop.new(context, False)
        box: list[tuple[Any, Exception | None]] = []

        def _finish(result: Any, error: Exception | None) -> None:
            box.append((result, error))
            loop.quit()

        run_async(argv, _finish, timeout=timeout, stdin_text=stdin_text, env=env)
        loop.run()
    finally:
        context.pop_thread_default()
    result, error = box[0]
    if error is not None:
        raise error
    return result
