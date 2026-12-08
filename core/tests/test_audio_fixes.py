"""Fixes to the keep step and its start-up clean-up from lane L09's deferred rows (lane L31):
each test names its row. Expiry's are in ``test_audio_expiry_fixes``, the Trash's in
``test_audio_trash_fixes``.

Every file here is made by the test in a scratch home (``tests._audio_home``): synthetic
`say` speech, made-up recordings, no real home.
"""
import os
import unittest
from datetime import timedelta
from unittest import mock

from tests._audio_home import NOW, AudioHome, speech_wav
from tests._audio_rows import DUE, Crash, at_point, crash, raw_command
from escuchito_core import audio_store
from escuchito_core.audio_store import convert, expire
from escuchito_core.settings import Settings


class MalformedCommandTests(unittest.TestCase):
    def test_a_pending_command_whose_payload_is_not_an_object_stops_no_keeping_or_expiry(self):
        # Row 5: such a command names no recording; it is passed over with a warning.
        home = AudioHome(self)
        for payload in ("[1]", "5", '"seven"', "null"):
            raw_command(home, "set_title", payload)
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        seg = home.segment(home.session(), path=wav, duration_s=60.0)
        with self.assertLogs("escuchito_core.trash", "WARNING"):
            self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 1)
        self.assertEqual(home.row(seg)["kept_audio_state"], "kept")
        with self.assertLogs("escuchito_core.trash", "WARNING"):
            done = expire.expire(home.conn, home.paths, Settings(), DUE)
        self.assertEqual(done["kept_files"], 1)
        self.assertEqual(home.row(seg)["kept_audio_state"], "expired")


class PendingDuringKeepTests(unittest.TestCase):
    def test_a_command_posted_while_the_audio_converts_keeps_the_source(self):
        # Row 2: the pending command is checked when the copy is recorded, not only when
        # the segment is picked, so a command posted meanwhile keeps the source it needs.
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        session = home.session()
        seg = home.segment(session, path=wav, duration_s=60.0)
        command = []
        with at_point("renamed", lambda: command.append(home.command("set_title", {"session_id": session}))):
            self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 0)
        self.assertTrue(wav.exists())
        self.assertIsNone(home.row(seg)["kept_audio_state"])
        self.assertEqual(home.kept_names(), [])
        home.conn.execute("UPDATE commands SET done_at = ? WHERE id = ?", (NOW.isoformat(), command[0]))
        self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 1)   # once it is done
        self.assertEqual(home.row(seg)["kept_audio_state"], "kept")
        self.assertFalse(wav.exists())


class DeletedAtStartTests(unittest.TestCase):
    def test_the_start_up_clean_up_leaves_a_recording_in_deleted_alone(self):
        # Row 30: neither adopted nor its source removed, as the keep step leaves it.
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        session = home.session()
        seg = home.segment(session, path=wav, duration_s=60.0)
        with crash("renamed"), self.assertRaises(Crash):
            audio_store.reconcile_step(home.reconcile_ctx())
        home.review(session, {"deleted": True, "deleted_at": NOW.isoformat()})
        audio_store.reconcile_step(home.reconcile_ctx(first_tick=True))
        self.assertIsNone(home.row(seg)["kept_audio_state"])
        self.assertEqual(home.kept_names(), [f"{seg}.m4a"])
        self.assertTrue(wav.exists())


class DeletedNotReadTests(unittest.TestCase):
    def test_the_keep_steps_query_leaves_out_deleted_and_trash_recordings(self):
        # Row 9: left out by the query, so they are not read again on every tick.
        home = AudioHome(self)
        records = {"live": None, "restored": {"deleted": False}, "deleted": {"deleted": True},
                   "planned": {"deleted": True, "trash_plan": {"files": []}},
                   "trashed": {"deleted": True, "trashed_at": NOW.isoformat()}}
        segments = {}
        for name, record in records.items():
            wav = home.place(speech_wav(60), "staging", f"{name}.wav")
            segments[name] = home.segment(home.session(review=record), path=wav, duration_s=60.0)
        listed = {row["id"] for row in convert._unkept(home.conn)}
        self.assertEqual(listed, {segments["live"], segments["restored"]})

    def test_a_record_that_cannot_be_read_is_still_read_and_refused_by_the_check(self):
        home = AudioHome(self)
        session = home.session()
        home.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (f"review.{session}", "{not json"))
        seg = home.segment(session, path=home.place(speech_wav(60), "staging", "x.wav"), duration_s=60.0)
        self.assertEqual([row["id"] for row in convert._unkept(home.conn)], [seg])
        with self.assertRaises(ValueError):   # the keep step's own check fails closed, as before
            audio_store.reconcile_step(home.reconcile_ctx())


class UnrecordedFileTests(unittest.TestCase):
    """Row 3: a ``kept/<id>.m4a`` renamed into place but never recorded (a crash between
    the rename and the record) goes with the retention, or to the Mac Trash with its
    recording's plan (``test_audio_trash_unrecorded``); never at a worker start."""

    def unrecorded(self, home, seg):
        path = home.paths.kept_dir / f"{seg}.m4a"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"synthetic renamed file")
        return path

    def test_it_stays_at_the_next_start_once_its_recording_is_in_the_trash(self):
        # Fix round 3, ADV-F1: it may be the last copy of the audio, so it stays.
        home = AudioHome(self)
        trashed = home.segment(home.session(review={"deleted": True, "trashed_at": NOW.isoformat()}),
                               path=home.paths.staging_dir / "gone.wav", duration_s=60.0)
        planned = home.segment(home.session(review={"deleted": True, "trash_plan": {"files": []}}),
                               path=home.paths.staging_dir / "planned.wav", duration_s=60.0)
        deleted = home.segment(home.session(review={"deleted": True}),
                               path=home.paths.staging_dir / "deleted.wav", duration_s=60.0)
        files = {seg: self.unrecorded(home, seg) for seg in (trashed, planned, deleted)}
        audio_store.reconcile_step(home.reconcile_ctx(first_tick=True))
        self.assertEqual(home.kept_names(), sorted(f"{seg}.m4a" for seg in files))

    def test_it_goes_with_the_expiry_of_a_segment_whose_conversion_failed(self):
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "failed.wav")
        seg = home.segment(home.session(), path=wav, duration_s=60.0, state="failed")
        path = self.unrecorded(home, seg)
        expire.expire(home.conn, home.paths, Settings(), NOW + timedelta(days=1))
        self.assertTrue(path.exists())   # not before the retention: it may be the only copy
        done = expire.expire(home.conn, home.paths, Settings(), DUE)
        self.assertEqual((done, path.exists(), wav.exists()), ({"kept_files": 1, "sources": 1}, False, False))
        self.assertEqual(home.row(seg)["kept_audio_state"], "expired")


class OneConversionAtStartTests(unittest.TestCase):
    """Row 4: the start-up clean-up converts at most once per call, and not once the worker
    is stopping; the keep step's later ticks adopt or convert the rest."""

    def two_bad_renamed_files(self, home):
        segs = []
        for n in range(2):
            wav = home.place(speech_wav(60), "staging", f"mic-{n}.wav")
            seg = home.segment(home.session(), path=wav, duration_s=60.0)
            home.paths.kept_dir.mkdir(exist_ok=True)
            (home.paths.kept_dir / f"{seg}.m4a").write_bytes(b"not audio")   # fails the adopt check
            segs.append(seg)
        return segs

    def test_at_most_one_conversion_per_call(self):
        home = AudioHome(self)
        segs = self.two_bad_renamed_files(home)
        with mock.patch.object(convert, "_convert", wraps=convert._convert) as converted:
            audio_store.reconcile_step(home.reconcile_ctx(first_tick=True))
            self.assertEqual(converted.call_count, 1)
            audio_store.reconcile_step(home.reconcile_ctx())   # a later tick: the other one
            self.assertEqual(converted.call_count, 2)
        self.assertEqual([home.row(seg)["kept_audio_state"] for seg in segs], ["kept", "kept"])

    def test_no_conversion_once_the_worker_is_stopping(self):
        home = AudioHome(self)
        self.two_bad_renamed_files(home)
        home.stop.set()
        with mock.patch.object(convert, "_convert", wraps=convert._convert) as converted:
            audio_store.reconcile_step(home.reconcile_ctx(first_tick=True))
        self.assertEqual(converted.call_count, 0)


class UnmatchedUpdateTests(unittest.TestCase):
    """Row 7: when the guarded update that should come first matches no row (the segment
    left the state it was read in), nothing is unlinked."""

    def test_the_keep_step_removes_no_source_when_its_record_matched_nothing(self):
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        seg = home.segment(home.session(), path=wav, duration_s=60.0)
        moved_on = lambda: home.conn.execute("UPDATE segments SET kept_audio_state = 'failed' WHERE id = ?", (seg,))
        with at_point("renamed", moved_on), self.assertLogs("escuchito_core.audio_store.convert", "WARNING"):
            self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 0)
        self.assertTrue(wav.exists())
        self.assertEqual(home.row(seg)["kept_audio_state"], "failed")

    def test_expiry_removes_no_kept_file_when_its_mark_matched_nothing(self):
        home = AudioHome(self)
        seg = home.segment(home.session(), state="kept", kept_path=home.paths.kept_dir / "1.m4a")
        kept = home.paths.kept_dir / f"{seg}.m4a"
        kept.parent.mkdir(exist_ok=True)
        kept.write_bytes(b"synthetic kept audio")
        real_due = expire._due

        def due_then_moved_on(row, cutoff):
            home.conn.execute("UPDATE segments SET kept_audio_state = 'failed' WHERE id = ?", (seg,))
            return real_due(row, cutoff)

        with mock.patch.object(expire, "_due", due_then_moved_on), mock.patch.object(expire.log, "warning") as warned:
            done = expire.expire(home.conn, home.paths, Settings(), DUE)
        self.assertTrue(kept.exists())
        self.assertEqual(done["kept_files"], 0)
        warned.assert_called()


class LinkedKeptFolderTests(unittest.TestCase):
    """Row 8: a ``<home>/kept`` that is a link (to a folder outside the home) is refused
    before anything is written, adopted or removed in it."""

    def setUp(self):
        self.home = AudioHome(self)
        self.outside = self.home.root / "outside"
        self.outside.mkdir()
        if self.home.paths.kept_dir.exists():
            self.home.paths.kept_dir.rmdir()
        self.home.paths.kept_dir.symlink_to(self.outside, target_is_directory=True)

    def outside_names(self):
        return sorted(p.name for p in self.outside.iterdir())

    def test_the_keep_step_writes_and_removes_nothing_through_it(self):
        home = self.home
        (self.outside / f".keep-9-{'0' * 32}.m4a").write_bytes(b"someone else's")
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        seg = home.segment(home.session(), path=wav, duration_s=60.0)
        for first_tick in (True, False):
            with self.subTest(first_tick=first_tick), self.assertRaises(OSError):
                audio_store.reconcile_step(home.reconcile_ctx(first_tick=first_tick))
        self.assertEqual(self.outside_names(), [f".keep-9-{'0' * 32}.m4a"])
        self.assertIsNone(home.row(seg)["kept_audio_state"])
        self.assertTrue(wav.exists())

    def test_expiry_removes_nothing_through_it(self):
        home = self.home
        seg = home.segment(home.session(), state="kept", kept_path=home.paths.kept_dir / "1.m4a")
        (self.outside / f"{seg}.m4a").write_bytes(b"someone else's")
        try:
            expire.expire(home.conn, home.paths, Settings(), DUE)
            refused = None
        except OSError as exc:
            refused = exc
        self.assertEqual(self.outside_names(), [f"{seg}.m4a"])
        self.assertEqual(home.row(seg)["kept_audio_state"], "kept")
        self.assertIsNotNone(refused)


class HeldSourceTests(unittest.TestCase):
    def test_the_keep_step_passes_over_a_segment_whose_shared_source_is_held(self):
        # Row 23: a pending command names the recording of another segment sharing the
        # source (A8), so the source cannot go now; the segment waits, and is kept, source
        # and all, once the command is done (not at the next worker start).
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "shared.wav")
        first = home.session()
        home.segment(first, path=wav, duration_s=60.0, state="expired")   # needs the file no more
        seg = home.segment(home.session(), path=wav, duration_s=60.0)
        command = home.command("set_title", {"session_id": first})
        self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 0)
        self.assertIsNone(home.row(seg)["kept_audio_state"])
        self.assertTrue(wav.exists())
        home.conn.execute("UPDATE commands SET done_at = ? WHERE id = ?", (NOW.isoformat(), command))
        self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 1)
        self.assertEqual(home.row(seg)["kept_audio_state"], "kept")
        self.assertFalse(wav.exists())


class NoEngineTests(unittest.TestCase):
    """Row 27: while a recording waits for transcription the keep step idles only if a
    transcript can be made; with no usable speech model (MOD-6: the drain claims nothing)
    it keeps the audio of what is already transcribed."""

    def setUp(self):
        self.home = AudioHome(self)
        cache = mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(self.home.root / "empty-hub")})
        cache.start()
        self.addCleanup(cache.stop)
        self.wav = self.home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        self.seg = self.home.segment(self.home.session(), path=self.wav, duration_s=60.0)

    def test_with_no_speech_model_the_audio_is_kept_while_a_recording_waits(self):
        self.assertEqual(audio_store.reconcile_step(self.home.reconcile_ctx(waiting=True)), 1)
        self.assertEqual(self.home.row(self.seg)["kept_audio_state"], "kept")
        self.assertFalse(self.wav.exists())

    def test_with_a_speech_model_a_transcript_still_comes_first(self):
        with mock.patch.object(convert.store, "resolve", return_value=self.home.root / "model.gguf"):
            self.assertEqual(audio_store.reconcile_step(self.home.reconcile_ctx(waiting=True)), 0)
        self.assertIsNone(self.home.row(self.seg)["kept_audio_state"])


if __name__ == "__main__":
    unittest.main()
