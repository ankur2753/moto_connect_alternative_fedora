import json
import os
import stat
import tempfile
import unittest

from motolink.services import config


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "motolink", "config.json")

    def write(self, text: str) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_missing(self) -> None:
        self.assertEqual(config.load(self.path), config.Config())
        self.assertFalse(os.path.exists(self.path))

    def test_defaults(self) -> None:
        cfg = config.Config()
        self.assertEqual((cfg.max_fps, cfg.video_bitrate, cfg.wireless_port), (60, "8M", 5555))
        self.assertEqual(cfg.download_dir, os.path.expanduser("~/Downloads/MotoLink"))

    def test_round_trip(self) -> None:
        cfg = config.Config(resolution_cap=720, video_codec="h265", audio=False, cam_orientation=270,
                            wireless_host="192.168.1.36", download_dir="/tmp/x")
        config.save(cfg, self.path)
        self.assertEqual(config.load(self.path), cfg)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["config.json"])

    def test_corrupt(self) -> None:
        for text in ("{not json", "[1, 2]", ""):
            with self.subTest(text=text):
                self.write(text)
                self.assertEqual(config.load(self.path), config.Config())
                self.assertFalse(os.path.exists(self.path))
                with open(self.path + ".bad", encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), text)

    def test_bad_values_and_unknown_keys(self) -> None:
        self.write(json.dumps({
            "resolution_cap": 480, "max_fps": "60", "video_bitrate": "8 Mbit", "video_codec": "av1",
            "audio": 1, "stay_awake": "yes", "wireless_port": 70000, "vd_width": True, "vd_height": -1,
            "vd_dpi": 240.5, "cam_facing": "side", "cam_size": "big", "cam_fps": 25,
            "cam_orientation": 45, "download_dir": "", "wireless_host": "a b", "scrcpy_path": None,
            "mystery": 1, "turn_screen_off": True,
        }))
        self.assertEqual(config.load(self.path), config.Config(turn_screen_off=True))

    def test_download_dir_expanded(self) -> None:
        self.write(json.dumps({"download_dir": "~/stuff"}))
        self.assertEqual(config.load(self.path).download_dir, os.path.expanduser("~/stuff"))


if __name__ == "__main__":
    unittest.main()
