import tempfile
import unittest
from pathlib import Path

from escuchito_core.capture.device_names import get_display_name, set_display_name
from escuchito_core.db.migrations import open_db


class DeviceNamesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = open_db(Path(self.tmp.name) / "escuchito.sqlite3")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_persists_trimmed_name_across_reopen_and_clear(self):
        self.assertIsNone(get_display_name(self.conn, "omi-1"))
        self.assertEqual(set_display_name(self.conn, "omi-1", "  Mi Omi  "), "Mi Omi")
        self.assertEqual(get_display_name(self.conn, "omi-1"), "Mi Omi")
        self.conn.close()
        self.conn = open_db(Path(self.tmp.name) / "escuchito.sqlite3")
        self.assertEqual(get_display_name(self.conn, "omi-1"), "Mi Omi")
        self.assertIsNone(set_display_name(self.conn, "omi-1", "   "))
        self.assertIsNone(get_display_name(self.conn, "omi-1"))

    def test_unicode_and_device_independence(self):
        self.assertEqual(set_display_name(self.conn, "omi-a", "日本語 🎙️"), "日本語 🎙️")
        family = "👨‍👩‍👧‍👦"
        self.assertEqual(set_display_name(self.conn, "omi-family", family), family)
        self.assertEqual(set_display_name(self.conn, "omi-max", "a" * 64), "a" * 64)
        self.assertEqual(set_display_name(self.conn, "omi-b", "Other"), "Other")
        self.assertEqual(get_display_name(self.conn, "omi-a"), "日本語 🎙️")
        self.assertEqual(get_display_name(self.conn, "omi-b"), "Other")

    def test_hostile_strings_are_data_and_invalid_names_leave_existing_value(self):
        set_display_name(self.conn, "omi' OR 1=1 --", "Safe")
        self.assertEqual(get_display_name(self.conn, "omi' OR 1=1 --"), "Safe")
        set_display_name(self.conn, "omi-a", "keep")
        for bad in (None, 12, "x\ny", "x\t y", "\nname", "name\n", "x" * 65):
            with self.assertRaises(ValueError):
                set_display_name(self.conn, "omi-a", bad)
        self.assertEqual(get_display_name(self.conn, "omi-a"), "keep")
        with self.assertRaises(ValueError):
            get_display_name(self.conn, "bad\nidentity")


if __name__ == "__main__":
    unittest.main()
