"""The setting ``auto_update_when_idle``: install updates automatically when idle.

On by default (an organisation's Macs update with no action from anyone), a boolean refused
by name when it is anything else, by ``validate`` and so by ``settings.set`` and by loading a
file; an older file without it loads with it on. Changing it restarts nothing and is taken
while capture runs, and wakes the sleeping updater so it reads it at once.
"""
import json
import tempfile
import unittest
from dataclasses import fields
from pathlib import Path
from unittest import mock

from escuchito_core.app_service import AppService
from escuchito_core.settings import Settings, load_settings, save_settings, settings_path, validate
from escuchito_core.updater import auto, service as updater_service

REFUSED = r"^auto_update_when_idle must be a boolean$"
NOT_BOOLEANS = (0, 1, None, "true", "", [], {}, 1.0)


class Home(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def write(self, data) -> None:
        settings_path(self.home).write_text(json.dumps(data), encoding="utf-8")


class SettingTests(Home):
    def test_on_by_default_and_for_an_older_file_without_the_key(self):
        self.assertIs(Settings().auto_update_when_idle, True)
        self.assertIs(load_settings(self.home).auto_update_when_idle, True)
        older = Settings(language="es").to_dict()
        del older["auto_update_when_idle"]
        self.write(older)
        self.assertIs(load_settings(self.home).auto_update_when_idle, True)

    def test_a_boolean_is_kept_and_saved(self):
        for value in (True, False):
            with self.subTest(value=value):
                self.assertIs(validate({"auto_update_when_idle": value})["auto_update_when_idle"], value)
                save_settings(self.home, Settings(auto_update_when_idle=value))
                on_disk = json.loads(settings_path(self.home).read_text(encoding="utf-8"))
                self.assertIs(on_disk["auto_update_when_idle"], value)
                self.assertIs(load_settings(self.home).auto_update_when_idle, value)

    def test_anything_else_is_refused_by_name(self):
        for value in NOT_BOOLEANS:
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, REFUSED):
                    validate({"auto_update_when_idle": value})
                self.write({"auto_update_when_idle": value})
                with self.assertRaisesRegex(ValueError, REFUSED):
                    load_settings(self.home)

    def test_it_is_a_field_of_settings(self):
        self.assertIn("auto_update_when_idle", {f.name for f in fields(Settings)})


class AppTests(Home):
    def app(self, **settings) -> AppService:
        app = AppService(home=self.home, transcripts_dir=self.root / "out", popen_factory=mock.Mock(),
                         settings=Settings(consent_accepted=True, **settings))
        self.addCleanup(app._stop.set)
        return app

    def test_settings_set_turns_it_off_and_on_without_a_restart_even_while_recording(self):
        app = self.app()
        updater_service.handlers(app.ctx)
        status = lambda: updater_service.handlers(app.ctx)["updater.status"](None)["auto"]["enabled"]
        self.assertIs(status(), True)
        with mock.patch.object(app, "_restart_children") as restart, \
                mock.patch.object(app, "_snapshot", return_value={"state": "recording"}):
            reply = app._settings_set({"values": {"auto_update_when_idle": False}})
        restart.assert_not_called()
        self.assertIs(reply["auto_update_when_idle"], False)
        self.assertIs(status(), False)
        self.assertIs(load_settings(self.home).auto_update_when_idle, False)
        app._settings_set({"values": {"auto_update_when_idle": True}})
        self.assertIs(status(), True)

    def test_changing_it_wakes_the_sleeping_updater_and_nothing_else_does(self):
        app = self.app()
        updater_service.handlers(app.ctx)
        with mock.patch.object(auto.engine_for(app.ctx), "wake") as wake:
            app._settings_set({"values": {"auto_update_when_idle": False}})
            self.assertEqual(wake.call_count, 1)
            app._settings_set({"values": {"auto_update_when_idle": False}})
            app._settings_set({"values": {"language": "es"}})
            self.assertEqual(wake.call_count, 1, "no change to it: no wake")
            app._settings_set({"values": {"auto_update_when_idle": True}})
            self.assertEqual(wake.call_count, 2)

    def test_settings_set_refuses_a_value_that_is_not_a_boolean(self):
        app = self.app(auto_update_when_idle=False)
        with self.assertRaisesRegex(ValueError, REFUSED):
            app._settings_set({"values": {"auto_update_when_idle": "yes"}})
        self.assertIs(app.settings.auto_update_when_idle, False)


if __name__ == "__main__":
    unittest.main()
