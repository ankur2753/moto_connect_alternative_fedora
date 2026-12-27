import os
import tempfile
import time
import unittest
from pathlib import Path

from gi.repository import GLib

from motolink.services import files

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")


class ParseLsTests(unittest.TestCase):
    def test_download_fixture(self) -> None:
        entries = files.parse_ls(fixture("ls_download"), "/sdcard/Download/")
        self.assertEqual(
            [e.name for e in entries],
            [".ready_for", "45078bd6-2.png", "4e901d62-a.png", "bojack.mp3", "images.jpeg",
             "wp14819018-bojack-horseman-wallpapers.webp", "wp14819018.webp"],
        )
        self.assertTrue(entries[0].is_dir)
        self.assertEqual(
            entries[3],
            files.FileEntry("bojack.mp3", "/sdcard/Download/bojack.mp3", False, 481290, "2026-10-23 11:51", False),
        )

    def test_camera_fixture(self) -> None:
        entries = files.parse_ls(fixture("ls_camera"), "/sdcard/DCIM/Camera")
        self.assertEqual(len(entries), 39)
        self.assertFalse(any(e.is_dir for e in entries))

    def test_names_links_and_ordering(self) -> None:
        text = (
            "total 12\n"
            "drwxr-xr-x  2 root root 4096 2026-01-01 10:00 .\n"
            "drwxr-xr-x  2 root root 4096 2026-01-01 10:00 ..\n"
            "-rw-rw----  1 u0 media_rw 5 2026-01-01 10:00 a b'$(id).txt\n"
            "-rw-rw----  1 u0 media_rw 6 2026-01-01 10:00  lead  two.txt\n"
            "lrwxrwxrwx  1 root root 21 2026-01-01 10:00 link name -> /storage/self/primary\n"
            "drwxrws--x  2 u0 media_rw 3452 2026-01-01 10:00 Zed dir\n"
            "crw-rw-rw-  1 root root 1,   3 2026-01-01 10:00 null\n"
            "-??????????  ? ? ? ? broken\n"
        )
        entries = files.parse_ls(text, "/")
        self.assertEqual(
            [e.name for e in entries], ["Zed dir", " lead  two.txt", "a b'$(id).txt", "link name", "null"]
        )
        link = entries[3]
        self.assertEqual((link.path, link.is_link, link.is_dir), ("/link name", True, False))

    def test_empty(self) -> None:
        self.assertEqual(files.parse_ls("", "/sdcard"), [])
        self.assertEqual(files.parse_ls("total 0\n", "/sdcard"), [])


class HelperTests(unittest.TestCase):
    def test_human_size(self) -> None:
        cases = {0: "0 B", 1023: "1023 B", 1024: "1.0 KB", 1536: "1.5 KB", 5 * 1024**2: "5.0 MB",
                 1024**3: "1.0 GB", 1024**2 - 1: "1.0 MB"}
        for value, expected in cases.items():
            self.assertEqual(files.human_size(value), expected)

    def test_parse_progress(self) -> None:
        self.assertEqual(files.parse_progress("[ 42%] /sdcard/a b"), 42)
        self.assertEqual(files.parse_progress("[100%] /x"), 100)
        self.assertEqual(files.parse_progress("[  1%] a\r[  7%] a"), 7)
        self.assertIsNone(files.parse_progress("probe.bin: 1 file pushed, 0 skipped."))
        self.assertIsNone(files.parse_progress(""))

    def test_unique_local_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            join = lambda name: os.path.join(directory, name)
            self.assertEqual(files.unique_local_path(directory, "name.ext"), join("name.ext"))
            Path(join("name.ext")).touch()
            self.assertEqual(files.unique_local_path(directory, "name.ext"), join("name (1).ext"))
            Path(join("name (1).ext")).touch()
            self.assertEqual(files.unique_local_path(directory, "name.ext"), join("name (2).ext"))
            os.symlink("/nonexistent", join(".hidden"))
            self.assertEqual(files.unique_local_path(directory, ".hidden"), join(".hidden (1)"))
            self.assertEqual(files.unique_local_path(directory, "new", {join("new")}), join("new (1)"))

    def test_size_is_delivered_on_the_main_loop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            os.mkdir(os.path.join(directory, "sub"))
            Path(directory, "a").write_bytes(b"123")
            Path(directory, "sub", "b").write_bytes(b"4567")
            results = []
            for path in (directory, os.path.join(directory, "missing")):
                files._size_in_thread(path, lambda size, error: results.append((size, type(error))))
                deadline = time.monotonic() + 5
                count = len(results)
                while len(results) == count and time.monotonic() < deadline:
                    GLib.MainContext.default().iteration(False)
            self.assertEqual(results, [(7, type(None)), (0, FileNotFoundError)])

    def test_shortcuts(self) -> None:
        self.assertEqual(files.PHONE_SHORTCUTS[0], ("Download", "/sdcard/Download"))


if __name__ == "__main__":
    unittest.main()
