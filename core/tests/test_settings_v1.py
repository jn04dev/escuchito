"""The 1.0.0 settings keys and loading a 0.2.10 file (MIG-3; part of SAT-17 in the lane)."""
import json
import tempfile
import unittest
from pathlib import Path

from escuchito_core.models.store import SPEECH_MODEL_ID
from escuchito_core.settings import (REMOVED_KEYS, Settings, load_settings, save_settings,
                                     settings_env, settings_path, validate)

# A settings file as 0.2.10 writes it (every key of its Settings, with its own values).
SETTINGS_0_2_10 = {
    "appearance": "dark", "consent_accepted": True, "deleted_retention_days": 14,
    "jev_enabled": True, "jev_key_account": "synthetic", "jev_key_source": "existing",
    "language": "es", "model": "turbo", "naming_prompt": False, "onboarding_complete": True,
    "onboarding_step": 4, "retain_audio": True, "source": "omi", "standby_enabled": False,
    "taxonomy": {"companies": [], "projects": [], "topics": []},
    "transcripts_dir": "/synthetic/export", "watch_folders": ["/synthetic/in"],
}
NEW_DEFAULTS = {"audio_retention_days": 30, "day_parts": ["04:00", "12:00", "17:00", "22:00"],
                "suggest_names": False, "disk_free_floor_gb": 5, "notice_1_0_0_shown": False,
                "speaker_threshold": 0.8}


class LoadOldFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def write(self, data):
        settings_path(self.home).write_text(json.dumps(data), encoding="utf-8")

    def test_a_0_2_10_file_loads_keeps_its_values_and_gains_the_new_defaults(self):
        self.write(SETTINGS_0_2_10)
        loaded = load_settings(self.home).to_dict()
        for key in REMOVED_KEYS:
            self.assertNotIn(key, loaded)
        self.assertEqual(loaded["model"], SPEECH_MODEL_ID)
        kept = {k: v for k, v in SETTINGS_0_2_10.items() if k not in REMOVED_KEYS | {"model"}}
        self.assertEqual({k: loaded[k] for k in kept}, kept)
        self.assertEqual({k: loaded[k] for k in NEW_DEFAULTS}, NEW_DEFAULTS)

    def test_the_removed_keys_are_the_six_of_rem_1_and_mig_3(self):
        self.assertEqual(set(REMOVED_KEYS), {"taxonomy", "jev_enabled", "jev_key_source",
                                             "jev_key_account", "naming_prompt", "retain_audio"})

    def test_any_old_model_value_becomes_the_catalogue_id(self):
        for model in ("turbo", "mlx-community/whisper-large-v3-turbo", "/a/local/model", ""):
            with self.subTest(model=model):
                self.write({"model": model})
                self.assertEqual(load_settings(self.home).model, SPEECH_MODEL_ID)

    def test_resaving_drops_the_old_keys_from_the_file(self):
        self.write(SETTINGS_0_2_10)
        save_settings(self.home, load_settings(self.home))
        on_disk = json.loads(settings_path(self.home).read_text(encoding="utf-8"))
        self.assertFalse(set(on_disk) & REMOVED_KEYS)
        self.assertEqual(on_disk["model"], SPEECH_MODEL_ID)
        self.assertEqual(Settings(**{k: v for k, v in on_disk.items()}), load_settings(self.home))

    def test_an_unknown_key_is_still_refused_on_load(self):
        self.write({"language": "en", "color": "blue"})
        with self.assertRaisesRegex(ValueError, "color"):
            load_settings(self.home)

    def test_defaults(self):
        settings = Settings()
        self.assertEqual(settings.model, SPEECH_MODEL_ID)
        self.assertEqual({k: settings.to_dict()[k] for k in NEW_DEFAULTS}, NEW_DEFAULTS)
        self.assertEqual(settings.transcripts_dir, "")

    def test_defaults_are_not_shared_mutable_objects(self):
        a = Settings().to_dict()
        a["day_parts"].append("23:00")
        self.assertEqual(Settings().to_dict()["day_parts"], NEW_DEFAULTS["day_parts"])
        self.assertIsInstance(Settings().day_parts, tuple)

    def test_the_children_get_the_catalogue_id_and_no_retention_switch(self):
        env = settings_env(self.home, Settings())
        self.assertEqual(env["ESCUCHITO_MODEL"], SPEECH_MODEL_ID)
        self.assertNotIn("ESCUCHITO_RETAIN_AUDIO", env)


class ValidateTests(unittest.TestCase):
    def assertRefused(self, **values):
        with self.assertRaises(ValueError):
            validate(values)

    def test_removed_and_unknown_keys_are_refused(self):
        for key in sorted(REMOVED_KEYS | {"key", "color"}):
            with self.subTest(key=key):
                self.assertRefused(**{key: True})

    def test_model_must_be_the_catalogue_id(self):
        validate({"model": SPEECH_MODEL_ID})
        for model in ("turbo", "", 3, None):
            with self.subTest(model=model):
                self.assertRefused(model=model)

    def test_audio_retention_days(self):
        for value in (30, 90, 365, None):
            self.assertEqual(validate({"audio_retention_days": value})["audio_retention_days"], value)
        for value in (0, -1, 31, 30.0, "30", True, 3650):
            with self.subTest(value=value):
                self.assertRefused(audio_retention_days=value)

    def test_day_parts(self):
        for parts in (["04:00", "12:00", "17:00", "22:00"], ["05:30", "11:00", "18:15", "00:30"]):
            self.assertEqual(validate({"day_parts": parts})["day_parts"], tuple(parts))
        for parts in (["04:00", "12:00", "17:00"], ["04:00", "12:00", "17:00", "22:00", "23:00"],
                      ["04:00", "12:00", "12:00", "22:00"], ["12:00", "04:00", "17:00", "22:00"],
                      ["4:00", "12:00", "17:00", "22:00"], ["04:00", "12:00", "17:00", "24:00"],
                      ["04:00", "12:60", "17:00", "22:00"], "04:00", None, [4, 12, 17, 22]):
            with self.subTest(parts=parts):
                self.assertRefused(day_parts=parts)

    def test_booleans(self):
        for key in ("suggest_names", "notice_1_0_0_shown"):
            validate({key: True})
            for value in (1, "true", None):
                with self.subTest(key=key, value=value):
                    self.assertRefused(**{key: value})

    def test_disk_free_floor_gb(self):
        for value in (0, 5, 2.5, 1000):
            self.assertEqual(validate({"disk_free_floor_gb": value})["disk_free_floor_gb"], value)
        for value in (-1, True, "5", None, float("nan"), float("inf"), 10001):
            with self.subTest(value=value):
                self.assertRefused(disk_free_floor_gb=value)

    def test_a_valid_1_0_0_file_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            changed = Settings(audio_retention_days=None, day_parts=["05:00", "12:00", "18:00", "23:00"],
                               suggest_names=True, disk_free_floor_gb=2.5, notice_1_0_0_shown=True)
            save_settings(Path(tmp), changed)
            self.assertEqual(load_settings(Path(tmp)), changed)


if __name__ == "__main__":
    unittest.main()
