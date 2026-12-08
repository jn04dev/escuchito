"""The speaker step, through ``speakers.job.reconcile_step``: who gets speakers, the
labelling, the pieces and the session clock, and the models (SPK-1, SPK-2, SPK-5, SPK-14,
SPK-15, NFR-2). Containment and the crash counter are in ``test_speakers_containment``.

A real version 6 store in a scratch home, the real ``afconvert`` and the stand-in models
of ``_speakers_fakes`` (voices told apart by pitch).
"""
import threading
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import reconciler
from escuchito_core.asr.backend import ASRBackend, TranscriptionResult
from escuchito_core.library import change_mark
from escuchito_core.pipeline.transcribe import TranscriptionDriver
from escuchito_core.speakers import job

from tests._speakers_fakes import EDGE, NOW, SpeakerJobTestCase, m4a_seconds


class LabellingTests(SpeakerJobTestCase):
    def test_a_published_recording_with_kept_audio_gets_its_speakers(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1), (40, 50, 0)])])
        mark = change_mark.current(self.conn)
        self.assertGreaterEqual(self.step(), 1)
        self.assertEqual(self.store.status(sid), ("ready", 0))
        speakers = self.store.speakers(sid)
        self.assertEqual([s["label"] for s in speakers], [1, 2])          # first appearance
        self.assertTurns(self.store.turns(sid, speakers[0]["id"]), [(0, 20), (40, 50)])
        self.assertTurns(self.store.turns(sid, speakers[1]["id"]), [(21, 38)])
        self.assertAlmostEqual(speakers[0]["talk_s"], 30, delta=2 * EDGE)
        self.assertAlmostEqual(speakers[1]["talk_s"], 17, delta=2 * EDGE)
        # SPK-5: five seconds from the middle of each speaker's longest solo stretch.
        self.assertAlmostEqual(speakers[0]["clip_at_s"], 7.5, delta=EDGE)
        self.assertAlmostEqual(speakers[1]["clip_at_s"], 27.0, delta=EDGE)
        for s in speakers:
            clip = Path(s["clip_path"])
            self.assertEqual(clip.parent, self.paths.clips_dir)
            self.assertEqual(clip.suffix, ".m4a")
            self.assertAlmostEqual(m4a_seconds(clip), 5.0, delta=0.1)
        self.assertNotEqual(change_mark.current(self.conn), mark)   # the front end refreshes
        self.assertFalse((self.paths.home / job.TEMP_DIR).exists())  # decoded audio removed


class WhoGetsSpeakersTests(SpeakerJobTestCase):
    """Spec section 2: transcribed by 1.0.0, audio still kept, 20 s of speech lines."""

    def test_under_twenty_seconds_of_speech_lines_gets_no_speaker_step(self):
        sid = self.store.recording([(60.0, [(0, 10, 0), (20, 29.9, 1)])])
        self.step()
        self.assertEqual(self.store.status(sid), ("none", 0))
        self.assertEqual(self.models.loads, 0)
        self.assertEqual(self.store.speakers(sid), [])

    def test_twenty_seconds_exactly_is_enough(self):
        sid = self.store.recording([(60.0, [(0, 10, 0), (20, 30, 1)])])
        self.step()
        self.assertEqual(self.store.status(sid)[0], "ready")

    def test_lines_without_text_are_not_speech(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])],
                                   lines=[[[0, 19, "word"], [21, 38, "  "]]])
        self.step()
        self.assertEqual(self.store.status(sid), ("none", 0))

    def test_a_recording_waits_until_its_audio_is_kept(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])], kept_state=None)
        self.step()
        self.assertEqual(self.store.status(sid), (None, 0))
        self.assertEqual(self.models.loads, 0)

    def test_audio_that_expired_first_means_no_audio(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])], kept_state="expired")
        self.step()
        self.assertEqual(self.store.status(sid), ("no_audio", 0))
        self.assertEqual(self.models.loads, 0)

    def test_audio_that_expires_after_queueing_means_no_audio_not_failed(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.conn.execute("UPDATE sessions SET speakers_status = 'pending' WHERE id = ?", (sid,))
        self.conn.execute("UPDATE segments SET kept_audio_state = 'expired', kept_audio_path = NULL "
                          "WHERE session_id = ?", (sid,))
        self.step()
        self.assertEqual(self.store.status(sid), ("no_audio", 0))
        self.assertEqual(self.store.speakers(sid), [])

    def test_what_0_2_10_transcribed_is_left_alone(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])], kept_state="legacy")
        self.conn.execute("UPDATE sessions SET speakers_status = 'no_audio' WHERE id = ?", (sid,))
        mixed = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])], kept_state="legacy")
        self.step()
        self.assertEqual(self.store.status(sid), ("no_audio", 0))
        self.assertEqual(self.store.status(mixed), (None, 0))   # not changed (appendix A)

    def test_a_recording_not_yet_published_waits(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])], status="ended")
        self.step()
        self.assertEqual(self.store.status(sid), (None, 0))

    def test_a_recording_with_no_transcribed_segment_gets_none(self):
        sid = self.store.recording([("failed", 30.0)])
        self.step()
        self.assertEqual(self.store.status(sid), ("none", 0))

    def test_a_deleted_recording_is_passed_over_and_the_next_is_labelled(self):
        gone = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        keep = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)",
                          (f"review.{gone}", '{"deleted": true}'))
        self.step()
        self.assertEqual(self.store.status(gone), ("pending", 0))
        self.assertEqual(self.store.status(keep), ("ready", 0))
        self.assertEqual(self.store.speakers(gone), [])

    def test_the_oldest_queued_recording_goes_first_one_job_per_call(self):
        first = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        second = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.step()
        self.assertEqual((self.store.status(first)[0], self.store.status(second)[0]), ("ready", "pending"))
        self.step()
        self.assertEqual(self.store.status(second)[0], "ready")

    def test_with_no_speaker_models_installed_the_queue_waits(self):
        self.models.present = False
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        mark = None
        for _ in range(3):
            self.step()
            mark = mark or change_mark.current(self.conn)
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertEqual(change_mark.current(self.conn), mark)   # no churn while it waits
        self.models.present = True
        self.step()
        self.assertEqual(self.store.status(sid)[0], "ready")


class PiecesAndClockTests(SpeakerJobTestCase):
    def test_turns_sit_on_the_session_clock_across_segments_and_a_failed_one(self):
        # Clock: segment 1 at 0 (30 s), the failed segment at 30 (15 s), segment 3 at 45.
        # Voice 0 runs on from the end of segment 1 into segment 3 in the decoded audio,
        # so its turn is split where the segments meet.
        sid = self.store.recording([(30.0, [(10, 30, 0)]), ("failed", 15.0),
                                    (30.0, [(0, 10, 0), (12, 30, 1)])])
        self.step()
        a, b = self.store.speakers(sid)
        self.assertTurns(self.store.turns(sid, a["id"]), [(10, 30), (45, 55)])
        self.assertTurns(self.store.turns(sid, b["id"]), [(57, 75)])
        self.assertAlmostEqual(b["clip_at_s"], 63.5, delta=EDGE)    # middle of 57-75, minus 2.5
        self.assertAlmostEqual(a["clip_at_s"], 17.5, delta=EDGE)    # middle of 10-30 (segment 1)

    def test_a_clip_stays_inside_its_segment(self):
        sid = self.store.recording([(30.0, [(27, 30, 0), (5, 25, 1)]), (30.0, [(0, 2, 0)])],
                                   lines=[[[5, 25, "w"], [27, 30, "w"]], [[0, 2, "w"]]])
        self.step()
        a = next(s for s in self.store.speakers(sid) if s["label"] == 2)
        self.assertAlmostEqual(a["clip_at_s"], 25.0, delta=EDGE)     # 25-30, not across 30
        self.assertAlmostEqual(m4a_seconds(Path(a["clip_path"])), 5.0, delta=0.1)

    def test_pieces_are_labelled_alone_and_linked_by_voiceprint(self):
        # 20-second pieces: the stand-in numbers voices per piece by first appearance, so
        # voice 1 is "0" in the second piece; the link must still join each voice.
        self.enterContext(mock.patch("escuchito_core.speakers.constants.PIECE_S", 20.0))
        calls = []
        sid = self.store.recording([(60.0, [(0, 10, 0), (10, 30, 1), (30, 50, 0), (50, 60, 1)])])
        self.step(between_units=lambda: calls.append(self.store.status(sid)[0]))
        self.assertEqual(self.models.pieces, [20.0, 20.0, 20.0])
        self.assertEqual(calls, ["running"] * 3)            # after each piece, job held
        a, b = self.store.speakers(sid)
        self.assertTurns(self.store.turns(sid, a["id"]), [(0, 10), (30, 50)])
        self.assertTurns(self.store.turns(sid, b["id"]), [(10, 30), (50, 60)])

    def test_a_stop_puts_the_job_back_uncounted(self):
        self.enterContext(mock.patch("escuchito_core.speakers.constants.PIECE_S", 20.0))
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1), (40, 50, 0)])])
        stop = threading.Event()
        self.step(stop=stop, between_units=stop.set)
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertEqual(self.models.pieces, [20.0])
        self.assertEqual(self.store.speakers(sid), [])
        self.assertFalse(self.paths.clips_dir.exists() and any(self.paths.clips_dir.iterdir()))
        self.assertFalse((self.paths.home / job.TEMP_DIR).exists())
        self.assertFalse(self.models.loaded)


class ModelsTests(SpeakerJobTestCase):
    def test_each_job_releases_the_models_when_it_ends_even_while_jobs_wait(self):
        self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.step()
        self.assertFalse(self.models.loaded)    # a job waits, but the next drain may load speech
        self.assertEqual((self.models.loads, self.models.releases), (1, 1))
        self.step()
        self.assertFalse(self.models.loaded)
        self.assertEqual((self.models.loads, self.models.releases), (2, 2))

    def test_a_waiting_segment_goes_first_and_the_models_are_released(self):
        first = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        second = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.step()
        self.assertEqual(self.models.loads, 1)
        self.assertEqual(self.step(waiting=True), 0)
        self.assertEqual(self.models.loads, 1)  # no job started
        self.assertFalse(self.models.loaded)
        self.assertEqual((self.store.status(first)[0], self.store.status(second)[0]), ("ready", "pending"))


class SpeechModelSpy(ASRBackend):
    """The speech engine the drain loads, noting at each load whether the speaker models
    are held: NFR-2's 1,024 MB has no room for both sets at once."""

    name = "speech-spy"

    def __init__(self, speaker_models):
        self.speaker_models = speaker_models
        self.speakers_held = []

    def load(self):
        self.speakers_held.append(self.speaker_models.loaded)

    def transcribe(self, wav_path):
        return TranscriptionResult(text="speech", language="en")


class TheDrainNeverMeetsTheSpeakerModelsTests(SpeakerJobTestCase):
    """NFR-2 through the real ``Reconciler`` and the worker's own drain
    (``TranscriptionDriver.drain``), in ``WorkerCoordinator.tick``'s order: the drain, then
    one reconciler pass. A speaker job runs while a second waits, and a segment is captured
    during the job or after it: when the next drain loads the speech model, the speaker
    models are not held."""

    def setUp(self):
        super().setUp()
        self.first = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.second = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.speech = SpeechModelSpy(self.models)
        self.drain = TranscriptionDriver(self.conn, self.speech).drain
        self.reconciler = reconciler.Reconciler(self.conn, self.paths)
        self.reconciler.first_pass()   # the worker's start: the reclaim pass, no job
        self.captured = 0

    def tick(self):
        self.drain()
        self.reconciler.tick()

    def capture(self):
        """A live recording's segment, captured and waiting for transcription."""
        self.captured += 1
        sid = self.conn.execute(
            "INSERT INTO sessions(uuid, kind, status, live_state, started_at, created_at, updated_at) "
            "VALUES (?, 'live', 'open', 'capturing', ?, ?, ?)",
            (f"live-{self.captured}", NOW, NOW, NOW)).lastrowid
        self.conn.execute(
            "INSERT INTO segments(session_id, seq, source, status, started_at, ended_at, start_reason, "
            "media_path) VALUES (?, 1, 'mic', 'captured', ?, ?, 'voice', ?)",
            (sid, NOW, NOW, str(self.paths.home / f"live-{self.captured}.wav")))

    def statuses(self):
        return self.store.status(self.first)[0], self.store.status(self.second)[0]

    def test_a_segment_captured_during_a_job_finds_the_speaker_models_released_at_the_drain(self):
        self.models.on_diarize = lambda pcm: self.capture()
        self.tick()                                    # the first job runs; the second waits
        self.models.on_diarize = None
        self.assertEqual((self.captured, self.statuses()), (1, ("ready", "pending")))
        self.tick()                                    # the drain loads the speech model
        self.assertEqual(self.speech.speakers_held, [False])
        self.assertEqual(self.statuses(), ("ready", "ready"))   # then the next job runs

    def test_a_segment_captured_after_a_job_finds_the_speaker_models_released_at_the_drain(self):
        self.tick()                                    # the first job runs; the second waits
        self.assertEqual(self.statuses(), ("ready", "pending"))
        self.capture()                                 # after the job, before the next drain
        self.tick()                                    # the drain loads the speech model
        self.assertEqual(self.speech.speakers_held, [False])
        self.assertEqual(self.statuses(), ("ready", "ready"))


if __name__ == "__main__":
    unittest.main()
