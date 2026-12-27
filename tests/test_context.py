import os
import unittest
from types import SimpleNamespace
from unittest import mock

from motolink.context import AppContext
from motolink.services import deps


class AppLabelTest(unittest.TestCase):
    def test_one_listing_per_phone(self):
        calls = []
        ctx = SimpleNamespace(
            manager=SimpleNamespace(list_apps=lambda serial, done: calls.append((serial, done))),
            scrcpy_state="ready", _closed=False, _label_requests={},
        )
        first, last = [], []
        for receiver in (first.append, first.append, last.append):
            self.assertTrue(AppContext.fetch_app_labels(ctx, "A", receiver))
        AppContext.fetch_app_labels(ctx, "B", first.append)
        self.assertEqual([serial for serial, _done in calls], ["A", "B"])
        calls[0][1]({"a.b": "App"}, None)
        self.assertEqual((first, last), ([], [{"a.b": "App"}]))
        AppContext.fetch_app_labels(ctx, "A", first.append)
        self.assertEqual(len(calls), 3)


class LocalScrcpyTest(unittest.TestCase):
    def test_honours_only_an_absolute_xdg_data_home(self):
        with mock.patch.dict(os.environ, {"HOME": "/home/u", "XDG_DATA_HOME": "/data"}):
            self.assertEqual(deps._local_scrcpy(), "/data/motolink/scrcpy/scrcpy")
            os.environ["XDG_DATA_HOME"] = "relative"
            self.assertEqual(deps._local_scrcpy(), "/home/u/.local/share/motolink/scrcpy/scrcpy")


if __name__ == "__main__":
    unittest.main()
