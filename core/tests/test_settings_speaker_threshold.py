"""The speaker threshold as a setting (SPK-14 in spec revision 5, the SPK-T ruling of
2026-11-23): ``speaker_threshold``, a number from 0.7 to 1.1 inclusive, 0.8 by default,
refused by name when it is anything else, by ``validate`` and so by ``settings.set`` and
by loading a file. Expected values are copied from the spec, not from the code.
"""
import json
import math
import tempfile
import unittest
from dataclasses import fields
from pathlib import Path
from unittest import mock

from escuchito_core.app_service import AppService
from escuchito_core.settings import Settings, load_settings, save_settings, settings_path, validate
from escuchito_core.speakers import constants

REFUSED = r"^speaker_threshold must be a number from 0\.7 to 1\.1$"
ACCEPTED = (0.7, 0.75, 0.8, 0.95, 1.0, 1.1, 1)
NOT_NUMBERS = (True, False, None, "0.8", "1", "", [0.8], [[0.8]], [], {"value": 0.8}, {})
OUT_OF_RANGE = (math.nextafter(0.7, 0.0), math.nextafter(1.1, 2.0), 0, 2, -0.8, 0.0, 7, 1e308,
                float("nan"), float("inf"), float("-inf"), 10 ** 400, -(10 ** 400))
REFUSED_VALUES = NOT_NUMBERS + OUT_OF_RANGE


def label(value) -> str:
    """A short name for a subtest: the very large integers print in full otherwise."""
    text = repr(value)
    return text if len(text) <= 30 else f"{text[:12]}...({len(text)} characters)"


class Home(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def write(self, data) -> None:
        settings_path(self.home).write_text(json.dumps(data), encoding="utf-8")


class DefaultTests(Home):
    def test_the_default_is_0_8(self):
        self.assertEqual(Settings().speaker_threshold, 0.8)
        self.assertEqual(load_settings(self.home).speaker_threshold, 0.8)   # no file yet

    def test_the_default_is_written_once_in_the_speaker_constants(self):
        # One place (constants.CLUSTER_THRESHOLD): a second literal 0.8 is another object.
        self.assertIs(Settings().speaker_threshold, constants.CLUSTER_THRESHOLD)

    def test_an_older_file_without_the_key_loads_with_0_8_and_gains_it_when_saved(self):
        older = Settings(language="es", suggest_names=True).to_dict()
        del older["speaker_threshold"]
        for data in (older, {"language": "es", "model": "turbo", "retain_audio": True}):
            with self.subTest(keys=sorted(data)):
                self.write(data)
                loaded = load_settings(self.home)
                self.assertEqual(loaded.speaker_threshold, 0.8)
                save_settings(self.home, loaded)
                saved = json.loads(settings_path(self.home).read_text(encoding="utf-8"))
                self.assertEqual(saved["speaker_threshold"], 0.8)


class AcceptedTests(Home):
    def test_numbers_from_0_7_to_1_1_inclusive_are_accepted_as_floats(self):
        for value in ACCEPTED:
            with self.subTest(value=label(value)):
                got = validate({"speaker_threshold": value})["speaker_threshold"]
                self.assertEqual(got, value)
                self.assertIs(type(got), float)

    def test_a_chosen_value_is_saved_as_a_plain_json_number_and_loads_back(self):
        save_settings(self.home, Settings(speaker_threshold=1.05))
        on_disk = json.loads(settings_path(self.home).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["speaker_threshold"], 1.05)    # a top-level number, as the other keys
        self.assertEqual(load_settings(self.home).speaker_threshold, 1.05)


class RefusedTests(Home):
    def test_validate_refuses_each_by_name(self):
        for value in REFUSED_VALUES:
            with self.subTest(value=label(value)), self.assertRaisesRegex(ValueError, REFUSED):
                validate({"speaker_threshold": value})

    def test_loading_a_file_refuses_each_by_name(self):
        for value in REFUSED_VALUES:
            with self.subTest(value=label(value)):
                self.write({"language": "es", "speaker_threshold": value})
                with self.assertRaisesRegex(ValueError, REFUSED):
                    load_settings(self.home)

    def test_settings_set_refuses_each_by_name_and_keeps_the_value_and_the_file(self):
        app = AppService(home=self.home, transcripts_dir=self.root / "out",
                         popen_factory=mock.Mock(), settings=Settings(speaker_threshold=0.9))
        save_settings(self.home, app.settings)
        before = settings_path(self.home).read_bytes()
        for value in REFUSED_VALUES:
            with self.subTest(value=label(value)):
                with self.assertRaisesRegex(ValueError, REFUSED):
                    app._settings_set({"values": {"speaker_threshold": value}})
                self.assertEqual(app.settings.speaker_threshold, 0.9)
                self.assertEqual(settings_path(self.home).read_bytes(), before)


class EverySinkTests(Home):
    """Each place that lists every settings key carries this one (the brief's item 5)."""

    def test_every_list_of_every_key_carries_speaker_threshold(self):
        keys = {f.name for f in fields(Settings)}
        self.assertIn("speaker_threshold", keys)
        app = AppService(home=self.home, transcripts_dir=self.root / "out",
                         popen_factory=mock.Mock(), settings=Settings(consent_accepted=True))
        with mock.patch.object(app, "_restart_children") as restart:
            set_result = app._settings_set({"values": {"speaker_threshold": 1.1}})
        restart.assert_not_called()   # the next job reads it: no worker restart
        sinks = {
            "Settings.to_dict": app.settings.to_dict(),
            "settings.get": app._settings_get(None),
            "settings.set": set_result,
            "status (the method and the push)": app._snapshot()["settings"],
            "settings.json": json.loads(settings_path(self.home).read_text(encoding="utf-8")),
        }
        for name, listed in sinks.items():
            with self.subTest(sink=name):
                self.assertEqual(set(listed), keys)
                self.assertEqual(listed["speaker_threshold"], 1.1)

    def test_a_change_is_taken_while_transcription_runs(self):
        app = AppService(home=self.home, transcripts_dir=self.root / "out",
                         popen_factory=mock.Mock(), settings=Settings(consent_accepted=True))
        with mock.patch.object(app, "_snapshot", return_value={"state": "transcribing"}), \
                mock.patch.object(app, "_restart_children") as restart:
            app._settings_set({"values": {"speaker_threshold": 0.7}})
        restart.assert_not_called()
        self.assertEqual(load_settings(self.home).speaker_threshold, 0.7)


if __name__ == "__main__":
    unittest.main()
