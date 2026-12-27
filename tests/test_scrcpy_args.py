import struct
import unittest
from pathlib import Path

from motolink.services import scrcpy
from motolink.services.scrcpy import (
    CameraOptions,
    Capabilities,
    MirrorOptions,
    ScrcpyError,
    VirtualDisplayOptions,
    app_args,
    camera_args,
    describe_failure,
    desktop_args,
    max_size_for_cap,
    mirror_args,
    parse_camera_sizes,
    parse_cameras,
    parse_capabilities,
)

DOCS = Path(__file__).resolve().parent.parent / "docs"
HELP = (DOCS / "scrcpy-help.txt").read_text(encoding="utf-8")
CAMERAS = (DOCS / "scrcpy-cameras.txt").read_text(encoding="utf-8")
CAPS = parse_capabilities(HELP, HELP)
BIN = "/opt/scrcpy"
SERIAL = "SERIAL01"
BASE = [BIN, "--serial=SERIAL01"]


def without(*flags: str) -> Capabilities:
    return Capabilities(CAPS.version, CAPS.version_str, CAPS.flags - set(flags))


class CapabilitiesTest(unittest.TestCase):
    def test_real_help(self):
        self.assertEqual(CAPS.version, (5, 2))
        self.assertEqual(CAPS.version_str, "5.2")
        for flag in ("--new-display", "--serial", "--pause-on-exit", "--no-window", "--tcpip"):
            self.assertTrue(CAPS.has(flag), flag)
        self.assertTrue(
            CAPS.virtual_display and CAPS.start_app and CAPS.camera and CAPS.v4l2 and CAPS.audio
        )

    def test_flags_only_named_in_prose_are_ignored(self):
        self.assertFalse(CAPS.has("--nonexistent"))
        caps = parse_capabilities(
            "scrcpy 1.24", "    -m, --max-size=value\n        See --new-display.\n"
        )
        self.assertEqual(caps.flags, {"--max-size"})
        self.assertFalse(caps.virtual_display)

    def test_garbage(self):
        with self.assertRaises(ScrcpyError):
            parse_capabilities("nothing", HELP)
        with self.assertRaises(ScrcpyError):
            parse_capabilities("scrcpy 5.2", "")


class MaxSizeTest(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(max_size_for_cap(0, 1080, 2400), 0)
        self.assertEqual(max_size_for_cap(1080, 1080, 2400), 2400)
        self.assertEqual(max_size_for_cap(720, 1080, 2400), 1600)
        self.assertEqual(max_size_for_cap(720, 2400, 1080), 1600)
        self.assertEqual(max_size_for_cap(1440, 1080, 2400), 2400)
        self.assertEqual(max_size_for_cap(720, 0, 0), 720)


class MirrorArgsTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(
            mirror_args(BIN, SERIAL, MirrorOptions(), CAPS),
            [*BASE, "--max-fps=60", "--video-codec=h264", "--video-bit-rate=8M", "--stay-awake"],
        )

    def test_everything(self):
        options = MirrorOptions(720, 30, "4M", "h265", False, False, True, False, "My phone")
        self.assertEqual(
            mirror_args(BIN, SERIAL, options, CAPS, (1080, 2400)),
            [
                *BASE,
                "--max-size=1600",
                "--max-fps=30",
                "--video-codec=h265",
                "--video-bit-rate=4M",
                "--no-audio",
                "--turn-screen-off",
                "--no-clipboard-autosync",
                "--window-title=My phone",
            ],
        )

    def test_missing_optional_flags_are_skipped(self):
        caps = without("--stay-awake", "--max-fps", "--no-audio")
        args = mirror_args(BIN, SERIAL, MirrorOptions(audio=False), caps)
        self.assertEqual(args, [*BASE, "--video-codec=h264", "--video-bit-rate=8M"])

    def test_invalid_values(self):
        for options in (
            MirrorOptions(video_codec="mpeg2"),
            MirrorOptions(video_bitrate="8M; reboot"),
        ):
            with self.assertRaises(ScrcpyError):
                mirror_args(BIN, SERIAL, options, CAPS)
        for serial in ("", "-d", "a\tb", "x;y"):
            with self.assertRaises(ScrcpyError):
                mirror_args(BIN, serial, MirrorOptions(), CAPS)

    def test_wireless_serials(self):
        for serial in ("192.168.1.5:5555", "adb-ZA222-abc._adb-tls-connect._tcp"):
            self.assertIn(f"--serial={serial}", mirror_args(BIN, serial, MirrorOptions(), CAPS))


class VirtualDisplayArgsTest(unittest.TestCase):
    def test_desktop_defaults(self):
        self.assertEqual(
            desktop_args(BIN, SERIAL, VirtualDisplayOptions(), CAPS),
            [
                *BASE,
                "--new-display=1920x1080/240",
                "--max-fps=60",
                "--video-codec=h264",
                "--video-bit-rate=8M",
                "--window-title=MotoLink Desktop",
            ],
        )

    def test_app(self):
        options = VirtualDisplayOptions(1280, 720, 200, audio=False)
        args = app_args(BIN, SERIAL, options, CAPS, "com.android.settings")
        self.assertIn("--new-display=1280x720/200", args)
        self.assertIn("--no-audio", args)
        self.assertIn("--window-title=com.android.settings", args)
        self.assertEqual(args[-1], "--start-app=com.android.settings")

    def test_missing_capabilities(self):
        options = VirtualDisplayOptions()
        with self.assertRaisesRegex(ScrcpyError, "--new-display"):
            desktop_args(BIN, SERIAL, options, without("--new-display"))
        with self.assertRaisesRegex(ScrcpyError, "--start-app"):
            app_args(BIN, SERIAL, options, without("--start-app"), "a.b")

    def test_invalid_input(self):
        for package in ("", "a b", "a;b", "+a.b", "?a", "a.b\n", "../x"):
            with self.assertRaises(ScrcpyError, msg=repr(package)):
                app_args(BIN, SERIAL, VirtualDisplayOptions(), CAPS, package)
        with self.assertRaises(ScrcpyError):
            desktop_args(BIN, SERIAL, VirtualDisplayOptions(width=0), CAPS)


class CameraArgsTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(
            camera_args(BIN, SERIAL, CameraOptions(), CAPS),
            [
                *BASE,
                "--video-source=camera",
                "--camera-facing=back",
                "--camera-size=1920x1080",
                "--camera-fps=30",
                "--video-codec=h264",
                "--video-bit-rate=8M",
                "--no-audio",
                "--v4l2-sink=/dev/video0",
                "--no-window",
                "--no-control",
            ],
        )

    def test_preview_and_rotation(self):
        options = CameraOptions(facing="front", orientation=90, preview=True)
        args = camera_args(BIN, SERIAL, options, CAPS)
        self.assertIn("--capture-orientation=90", args)
        self.assertIn("--camera-facing=front", args)
        self.assertNotIn("--no-window", args)
        self.assertNotIn("--no-control", args)

    def test_conflicting_options_are_never_emitted(self):
        joined = " ".join(camera_args(BIN, SERIAL, CameraOptions(), CAPS))
        for flag in ("--max-size", "--camera-id", "--stay-awake", "--turn-screen-off"):
            self.assertNotIn(flag, joined)

    def test_missing_capabilities(self):
        for flag in ("--video-source", "--v4l2-sink", "--camera-facing"):
            with self.assertRaisesRegex(ScrcpyError, flag):
                camera_args(BIN, SERIAL, CameraOptions(), without(flag))
        with self.assertRaisesRegex(ScrcpyError, "--capture-orientation"):
            camera_args(
                BIN, SERIAL, CameraOptions(orientation=90), without("--capture-orientation")
            )
        args = camera_args(BIN, SERIAL, CameraOptions(), without("--no-window"))
        self.assertIn("--no-video-playback", args)

    def test_invalid_input(self):
        for device in ("/dev/video", "/dev/sda", "/dev/video0\n", "/dev/../dev/video0", "video0"):
            with self.assertRaises(ScrcpyError, msg=repr(device)):
                camera_args(BIN, SERIAL, CameraOptions(v4l2_device=device), CAPS)
        for options in (
            CameraOptions(facing="side"),
            CameraOptions(size="big"),
            CameraOptions(orientation=45),
            CameraOptions(fps=0),
        ):
            with self.assertRaises(ScrcpyError):
                camera_args(BIN, SERIAL, options, CAPS)


class CameraListTest(unittest.TestCase):
    def test_cameras(self):
        cameras = parse_cameras(CAMERAS)
        self.assertEqual([c.id for c in cameras], ["0", "1"])
        self.assertEqual(cameras[0].facing, "back")
        self.assertEqual(cameras[0].native_size, "4096x3072")
        self.assertEqual(cameras[0].fps_list, (14, 15, 17, 20, 24, 30))
        self.assertEqual(cameras[1].facing, "front")

    def test_sizes(self):
        sizes = parse_camera_sizes(CAMERAS)
        self.assertEqual(sizes["0"][0], "4096x2304")
        self.assertEqual(len(sizes["0"]), 35)
        self.assertEqual(len(sizes["1"]), 31)
        self.assertEqual(sizes["1"][0], "3280x2460")

    def test_nothing(self):
        self.assertEqual(parse_cameras("ERROR: x"), [])


class FailureMessageTest(unittest.TestCase):
    def check(self, output: str, expected: str, status: int = 1, kind: str = "mirror"):
        self.assertIn(expected, describe_failure(output, status, kind))

    def test_known_failures(self):
        self.check("ERROR: Could not find ADB device X:\nERROR: Server connection failed", "found")
        self.check("adb: device unauthorized.", "authorised")
        self.check("ERROR: Failed to open output device: /dev/video9", "virtual webcam", 1)
        self.check("[server] ERROR: Video encoder 'c2.nope' for h264 not found", "codec", 2)
        self.check("[server] WARN: Camera disconnected", "Another app", 1, "camera")
        self.check("[server] ERROR: Could not create display", "virtual display")
        self.check("java.lang.SecurityException: secure display", "Unlock")
        self.check("Aborted \nERROR: Server connection failed", "helper")
        self.check("[server] ERROR: Capture/encoding error: x", "camera did not start", 1, "camera")
        self.check("WARN: Device disconnected", "disconnected", 2)

    def test_recovered_errors_do_not_hide_the_cause(self):
        recovered = "[server] ERROR: Capture/encoding error: java.lang.X:"
        self.check(recovered, "signal 9", -9)
        self.check(recovered + "\nERROR: Real cause", "Real cause")
        self.check(recovered, "lower resolution")

    def test_generic(self):
        noise = "ERROR: [FFmpeg] No support for codec h264 profile 100.\nERROR: Real cause"
        self.assertEqual(describe_failure(noise, 1), "scrcpy failed: Real cause")
        self.assertIn("signal 9", describe_failure("", -9))
        self.assertIn("exit status 1", describe_failure("", 1))


class ServerFileGateTest(unittest.TestCase):
    def test_one_start_at_a_time(self):
        gate = scrcpy._ServerFileGate()
        first, second = object(), object()
        self.assertTrue(gate.try_acquire(first))
        self.assertFalse(gate.try_acquire(second))
        gate.release(second, 0)  # not the owner: ignored
        self.assertFalse(gate.try_acquire(second))
        gate.release(first, 60)
        self.assertFalse(gate.try_acquire(second))

    def test_released_without_settling(self):
        gate = scrcpy._ServerFileGate()
        gate.try_acquire(self)
        gate.release(self, 0)
        self.assertTrue(gate.try_acquire(object()))


class ClipboardMessageTest(unittest.TestCase):
    def test_encoding(self):
        data = scrcpy.encode_set_clipboard("é", 7)
        self.assertEqual(data, struct.pack(">BQBI", 9, 7, 0, 2) + "é".encode())

    def test_limit(self):
        with self.assertRaises(ScrcpyError):
            scrcpy.encode_set_clipboard("x" * (scrcpy.CLIPBOARD_MAX_BYTES + 1), 1)


class SerialTest(unittest.TestCase):
    def test_mdns_serial_with_space_and_parentheses(self):
        serial = "adb-ZD222-AbC (2)._adb-tls-connect._tcp"
        self.assertEqual(scrcpy.validate_serial(serial), serial)

    def test_rejected(self):
        for serial in ("", "-s", " x", "(2)", "a;b", "a\nb", "a$b"):
            with self.assertRaises(ScrcpyError, msg=serial):
                scrcpy.validate_serial(serial)


class FallbackCancelTest(unittest.TestCase):
    """Stop all or Disconnect while the app is being launched on the phone."""

    def run_fallback(self, action) -> int:
        manager = scrcpy.SessionManager(BIN, capabilities=CAPS)
        mirrors, pending = [], []
        manager.start_mirror = lambda *_args: mirrors.append(scrcpy.Session(0, "mirror", "", SERIAL)) or mirrors[-1]
        manager.start_app(
            SERIAL, "a.b", VirtualDisplayOptions(), MirrorOptions(), (1080, 2400),
            lambda _serial, _package, done: pending.append(done), lambda *_args: None,
        )
        manager._fail(manager.sessions[0], "no virtual display")
        action(manager)
        pending[0](None, None)
        return len(mirrors)

    def test_mirror_starts_when_left_alone(self):
        self.assertEqual(self.run_fallback(lambda _m: None), 1)
        self.assertEqual(self.run_fallback(lambda m: m.cancel_pending("OTHER")), 1)

    def test_abandoned(self):
        self.assertEqual(self.run_fallback(lambda m: m.stop_all(0)), 0)
        self.assertEqual(self.run_fallback(lambda m: m.cancel_pending()), 0)
        self.assertEqual(self.run_fallback(lambda m: m.cancel_pending(SERIAL)), 0)
        self.assertEqual(self.run_fallback(lambda m: setattr(m, "device_present", lambda _s: False)), 0)

if __name__ == "__main__":
    unittest.main()
