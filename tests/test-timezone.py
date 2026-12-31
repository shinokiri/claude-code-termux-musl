"""The launcher inherits an explicit TZ or reads the Android property once."""
import ctypes
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libexec"))
import termux_launch as launch


class RuntimeTimezone(unittest.TestCase):
    def zone(self, raw):
        def read(key, result):
            self.assertEqual(key, b"persist.sys.timezone")
            result.value = raw
            return len(raw)
        prop = Mock(side_effect=read)
        lib = SimpleNamespace(__system_property_get=prop)
        env = {"LANG": "C.UTF-8"}
        with patch.object(ctypes, "CDLL", return_value=lib):
            launch.inherit_zone(env)
        prop.assert_called_once()
        self.assertEqual(env.pop("LANG"), "C.UTF-8")
        return env

    def test_named_zone_preserves_seasonal_and_fractional_offsets(self):
        for name in ("UTC", "America/Los_Angeles", "America/Argentina/Buenos_Aires",
                     "Asia/Kathmandu", "Australia/Lord_Howe", "Etc/GMT+5"):
            with self.subTest(zone=name):
                self.assertEqual(self.zone(name.encode()), {"TZ": name})

    def test_no_invalid_path_or_locale_data(self):
        for raw in (b"", b"../bad", b"/etc/localtime", b":../bad", b"A//B", b"Asia/a b", b"a\n", b"\xff"):
            with self.subTest(raw=raw):
                self.assertEqual(self.zone(raw), {})

    def test_explicit_zone_even_empty(self):
        with patch.object(launch, "android_timezone", side_effect=AssertionError("unnecessary lookup")):
            for value in ("UTC", "", "Asia/Tokyo", ":/vendor/localtime"):
                env = {"TZ": value}
                launch.inherit_zone(env)
                self.assertEqual(env, {"TZ": value})

    def test_unavailable_property_does_not_break_startup(self):
        for error in (OSError, AttributeError):
            with patch.object(ctypes, "CDLL", side_effect=error):
                env = {}
                launch.inherit_zone(env)
                self.assertEqual(env, {})

    def test_each_launch_uses_the_current_zone(self):
        actual = os.environ.get("TZ")
        with patch.object(launch, "android_timezone", side_effect=("Asia/Tokyo", "Europe/London")):
            first, second = {}, {}
            launch.inherit_zone(first)
            launch.inherit_zone(second)
        self.assertEqual((first["TZ"], second["TZ"]), ("Asia/Tokyo", "Europe/London"))
        self.assertEqual(os.environ.get("TZ"), actual)


if __name__ == "__main__":
    unittest.main()
