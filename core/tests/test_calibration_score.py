"""``build/calibration/score.py``: per-section WER scoring of the calibration clip."""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCORE_PATH = ROOT / "build" / "calibration" / "score.py"


def _load_score_module():
    spec = importlib.util.spec_from_file_location("calibration_score", SCORE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load calibration scoring module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


score = _load_score_module()


class CalibrationScoreTest(unittest.TestCase):
    def test_known_per_section_wer_and_spanish_selection_floor(self):
        references = {
            "es": "uno dos tres cuatro cinco seis siete ocho nueve diez",
            "en": "one two three four five",
            "code-switch": "hola friend write codigo",
        }
        hypotheses = {
            "es": "uno dos tres cuatro cinco seis siete ocho nueve error",
            "en": "one two three four five extra",
            "code-switch": "hola friend codigo",
        }

        result = score.score_calibration(
            references, hypotheses, tier="floor", platform_name="test-platform"
        )

        self.assertAlmostEqual(result["sections"]["es"]["wer"], 0.1)
        self.assertAlmostEqual(result["sections"]["en"]["wer"], 0.2)
        self.assertAlmostEqual(result["sections"]["code_switch"]["wer"], 0.25)
        self.assertEqual(result["selection_floor"]["section"], "es")
        self.assertAlmostEqual(result["selection_floor"]["wer"], 0.1)
        self.assertTrue(result["selection_floor"]["passes"])
        self.assertFalse(result["passes"])

    def test_target_and_floor_limits_are_applied_per_section(self):
        references = {
            "es": "uno dos tres cuatro cinco seis siete ocho nueve diez once doce trece",
            "en": "one two three four five six seven eight nine ten eleven twelve thirteen",
            "code_switch": "hola one dos three cuatro five seis seven ocho nine diez once code",
        }
        hypotheses = {
            section: text.rsplit(" ", 1)[0]
            for section, text in references.items()
        }

        target = score.score_calibration(references, hypotheses, tier="target")
        floor = score.score_calibration(references, hypotheses, tier="floor")

        self.assertTrue(target["passes"])
        self.assertTrue(floor["passes"])
        for section in score.SECTION_NAMES:
            self.assertAlmostEqual(target["sections"][section]["wer"], 1 / 13)
            self.assertEqual(target["sections"][section]["limit"], 0.08)
            self.assertEqual(floor["sections"][section]["limit"], 0.15)

    def test_cli_scores_combined_json_fixture(self):
        fixture = {
            "sections": {
                "es": {
                    "reference": "hola mundo",
                    "hypothesis": "hola mundo",
                },
                "en": {
                    "reference": "hello world",
                    "hypothesis": "hello world",
                },
                "code-switch": {
                    "reference": "hola world",
                    "hypothesis": "hola world",
                },
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            fixture_path = Path(temp_dir) / "fixture.json"
            fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
            process = subprocess.run(
                [sys.executable, str(SCORE_PATH), str(fixture_path), "--tier", "target"],
                capture_output=True,
                text=True,
            )

        self.assertEqual(process.returncode, 0, msg=process.stderr)
        output = json.loads(process.stdout)
        self.assertTrue(output["passes"])
        self.assertEqual(output["selection_floor"]["section"], "es")
        self.assertEqual(output["sections"]["code_switch"]["wer"], 0.0)


if __name__ == "__main__":
    unittest.main()
