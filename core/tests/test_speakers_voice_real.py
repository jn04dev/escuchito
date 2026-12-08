"""SAT-12 at the core with the real voiceprint model on synthetic `say` voices (lane
L12's in-lane part of SAT-12).

Each recording is a fixture of two `say` voices taking turns, made by
``build/fixtures/say_fixture.py`` (plan 5.3), kept as ``.m4a`` (AUD-2), with its speakers
stored from the fixture's manifest, as lane L11's step would label them, so that only
this lane's work is under test. The voiceprint step runs with the real 3D-Speaker model
(``voiceprints.Embedder``), found through ``models.store.resolve``, patched to answer from
``ESCUCHITO_SPEAKER_MODELS``: a folder holding the catalogue's CAM++ file, in any
sub-folder.

Skipped, with the reason named, where ``sherpa_onnx`` is not installed (the 5a743e6
suite environment; run these with lane L01's environment, T0-3), where that folder is not
set, or where ``say`` or ``afconvert`` is missing.
"""
import importlib.util
import json
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.speakers import constants, voice_job, voiceprints

from tests._speakers_fakes import NOW, kept_m4a
from tests._voices_fakes import VoiceJobTestCase

FIXTURE_SCRIPT = Path(__file__).resolve().parents[2] / "build" / "fixtures" / "say_fixture.py"
MODELS_DIR = os.environ.get("ESCUCHITO_SPEAKER_MODELS", "")
CAMPP = constants.VOICEPRINT_MODEL_ID + ".onnx"
VOICES = [("Daniel", "en"), ("Samantha", "en")]   # synthetic voices; L11 measured them 0.26 to 0.28 alike


def _model():
    return next(iter(sorted(Path(MODELS_DIR).rglob(CAMPP))), None) if MODELS_DIR else None


def _why_skip():
    if importlib.util.find_spec("sherpa_onnx") is None:
        return "sherpa-onnx is not installed here: run with lane L01's environment (T0-3)"
    if _model() is None:
        return "ESCUCHITO_SPEAKER_MODELS does not name a folder holding the CAM++ voiceprint model"
    if not (shutil.which("say") and Path("/usr/bin/afconvert").exists()):
        return "macOS say or afconvert is missing"
    return None


def _say_fixture():
    spec = importlib.util.spec_from_file_location("say_fixture", FIXTURE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipIf(_why_skip(), _why_skip())
class RealSuggestionTests(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.embedder = voiceprints.Embedder()
        self.addCleanup(self.embedder.release)
        self.enterContext(mock.patch.object(voice_job, "EMBEDDER", self.embedder))
        self.enterContext(mock.patch("escuchito_core.models.store.resolve",
                                     side_effect=lambda model_id, paths: _model()
                                     if model_id == constants.VOICEPRINT_MODEL_ID else None))
        self.made = 0

    def recording(self, seconds, turn_seconds, seed):
        """A published, labelled recording of ``VOICES`` taking turns; returns the session
        id and ``{voice: speaker id}``."""
        sf = _say_fixture()
        self.made += 1
        wav = self.root / f"fixture-{self.made}.wav"
        manifest = sf.make_fixture(wav, [sf.Speaker(v, lang) for v, lang in VOICES], seconds, turn_seconds,
                                   seed=seed)
        sid = self.conn.execute(
            "INSERT INTO sessions(uuid, kind, status, started_at, created_at, updated_at, speakers_status) "
            "VALUES (?, 'ingest', 'published', ?, ?, ?, 'ready')", (f"say-{self.made}", NOW, NOW, NOW)).lastrowid
        lines = [[t["start_s"], t["end_s"], t["text"], None] for t in manifest["turns"]]
        self.paths.kept_dir.mkdir(parents=True, exist_ok=True)
        kept = self.paths.kept_dir / f"say-{self.made}.m4a"
        kept_m4a(wav, kept)
        self.conn.execute(
            "INSERT INTO segments(session_id, seq, source, status, started_at, start_reason, duration_s, "
            "asr_segments, kept_audio_state, kept_audio_format, kept_audio_path) VALUES (?, 1, 'file', "
            "'transcribed', ?, 'ingest', ?, ?, 'kept', 'm4a', ?)",
            (sid, NOW, manifest["seconds"], json.dumps(lines), str(kept)))
        ids = {}
        for label, spec in enumerate(manifest["speakers"], start=1):
            turns = [(t["start_s"], t["end_s"]) for t in manifest["turns"] if t["speaker"] == spec["id"]]
            ids[spec["voice"]] = self.conn.execute(
                "INSERT INTO speakers(session_id, label, talk_s, created_at) VALUES (?, ?, ?, ?)",
                (sid, label, sum(e - s for s, e in turns), NOW)).lastrowid
            self.conn.executemany("INSERT INTO speaker_turns(session_id, speaker_id, start_s, end_s, source) "
                                  "VALUES (?, ?, ?, ?, 'engine')", [(sid, ids[spec["voice"]], s, e) for s, e in turns])
        return sid, ids

    def offered(self):
        return {(r[0], r[1]): r[2] for r in self.conn.execute(
            "SELECT speaker_id, person_id, score FROM speaker_suggestions WHERE state = 'offered'")}

    def test_sat_12_at_the_core_with_the_real_model(self):
        # Two 120 s recordings, 15 s turns: each voice speaks alone for over 40 s in each.
        _first, one = self.recording(120, 15, seed=1)
        second, two = self.recording(120, 15, seed=2)
        a = self.call("speakers.name", {"speaker_id": one["Daniel"], "name": "Person A"})["person_id"]
        # Switch off: nothing compared, offered or stored.
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual((self.prints(), self.offered()), ([], {}))
        # Switch on: a voiceprint for the named person only; the same voice is offered, the other is not.
        self.switch(True)
        self.run_steps()
        self.assertEqual([(p["person_id"], p["source_speaker_id"]) for p in self.prints()], [(a, one["Daniel"])])
        offered = self.offered()
        self.assertEqual(list(offered), [(two["Daniel"], a)], offered)
        score = offered[(two["Daniel"], a)]
        self.assertGreaterEqual(score, constants.SUGGEST_MIN_SCORE)
        self.assertIsNone(self.speaker(two["Daniel"])["person_id"])   # nothing named until Yes
        print(f"\nSAT-12 real model: the same voice scored {score:.3f}")
        # Not them: not offered again, even when every voice is checked again.
        self.call("speakers.suggestion", {"speaker_id": two["Daniel"], "person_id": a, "answer": "not_them"})
        third, three = self.recording(120, 15, seed=3)
        self.run_steps()
        self.assertEqual([k for k, _p in self.offered()], [three["Daniel"]])
        # Off: no suggestion shown, the voiceprint kept; on again: offered again.
        self.switch(False)
        self.assertEqual(self.call("speakers.suggestion", {"session_id": third})["suggestions"], [])
        self.assertEqual(len(self.prints()), 1)
        self.switch(True)
        self.assertEqual([s["speaker_id"] for s in self.call("speakers.suggestion", {"session_id": third})
                          ["suggestions"]], [three["Daniel"]])
        # A recording where that voice has under 30 s alone: no suggestion, and naming it stores none.
        fourth, four = self.recording(45, 7.5, seed=4)
        self.run_steps()
        self.assertNotIn(four["Daniel"], [k for k, _p in self.offered()])
        self.call("speakers.name", {"speaker_id": four["Daniel"], "person_id": a})
        self.run_steps()
        self.assertEqual(len(self.prints()), 1)
        # "Delete all saved voices", after the confirm.
        self.assertEqual(self.call("people.delete_voiceprints", {"confirm": True}), {"voiceprints": 1})
        self.assertEqual(self.prints(), [])
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual(self.prints(), [])


if __name__ == "__main__":
    unittest.main()
