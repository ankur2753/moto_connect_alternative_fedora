import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from motolink.services.adb import AppEntry, relabel
from motolink.services.scrcpy import label_cache_path, load_label_cache, parse_app_list, save_label_cache

FIXTURE = Path(__file__).parent / "fixtures" / "list_apps.txt"


class AppListTest(unittest.TestCase):
    def test_captured_output(self):
        labels = parse_app_list(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(len(labels), 77)
        self.assertEqual(labels["com.google.android.apps.bard"], "Gemini")
        self.assertEqual(labels["com.google.android.apps.adm"], "Find Hub")
        self.assertEqual(labels["com.motorola.actions"], "Moto Actions & Gestures")
        self.assertEqual(labels["com.csam.icici.bank.imobile"], "iMobile")

    def test_long_name_wraps(self):
        name = "An application with a very long name"
        text = f"[server] List of apps:\n - {name}\n   {'':30} com.example.long\n * Short{'':25} com.example.s\n"
        self.assertEqual(parse_app_list(text), {"com.example.long": name, "com.example.s": "Short"})

    def test_other_output_is_ignored(self):
        self.assertEqual(parse_app_list("INFO: ADB device found:\n - x    a.b\nERROR: no\n"), {})

    def test_relabel_sorts_by_new_names(self):
        apps = [AppEntry("com.google.android.apps.adm"), AppEntry("com.google.android.apps.bard")]
        result = relabel(apps, {"com.google.android.apps.adm": "Zed"})
        self.assertEqual([app.label for app in result], ["Bard", "Zed"])

    def test_cache(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"XDG_CACHE_HOME": home}):
            self.assertEqual(load_label_cache("[fe80::1]:5555"), {})
            save_label_cache("[fe80::1]:5555", {"a.b": "Name"})
            self.assertEqual(load_label_cache("[fe80::1]:5555"), {"a.b": "Name"})
            path = label_cache_path("[fe80::1]:5555")
            self.assertEqual(os.listdir(path.parent), [path.name])
            path.write_text("{broken")
            self.assertEqual(load_label_cache("[fe80::1]:5555"), {})


if __name__ == "__main__":
    unittest.main()
