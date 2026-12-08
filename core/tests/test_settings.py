import json
import tempfile
import unittest
from pathlib import Path

from escuchito_core.settings import Settings, load_settings, save_settings, settings_path


class SettingsTests(unittest.TestCase):
    def test_defaults_are_safe_and_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = load_settings(home)
            self.assertFalse(settings.onboarding_complete)
            self.assertFalse(settings.consent_accepted)
            self.assertEqual(settings.source, "mic")
            changed = Settings(**{**settings.to_dict(), "language": "es", "watch_folders": ["/tmp/in"]})
            save_settings(home, changed)
            self.assertEqual(load_settings(home), changed)

    def test_appearance_defaults_round_trip_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(load_settings(home).appearance, "system")
            for value in ("system", "light", "dark"):
                save_settings(home, Settings(appearance=value))
                self.assertEqual(load_settings(home).appearance, value)
            for value in ("sepia", None, 1, True, [], {}):
                settings_path(home).write_text(json.dumps({"appearance": value}))
                with self.assertRaises(ValueError):
                    load_settings(home)
                with self.assertRaises(ValueError):
                    save_settings(home, Settings(appearance=value))

    def test_write_is_json_and_replaces_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            save_settings(home, Settings())
            self.assertEqual(json.loads(settings_path(home).read_text())["language"], "en")
            self.assertEqual(list(home.glob(".settings.json.*")), [])

    def test_invalid_values_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings_path(home).write_text('{"source":"bluetooth"}')
            with self.assertRaises(ValueError):
                load_settings(home)


if __name__ == "__main__":
    unittest.main()
