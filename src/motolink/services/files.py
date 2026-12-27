"""Phone file browsing and queued push/pull transfers."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import threading
from collections import deque
from collections.abc import Callable, Container
from dataclasses import dataclass

from gi.repository import Gio, GLib, GObject

from . import proc
from .adb import Adb
from .proc import Callback, CommandError

PHONE_SHORTCUTS = [
    ("Download", "/sdcard/Download"),
    ("Camera", "/sdcard/DCIM/Camera"),
    ("Pictures", "/sdcard/Pictures"),
    ("Documents", "/sdcard/Documents"),
]

_LS_RE = re.compile(
    r"^(?P<mode>[bcdlps-][rwxsStT-]{9})[.+@]?\s+\d+\s+\S+\s+\S+\s+"
    r"(?:(?P<size>\d+)|\d+,\s*\d+)\s+"
    r"(?P<mtime>\d{4}-\d\d-\d\d \d\d:\d\d(?::\d\d(?:\.\d+)?(?: [+-]\d{4})?)?) "
    r"(?P<name>.+)$"
)
_PROGRESS_RE = re.compile(r"\[\s*(\d{1,3})%\]")
_POLL_MS = 300
_STALL_SECONDS = 300


@dataclass
class FileEntry:
    name: str
    path: str
    is_dir: bool
    size: int
    mtime: str
    is_link: bool


def _sort_key(entry: FileEntry) -> tuple[bool, str, str]:
    return (not entry.is_dir, entry.name.casefold(), entry.name)


def parse_ls(text: str, parent: str) -> list[FileEntry]:
    """Parse toybox `ls -la`. Symlinks have is_dir False; FileService.list_dir resolves them."""
    base = parent.rstrip("/")
    entries: list[FileEntry] = []
    for line in text.split("\n"):
        match = _LS_RE.match(line.removesuffix("\r"))
        if not match:
            continue
        kind = match["mode"][0]
        name = match["name"]
        if kind == "l":
            name = name.split(" -> ", 1)[0]
        if name in (".", ".."):
            continue
        entries.append(
            FileEntry(
                name=name,
                path=f"{base}/{name}",
                is_dir=kind == "d",
                size=int(match["size"] or 0),
                mtime=match["mtime"],
                is_link=kind == "l",
            )
        )
    return sorted(entries, key=_sort_key)


def human_size(n: int) -> str:
    if n < 1024:
        return f"{max(n, 0)} B"
    value = float(n)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024
        if value < 1023.95 or unit == "TB":
            break
    return f"{value:.1f} {unit}"


def unique_local_path(directory: str, name: str, taken: Container[str] = ()) -> str:
    """A path in directory that neither exists nor is in taken, numbered if needed."""
    stem, extension = os.path.splitext(name)
    candidate = os.path.join(directory, name)
    counter = 0
    while os.path.lexists(candidate) or candidate in taken:
        counter += 1
        candidate = os.path.join(directory, f"{stem} ({counter}){extension}")
    return candidate


def parse_progress(line: str) -> int | None:
    matches = _PROGRESS_RE.findall(line)
    return min(int(matches[-1]), 100) if matches else None


def _local_size(path: str) -> int:
    """Total size in bytes of a file or directory tree; raises OSError if path is missing."""
    info = os.stat(path)
    if not os.path.isdir(path):
        return info.st_size
    total = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += os.stat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def _size_in_thread(path: str, callback: Callback) -> None:
    """Run _local_size off the main loop; callback(size, OSError | None) runs on it."""

    def run() -> None:
        try:
            result = (_local_size(path), None)
        except OSError as exc:
            result = (0, exc)

        def deliver() -> bool:
            callback(*result)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(deliver)

    threading.Thread(target=run, name="motolink-size", daemon=True).start()


def _size_args(path: str) -> list[str]:
    return ["find", "-L", shlex.quote(path), "-type", "f", "-exec", "stat", "-c", "%s", "{}", "+"]


def _sum_sizes(text: str) -> int:
    return sum(int(line) for line in text.split() if line.isdigit())


class Transfer(GObject.Object):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    kind = GObject.Property(type=str, default="push")
    source = GObject.Property(type=str, default="")
    dest = GObject.Property(type=str, default="")
    name = GObject.Property(type=str, default="")
    progress = GObject.Property(type=int, default=0, minimum=0, maximum=100)
    state = GObject.Property(type=str, default="queued")
    error = GObject.Property(type=str, default="")

    def __init__(self, serial: str, kind: str, source: str, dest: str, name: str) -> None:
        super().__init__(kind=kind, source=source, dest=dest, name=name)
        self.serial = serial


class _Job:
    """State of the one running transfer."""

    def __init__(self, transfer: Transfer) -> None:
        self.transfer = transfer
        self.cancellable = Gio.Cancellable()
        self.process: Gio.Subprocess | None = None
        self.total = 0
        self.last_size = -1
        self.last_activity = GLib.get_monotonic_time()
        self.output: deque[str] = deque(maxlen=20)
        self.open_streams = 0
        self.exited = False
        self.adb_reports_progress = False
        self.poll_source = 0
        self.polling = False
        self.stalled = False
        self.created_dest = False
        self.finished = False


class FileService:
    """Transfers run one at a time in FIFO order.

    Set on_queue_idle to a callable(ok: int, failed: int); it is called once each
    time the queue drains. Cancelled transfers are counted in neither number, so
    both are 0 when everything was cancelled. A push
    replaces a same-named file on the phone; a pull never overwrites a local one.
    """

    def __init__(self, adb: Adb) -> None:
        self.adb = adb
        self.on_queue_idle: Callable[[int, int], None] | None = None
        self._queue: deque[Transfer] = deque()
        self._job: _Job | None = None
        self._scheduled = False
        self._busy = False
        self._ok = 0
        self._failed = 0

    # Listing

    def list_dir(
        self, serial: str, path: str, callback: Callback, cancellable: Gio.Cancellable | None = None
    ) -> None:
        if not path.startswith("/") or "\0" in path:
            proc.deliver(callback, None, CommandError(f"Not an absolute phone path: {path!r}"))
            return
        directory = path.rstrip("/") + "/"

        def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
            if error is None:
                self._resolve_links(serial, parse_ls(result[0], path), callback, cancellable)
                return
            stderr = error.stderr if isinstance(error, CommandError) else ""
            for marker, message in (
                ("No such file or directory", "Folder not found"),
                ("Not a directory", "Not a folder"),
                ("Permission denied", "Permission denied"),
            ):
                if f"{directory}: {marker}" in stderr:
                    callback(None, CommandError(f"{message}: {path}", error.argv, error.status, stderr))
                    return
            callback(None, error)

        self.adb.shell(serial, ["ls", "-la", shlex.quote(directory)], _done, timeout=30, cancellable=cancellable)

    def _resolve_links(
        self,
        serial: str,
        entries: list[FileEntry],
        callback: Callback,
        cancellable: Gio.Cancellable | None,
    ) -> None:
        links = [entry for entry in entries if entry.is_link]
        if not links:
            callback(entries, None)
            return

        def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
            if error is None:
                for entry, flag in zip(links, result[0].split()):
                    entry.is_dir = flag == "1"
            callback(sorted(entries, key=_sort_key), None)

        quoted = " ".join(shlex.quote(entry.path) for entry in links)
        script = f'for f in {quoted}; do if [ -d "$f" ]; then echo 1; else echo 0; fi; done'
        self.adb.shell(serial, [script], _done, cancellable=cancellable)

    # Queue

    def push(self, serial: str, local_paths: list[str], remote_dir: str) -> list[Transfer]:
        transfers = []
        for local in local_paths:
            source = os.path.abspath(local)
            name = os.path.basename(source)
            dest = f"{remote_dir.rstrip('/')}/{name}"
            transfers.append(Transfer(serial, "push", source, dest, name))
        return self._enqueue(transfers)

    def pull(self, serial: str, remote_paths: list[str], local_dir: str) -> list[Transfer]:
        directory = os.path.abspath(os.path.expanduser(local_dir))
        problem = ""
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            problem = f"Cannot create {directory}: {exc.strerror}"
        taken = self._reserved()
        transfers = []
        for remote in remote_paths:
            name = os.path.basename(remote.rstrip("/"))
            invalid = not remote.startswith("/") or name in ("", ".", "..")
            dest = "" if invalid else unique_local_path(directory, name, taken)
            taken.add(dest)
            transfer = Transfer(serial, "pull", remote, dest, name)
            transfer.error = f"Not a valid phone path: {remote!r}" if invalid else problem
            transfers.append(transfer)
        return self._enqueue(transfers)

    def cancel(self, transfer: Transfer) -> None:
        if self._job is not None and self._job.transfer is transfer:
            if not self._job.cancellable.is_cancelled():
                self._job.cancellable.cancel()
                if self._job.process is not None:
                    self._job.process.force_exit()
                else:
                    self._finish(self._job, "cancelled")
        elif transfer in self._queue:
            self._queue.remove(transfer)
            transfer.state = "cancelled"
            transfer.emit("changed")
            if self._job is None:
                self._schedule()

    def cancel_all(self) -> None:
        for transfer in list(self._queue):
            self.cancel(transfer)
        if self._job is not None:
            self.cancel(self._job.transfer)

    def _reserved(self) -> set[str]:
        active = list(self._queue) + ([self._job.transfer] if self._job else [])
        return {t.dest for t in active if t.kind == "pull"}

    def _enqueue(self, transfers: list[Transfer]) -> list[Transfer]:
        self._queue.extend(transfers)
        self._busy = self._busy or bool(transfers)
        self._schedule()
        return transfers

    def _schedule(self) -> None:
        """Advance from the main loop, so callers can connect to "changed" first."""
        if not self._scheduled:
            self._scheduled = True
            GLib.idle_add(self._advance)

    def _advance(self) -> bool:
        self._scheduled = False
        if self._job is not None:
            return GLib.SOURCE_REMOVE
        if self._queue:
            self._begin(self._queue.popleft())
        elif self._busy:
            self._busy = False
            ok, failed, self._ok, self._failed = self._ok, self._failed, 0, 0
            if self.on_queue_idle is not None:
                self.on_queue_idle(ok, failed)
        return GLib.SOURCE_REMOVE

    # Running transfer

    def _begin(self, transfer: Transfer) -> None:
        job = self._job = _Job(transfer)
        if transfer.error:
            self._finish(job, "failed", transfer.error)
            return
        transfer.state = "running"
        transfer.emit("changed")
        if job.finished or job.cancellable.is_cancelled():
            return
        if not self.adb.available:
            self._finish(job, "failed", "adb is not installed (sudo dnf install android-tools)")
        elif transfer.kind == "push":
            self._prepare_push(job)
        else:

            def _sized(result: tuple[str, str] | None, error: Exception | None) -> None:
                if job.finished:
                    return
                # An unknown size only disables progress; adb pull reports real errors.
                job.total = _sum_sizes(result[0]) if error is None else 0
                self._spawn(job)

            self.adb.shell(transfer.serial, _size_args(transfer.source), _sized, 60, job.cancellable)

    def _prepare_push(self, job: _Job) -> None:
        """Measure the source, then make sure the phone folder still exists."""
        transfer = job.transfer

        def _made(_result: tuple[str, str] | None, error: Exception | None) -> None:
            if job.finished:
                return
            if error is not None:
                self._finish(job, "failed", f"Cannot create the folder on the phone: {error}"[:300])
                return
            self._spawn(job)

        def _sized(size: int, error: OSError | None) -> None:
            if job.finished:
                return
            if error is not None:
                self._finish(job, "failed", f"Cannot read {transfer.source}: {error.strerror}")
                return
            job.total = size
            remote_dir = transfer.dest.rsplit("/", 1)[0] + "/"
            args = ["mkdir", "-p", shlex.quote(remote_dir)]
            self.adb.shell(transfer.serial, args, _made, cancellable=job.cancellable)

        _size_in_thread(transfer.source, _sized)

    def _spawn(self, job: _Job) -> None:
        transfer = job.transfer
        if transfer.kind == "pull":
            if os.path.lexists(transfer.dest):
                directory = os.path.dirname(transfer.dest)
                transfer.dest = unique_local_path(directory, transfer.name, self._reserved())
            job.created_dest = True
            argv = self.adb.argv("pull", transfer.source, transfer.dest, serial=transfer.serial)
        else:
            remote_dir = transfer.dest.rsplit("/", 1)[0] + "/"
            argv = self.adb.argv("push", transfer.source, remote_dir, serial=transfer.serial)
        flags = Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
        try:
            job.process = proc.make_launcher(flags).spawnv(argv)
        except GLib.Error as exc:
            self._finish(job, "failed", f"Could not start adb: {exc.message}")
            return
        job.last_activity = GLib.get_monotonic_time()
        for stream in (job.process.get_stdout_pipe(), job.process.get_stderr_pipe()):
            job.open_streams += 1
            self._read(job, stream, bytearray())
        job.process.wait_async(None, self._on_exit, job)
        job.poll_source = GLib.timeout_add(_POLL_MS, self._poll, job)

    def _read(self, job: _Job, stream: Gio.InputStream, pending: bytearray) -> None:
        def _done(source: Gio.InputStream, res: Gio.AsyncResult) -> None:
            try:
                data = source.read_bytes_finish(res).get_data() or b""
            except GLib.Error:
                data = b""
            pending.extend(data)
            *lines, rest = re.split(rb"[\r\n]", bytes(pending))
            if not data:
                lines, rest = [*lines, rest], b""
            pending[:] = rest
            for raw in lines:
                self._on_line(job, raw.decode("utf-8", "replace").strip())
            if data:
                job.last_activity = GLib.get_monotonic_time()
                self._read(job, source, pending)
            else:
                job.open_streams -= 1
                self._maybe_complete(job)

        stream.read_bytes_async(4096, GLib.PRIORITY_DEFAULT, None, _done)

    def _on_line(self, job: _Job, line: str) -> None:
        if not line or job.finished:
            return
        percent = parse_progress(line)
        if percent is None:
            job.output.append(line)
        else:
            job.adb_reports_progress = True
            self._set_progress(job, percent)

    def _set_progress(self, job: _Job, percent: int) -> None:
        percent = min(percent, 99)
        if not job.finished and percent > job.transfer.progress:
            job.transfer.progress = percent
            job.transfer.emit("changed")

    def _poll(self, job: _Job) -> bool:
        """adb prints no percentage into a pipe, so measure the destination instead."""
        if job.finished:
            return GLib.SOURCE_REMOVE
        if GLib.get_monotonic_time() - job.last_activity > _STALL_SECONDS * 1_000_000:
            job.stalled = True
            job.process.force_exit()
            job.poll_source = 0
            return GLib.SOURCE_REMOVE
        if job.adb_reports_progress or job.exited:
            return GLib.SOURCE_CONTINUE

        def _measured(size: int) -> None:
            if size != job.last_size:
                job.last_size = size
                job.last_activity = GLib.get_monotonic_time()
                if job.total > 0:
                    self._set_progress(job, size * 100 // job.total)

        if job.polling:
            return GLib.SOURCE_CONTINUE
        job.polling = True
        if job.transfer.kind == "pull":

            def _sized(size: int, error: OSError | None) -> None:
                job.polling = False
                if error is None and not job.finished and not job.exited:
                    _measured(size)

            _size_in_thread(job.transfer.dest, _sized)
        else:

            def _done(result: tuple[str, str] | None, error: Exception | None) -> None:
                job.polling = False
                if error is None and not job.finished and not job.exited:
                    _measured(_sum_sizes(result[0]))

            self.adb.shell(job.transfer.serial, _size_args(job.transfer.dest), _done, 10, job.cancellable)
        return GLib.SOURCE_CONTINUE

    def _on_exit(self, process: Gio.Subprocess, res: Gio.AsyncResult, job: _Job) -> None:
        process.wait_finish(res)
        job.exited = True
        self._maybe_complete(job)

    def _maybe_complete(self, job: _Job) -> None:
        if job.finished or not job.exited or job.open_streams:
            return
        if job.process.get_successful():
            self._finish(job, "done")
        elif job.cancellable.is_cancelled():
            self._finish(job, "cancelled")
        elif job.stalled:
            self._finish(job, "failed", f"No progress for {_STALL_SECONDS} s; transfer stopped")
        else:
            message = job.output[-1] if job.output else "adb exited with an error"
            errors = [line for line in job.output if "error:" in line]
            self._finish(job, "failed", (errors[-1] if errors else message)[:300])

    def _finish(self, job: _Job, state: str, error: str = "") -> None:
        if job.finished:
            return
        job.finished = True
        if job.poll_source:
            GLib.source_remove(job.poll_source)
            job.poll_source = 0
        transfer = job.transfer
        if state != "done" and job.created_dest:
            self._remove_partial(transfer.dest)
        if state == "done":
            transfer.progress = 100
            self._ok += 1
        elif state == "failed":
            self._failed += 1
        transfer.error = error
        transfer.state = state
        self._job = None
        self._schedule()
        transfer.emit("changed")

    @staticmethod
    def _remove_partial(path: str) -> None:
        """Delete what an unfinished pull left; the path did not exist before it started."""
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.unlink(path)
        except OSError:
            pass
