import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from motolink.services import webcam


class WebcamTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sys = Path(temp.name) / "sys"
        self.dev = Path(temp.name) / "dev"
        self.dev.mkdir()

    def add(self, base: str, node: str, name: str, mode: int = 0o600):
        entry = self.sys / base / node
        entry.mkdir(parents=True)
        (entry / "name").write_text(name + "\n")
        (self.dev / node).touch()
        (self.dev / node).chmod(mode)

    def load(self):
        (self.sys / "module/v4l2loopback").mkdir(parents=True)

    def read(self):
        return webcam.read_status(self.sys, self.dev)

    def test_only_virtual_devices_in_numeric_order(self):
        self.load()
        self.add("devices/virtual/video4linux", "video10", "Second")
        self.add("devices/virtual/video4linux", "video2", "OBS Virtual Camera")
        self.add("devices/pci0000:00/usb1/video4linux", "video1", "HD User Facing")
        status = self.read()
        self.assertEqual([d.path for d in status.devices], ["/dev/video2", "/dev/video10"])
        self.assertEqual(status.devices[0].name, "OBS Virtual Camera")
        self.assertTrue(status.module_loaded and status.module_installed and status.ready)
        self.assertFalse(status.in_video_group_needed)
        self.assertIn("OBS Virtual Camera", status.hint)

    @unittest.skipIf(os.geteuid() == 0, "root can write everything")
    def test_not_writable(self):
        self.load()
        self.add("devices/virtual/video4linux", "video0", "Cam", 0o400)
        status = self.read()
        self.assertFalse(status.devices[0].writable or status.ready)
        self.assertTrue(status.in_video_group_needed)
        self.assertIn("usermod -aG video", status.hint)

    def test_loaded_without_devices(self):
        self.load()
        status = self.read()
        self.assertEqual(status.devices, [])
        self.assertFalse(status.in_video_group_needed)
        self.assertIn("modprobe -r", status.hint)

    def test_not_loaded(self):
        self.assertIn("sudo modprobe", webcam.build_status(False, True, []).hint)
        status = webcam.build_status(False, False, [])
        self.assertEqual(status.hint, webcam.INSTALL_HINT)
        self.assertFalse(status.module_installed)

    def test_command_text(self):
        text = webcam.modprobe_command_text()
        self.assertEqual(shlex.split(text), ["sudo", *webcam.MODPROBE_ARGV])
        self.assertIn("'card_label=MotoLink Camera'", text)

    def test_pkexec_gets_an_absolute_modprobe(self):
        calls, results = [], []

        def run(argv, **_kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, b"modprobe: FATAL: no")

        with mock.patch.object(webcam.subprocess, "run", run), mock.patch.object(
            webcam, "_in_thread", lambda work, _callback: results.append(work)
        ):
            webcam.load_module_pkexec(lambda *_args: None)
            with self.assertRaises(webcam.WebcamError):
                results[0]()
        self.assertEqual(calls[0][0], "pkexec")
        self.assertIn(calls[0][1], ("/usr/sbin/modprobe", "/sbin/modprobe"))
        self.assertEqual(calls[0][2:], webcam.MODPROBE_ARGV[1:])


if __name__ == "__main__":
    unittest.main()
