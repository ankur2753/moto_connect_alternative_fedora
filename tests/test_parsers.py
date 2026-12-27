import unittest
from pathlib import Path

from motolink.services import adb

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")


class FixtureTests(unittest.TestCase):
    def test_devices(self) -> None:
        (device,) = adb.parse_devices(fixture("devices"))
        self.assertEqual(
            device, adb.Device("ZA222LPNW8", "device", "moto g85 5G", "malmo_g", "4", "USB")
        )
        self.assertTrue(device.ready)
        self.assertEqual(device.state_hint(), "")

    def test_battery(self) -> None:
        self.assertEqual(adb.parse_battery(fixture("battery")), adb.Battery(100, "Charging", "USB", 26.6))

    def test_wm(self) -> None:
        self.assertEqual(adb.parse_wm_size(fixture("wm_size")), (1080, 2400))
        self.assertEqual(adb.parse_wm_density(fixture("wm_density")), 400)

    def test_wlan_ip(self) -> None:
        self.assertEqual(adb.parse_wlan_ip(fixture("ip_wlan0")), "192.168.1.36")

    def test_df(self) -> None:
        self.assertEqual(
            adb.parse_df(fixture("df_sdcard")),
            adb.Storage(112852844 * 1024, 46901636 * 1024, 65820136 * 1024),
        )

    def test_launcher_activities(self) -> None:
        apps = adb.parse_launcher_activities(fixture("launcher_activities"))
        self.assertEqual(len(apps), 84)
        unique = adb.unique_sorted_apps(apps)
        self.assertEqual(len(unique), 83)  # in.amazon.mShop has two launcher activities
        self.assertEqual(len({a.package for a in unique}), 83)
        self.assertEqual([a.label.casefold() for a in unique], sorted(a.label.casefold() for a in unique))
        by_package = {a.package: a for a in apps}
        self.assertEqual(by_package["com.android.settings"].activity, ".Settings")
        self.assertEqual(by_package["com.android.chrome"].label, "Chrome")
        self.assertEqual(by_package["com.google.android.apps.youtube.music"].label, "Youtube Music")

    def test_packages(self) -> None:
        apps = adb.parse_packages(fixture("packages_3"))
        self.assertEqual(len(apps), 49)
        self.assertIn("com.whatsapp", {a.package for a in apps})
        self.assertTrue(all(a.activity == "" and a.label for a in apps))


class DeviceEdgeTests(unittest.TestCase):
    def test_states(self) -> None:
        text = (
            "* daemon started successfully\nList of devices attached\n"
            "AAA   unauthorized usb:1-1 transport_id:1\n"
            "BBB   offline transport_id:2\n"
            "????????????  no permissions (user in plugdev group; see [http://x]); usb:1-2 transport_id:3\n"
            "CCC\trecovery\n"
        )
        devices = adb.parse_devices(text)
        self.assertEqual([d.state for d in devices], ["unauthorized", "offline", "no permissions", "recovery"])
        self.assertFalse(any(d.ready for d in devices))
        self.assertIn("Allow USB debugging", devices[0].state_hint())
        self.assertIn("Replug", devices[1].state_hint())
        self.assertIn("udev", devices[2].state_hint())
        self.assertIn("kill-server", devices[2].state_hint())
        self.assertEqual(devices[2].transport_id, "3")
        self.assertTrue(devices[3].state_hint())

    def test_wifi_serials(self) -> None:
        text = (
            "List of devices attached\n"
            "192.168.1.36:5555 device product:p model:m_x transport_id:1\n"
            "adb-ZA2-abc (2)._adb-tls-connect._tcp device transport_id:2\n"
            "[fe80::1%wlan0]:5555 device\n"
            "emulator-5554 device\n"
        )
        devices = adb.parse_devices(text)
        self.assertEqual([d.transport for d in devices], ["WIFI", "WIFI", "WIFI", "USB"])
        self.assertEqual(devices[1].serial, "adb-ZA2-abc (2)._adb-tls-connect._tcp")

    def test_empty_output(self) -> None:
        self.assertEqual(adb.parse_devices(""), [])
        self.assertEqual(adb.parse_devices("List of devices attached\n\n"), [])
        self.assertEqual(adb.parse_wm_size(""), (0, 0))
        self.assertEqual(adb.parse_wm_density(""), 0)
        self.assertEqual(adb.parse_wlan_ip('Device "wlan0" does not exist.'), "")
        self.assertEqual(adb.parse_launcher_activities("No activities found"), [])
        self.assertEqual(adb.parse_packages(""), [])
        with self.assertRaises(ValueError):
            adb.parse_battery("")
        with self.assertRaises(ValueError):
            adb.parse_df("df: /nope: No such file or directory")

    def test_overrides(self) -> None:
        text = "Physical size: 1080x2400\nOverride size: 720x1600\n"
        self.assertEqual(adb.parse_wm_size(text), (720, 1600))
        self.assertEqual(adb.parse_wm_density("Physical density: 400\nOverride density: 320\n"), 320)

    def test_battery_variants(self) -> None:
        for code, name in ((1, "Unknown"), (3, "Discharging"), (4, "Not charging"), (5, "Full")):
            battery = adb.parse_battery(f"  status: {code}\n  level: 40\n  AC powered: false\n")
            self.assertEqual(battery, adb.Battery(40, name, "", None))

    def test_targets(self) -> None:
        self.assertEqual(adb.format_target("192.168.1.2", 5555), "192.168.1.2:5555")
        self.assertEqual(adb.format_target("fe80::1", 5555), "[fe80::1]:5555")
        self.assertEqual(adb.format_target("phone.local", 1), "phone.local:1")
        for host, port in (("-x", 5), ("a b", 5), ("a;b", 5), ("", 5), ("a", 0), ("a", 65536), ("a\n", 5)):
            with self.subTest(host=host, port=port), self.assertRaises(ValueError):
                adb.format_target(host, port)


if __name__ == "__main__":
    unittest.main()
