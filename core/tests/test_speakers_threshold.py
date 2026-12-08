"""The setting ``speaker_threshold`` reaches the speaker step (SPK-14 in spec revision 5):
read from the settings file before each labelling job is claimed, passed to the pipeline
built for that job, kept by a job already running, and never replaced by a value the user
did not choose when the file does not read.

The real job and the real ``diarize.SpeakerModels`` over the stand-in ``sherpa_onnx`` of
``test_speakers_models`` (lane L11's seam), with each pipeline's clustering settings
recorded as it is built.
"""
import gc
import json
import logging
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import reconciler
from escuchito_core.library import change_mark
from escuchito_core.settings import Settings, settings_path
from escuchito_core.speakers import diarize, job

from tests._speakers_fakes import SpeakerJobTestCase
from tests.test_speakers_models import fake_sherpa

TWO_VOICES = [(60.0, [(0, 20, 0), (21, 38, 1)])]


class ThresholdCase(SpeakerJobTestCase):
    def setUp(self):
        super().setUp()
        self.sherpa = fake_sherpa()
        self.built = []   # the clustering of each pipeline built: (threshold, num_clusters)
        self.alive = []   # how many pipelines were still alive as each one was built
        built, alive, sherpa = self.built, self.alive, self.sherpa
        base = sherpa.OfflineSpeakerDiarization

        class Recorded(base):
            def __init__(self, config):
                gc.collect()
                alive.append(len(sherpa.pipelines))
                built.append((config.clustering.threshold, config.clustering.num_clusters))
                super().__init__(config)

        self.sherpa.OfflineSpeakerDiarization = Recorded
        self.holder = diarize.SpeakerModels()
        self.addCleanup(self.holder.release)
        self.enterContext(mock.patch.dict(sys.modules, {"sherpa_onnx": self.sherpa}))
        self.enterContext(mock.patch.object(job, "MODELS", self.holder))
        self.enterContext(mock.patch.object(diarize.SpeakerModels, "_resolve",
                                            return_value=(Path("segmentation.onnx"), Path("voiceprint.onnx"))))
        # The step logs a file that does not read once, not on every tick: start each test
        # with no failure seen (``create``: the name does not exist before this lane).
        self.enterContext(mock.patch.object(job, "_settings_unreadable", False, create=True))

    def write(self, data: bytes) -> None:
        settings_path(self.paths.home).write_bytes(data)

    def choose(self, value) -> None:
        """The file as the app writes it, with every other key at its default."""
        data = Settings().to_dict()
        data["speaker_threshold"] = value
        self.write(json.dumps(data).encode())

    def thresholds(self) -> list:
        return [t for t, _ in self.built]


class ThePipelineTests(ThresholdCase):
    def test_the_pipeline_clusters_at_the_value_chosen_in_settings(self):
        self.choose(0.95)
        sid = self.store.recording(TWO_VOICES)
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual(self.built, [(0.95, -1)])   # still no speaker count given

    def test_the_worker_log_says_at_which_threshold_a_recording_was_labelled(self):
        # Nothing in the store records it (no new column), so the log is where it shows.
        self.choose(1.05)
        sid = self.store.recording(TWO_VOICES)
        with self.assertLogs("escuchito_core.speakers", "INFO") as logs:
            self.step()
        labelled = [r.getMessage() for r in logs.records if "labelled" in r.getMessage()]
        self.assertEqual(len(labelled), 1, labelled)
        self.assertIn(f"recording {sid} labelled at threshold 1.05:", labelled[0])

    def test_with_no_settings_file_or_an_older_one_the_pipeline_clusters_at_0_8(self):
        first = self.store.recording(TWO_VOICES)
        self.step()                                       # no settings file at all
        self.write(json.dumps({"language": "es", "suggest_names": True}).encode())   # older
        second = self.store.recording(TWO_VOICES)
        self.step()
        self.assertEqual([self.store.status(first)[0], self.store.status(second)[0]], ["ready", "ready"])
        self.assertEqual(self.built, [(0.8, -1), (0.8, -1)])

    def test_a_holder_loaded_at_another_threshold_builds_a_new_pipeline(self):
        self.assertTrue(self.holder.load(self.paths, 0.9))
        self.assertTrue(self.holder.load(self.paths, 0.9))   # loaded already at this value
        self.assertTrue(self.holder.load(self.paths, 1.05))
        self.assertEqual(self.thresholds(), [0.9, 1.05])
        self.assertEqual(self.alive, [0, 0])   # the old pipeline went before the new was built


class ChangeTests(ThresholdCase):
    def test_a_change_reaches_the_next_job_and_not_the_running_one(self):
        self.enterContext(mock.patch("escuchito_core.speakers.constants.PIECE_S", 20.0))
        self.choose(0.9)
        first = self.store.recording(TWO_VOICES)
        second = self.store.recording(TWO_VOICES)
        # The user changes the setting while the first job is between its pieces.
        self.step(between_units=lambda: self.choose(1.05))
        self.assertEqual(self.store.status(first)[0], "ready")
        self.assertEqual(self.thresholds(), [0.9])        # one pipeline, built before the change
        self.assertEqual(self.store.status(second)[0], "pending")
        self.step()
        self.assertEqual(self.store.status(second)[0], "ready")
        self.assertEqual(self.thresholds(), [0.9, 1.05])

    def test_through_the_workers_reconciler_a_change_needs_no_restart(self):
        # One Reconciler for the worker's whole life, as ``WorkerCoordinator`` holds it.
        self.choose(0.9)
        worker = reconciler.Reconciler(self.conn, self.paths, settings=Settings())
        worker.tick()                                     # the first pass: start-up only
        first = self.store.recording(TWO_VOICES)
        worker.tick()
        self.choose(1.05)
        second = self.store.recording(TWO_VOICES)
        worker.tick()
        self.assertEqual([self.store.status(first)[0], self.store.status(second)[0]], ["ready", "ready"])
        self.assertEqual(self.thresholds(), [0.9, 1.05])
        self.assertFalse(self.holder.loaded)              # nothing held past its job (NFR-2)

    def test_a_labelled_recording_is_left_as_it_is(self):
        first = self.store.recording(TWO_VOICES)
        self.step()                                       # labelled at the default
        before = (self.store.status(first), self.store.speakers(first),
                  [self.store.turns(first, s["id"]) for s in self.store.speakers(first)],
                  {s["clip_path"]: Path(s["clip_path"]).read_bytes() for s in self.store.speakers(first)})
        self.choose(1.1)
        second = self.store.recording(TWO_VOICES)
        for _ in range(3):
            self.step()
        self.assertEqual(self.thresholds(), [0.8, 1.1])   # the new value labels the next one only
        after = (self.store.status(first), self.store.speakers(first),
                 [self.store.turns(first, s["id"]) for s in self.store.speakers(first)],
                 {s["clip_path"]: Path(s["clip_path"]).read_bytes() for s in self.store.speakers(first)})
        self.assertEqual(after, before)
        self.assertEqual(self.store.status(second)[0], "ready")


class UnreadableFileTests(ThresholdCase):
    BROKEN = {
        "not JSON": b'{"speaker_threshold": 0.9',
        "not an object": b"[0.9]",
        "out of range": b'{"speaker_threshold": 2.0}',
        "not a number": b'{"speaker_threshold": "0.9"}',
        "another key refused": b'{"speaker_threshold": 0.9, "language": "fr"}',
        "not UTF-8": b'{"speaker_threshold": 0.9, "language": "\xff"}',
        "nested too deep": b"[" * 100_000 + b"]" * 100_000,   # RecursionError, not ValueError
    }

    def rows(self, sid):
        """What the transcript is: its session row but the speaker columns, its segments."""
        session = dict(self.conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone())
        segments = [dict(r) for r in self.conn.execute(
            "SELECT * FROM segments WHERE session_id = ? ORDER BY seq", (sid,))]
        return session, segments

    def test_no_job_is_claimed_it_is_logged_once_and_the_job_goes_on_once_the_file_reads(self):
        for name, data in self.BROKEN.items():
            with self.subTest(file=name):
                self.write(data)
                sid = self.store.recording(TWO_VOICES)
                transcript = Path(self.rows(sid)[0]["transcript_path"]).read_bytes()
                with self.assertLogs("escuchito_core.speakers", "INFO") as logs:
                    self.step()
                    mark, rows = change_mark.current(self.conn), self.rows(sid)
                    self.step()
                    self.step()
                self.assertEqual(self.store.status(sid), ("pending", 0))   # waits, uncounted
                self.assertEqual(self.built, [])                           # no pipeline at all
                warned = [r.getMessage() for r in logs.records if r.levelno >= logging.WARNING]
                self.assertEqual(len(warned), 1, warned)                   # once, not per tick
                self.assertFalse(self.holder.loaded)
                self.assertEqual(self.store.speakers(sid), [])
                self.assertEqual(self.rows(sid), rows)                     # the transcript is
                self.assertEqual(change_mark.current(self.conn), mark)     # untouched, no churn
                self.assertEqual(Path(rows[0]["transcript_path"]).read_bytes(), transcript)
                self.choose(0.9)                                           # it reads again
                self.step()
                self.assertEqual(self.store.status(sid), ("ready", 0))
                self.assertEqual(self.built, [(0.9, -1)])
                self.built.clear()

    def test_a_file_the_worker_may_not_read_holds_the_queue_too(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a file whatever its mode")
        self.choose(0.9)
        os.chmod(settings_path(self.paths.home), 0)
        self.addCleanup(os.chmod, settings_path(self.paths.home), 0o600)
        sid = self.store.recording(TWO_VOICES)
        with self.assertLogs("escuchito_core.speakers", "INFO") as logs:
            self.step()
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertTrue([r for r in logs.records if r.levelno >= logging.WARNING])
        os.chmod(settings_path(self.paths.home), 0o600)
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual(self.thresholds(), [0.9])

    def test_the_last_good_settings_of_the_reconciler_are_not_used_either(self):
        # The reconciler keeps the last good settings when the file breaks; the speaker
        # step must still wait, not label at a value the file no longer says.
        self.choose(0.9)
        worker = reconciler.Reconciler(self.conn, self.paths, settings=Settings())
        worker.tick()
        self.write(b"{")
        sid = self.store.recording(TWO_VOICES)
        with self.assertLogs("escuchito_core", "WARNING"):   # the reconciler's and the step's
            worker.tick()
            worker.tick()
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertEqual(self.built, [])
        self.choose(1.0)
        worker.tick()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual(self.thresholds(), [1.0])


if __name__ == "__main__":
    unittest.main()
