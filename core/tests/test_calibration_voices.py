"""``build/calibration/voices.py``: the naming limits tried on a store's own voices."""
import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path

from tests._voices_fakes import VoicesTestCase

SCRIPT = Path(__file__).resolve().parents[2] / "build" / "calibration" / "voices.py"


def tool():
    spec = importlib.util.spec_from_file_location("calibration_voices", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VoicesTests(VoicesTestCase):
    def person(self, name, recordings, voice):
        for n in range(recordings):
            _sid, (k,) = self.labelled([[(0, 400)]])
            person = self.call("speakers.name", {"speaker_id": k, "name": name} if n == 0 else
                               {"speaker_id": k, "person_id": person})["person_id"]
            self.stored_print(person, k, voice=voice)
        return person

    def test_each_voice_is_tried_with_and_without_its_person(self):
        a, b = self.person("Person A", 11, 0), self.person("Person B", 4, 1)
        module = tool()
        known, strangers = module.trials(self.conn, module.constants.VOICEPRINT_MODEL_ID)
        self.assertEqual((len(known), len(strangers)), (15, 15))
        self.assertTrue(all(m.person_id == pid for pid, m in known))
        self.assertEqual({m.sessions for pid, m in known if pid == a}, {10})   # not the one tried
        self.assertTrue(all(m.person_id == (b if pid == a else a) for pid, m in strangers))
        text = module.report(known, strangers)
        self.assertIn("right person first: 15 of 15", text)
        self.assertIn("0.88, 0.86: 15 rightly, 0 wrongly   <- the app's limits", text)

    def test_it_runs_on_a_store_and_prints_no_name(self):
        self.person("Person A", 3, 0), self.person("Person B", 3, 1)
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        done = subprocess.run([sys.executable, str(SCRIPT), str(self.paths.store)], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("6 known voices", done.stdout)
        self.assertNotIn("Person A", done.stdout)


if __name__ == "__main__":
    unittest.main()
