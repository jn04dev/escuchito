"""Daily expiry of kept audio (AUD-5; SAT-8's moved clock at the core).

The clock is an argument: no test moves the Mac's clock. Each class of audio AUD-5
protects has its own test that the audio survives a clock moved past the retention.
"""
import os
import unicodedata
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests._audio_home import CREATED, NOW, AudioHome, speech_wav
from escuchito_core import audio_store, commands
from escuchito_core.audio_store import expire
from escuchito_core.pipeline.worker_commands import dispatch
from escuchito_core.settings import Settings

LATER = CREATED + timedelta(days=31)   # the expiry job's clock moved 31 days on


def kept_segment(home, session, **segment):
    """A segment whose audio is kept: ``<home>/kept/<id>.m4a`` recorded as ``kept``."""
    seg = home.segment(session, state="kept", **segment)
    path = home.paths.kept_dir / f"{seg}.m4a"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"synthetic kept audio")
    home.conn.execute("UPDATE segments SET kept_audio_path = ?, kept_audio_format = 'm4a' "
                      "WHERE id = ?", (str(path), seg))
    return seg, path


def run(home, now=LATER):
    return expire.expire(home.conn, home.paths, home.settings, now)


class ExpiryTests(unittest.TestCase):
    def setUp(self):
        self.home = AudioHome(self)

    def test_after_31_days_the_audio_goes_and_everything_else_stays(self):
        home = self.home
        session = home.session()
        seg, kept = kept_segment(home, session)
        transcript = home.paths.library_dir / "conversation.md"
        transcript.parent.mkdir()
        transcript.write_text("Synthetic transcript.\n", encoding="utf-8")
        home.conn.execute("UPDATE sessions SET transcript_path = ? WHERE id = ?", (str(transcript), session))
        clip = home.paths.clips_dir / "1.m4a"
        clip.parent.mkdir()
        clip.write_bytes(b"synthetic clip")
        person = home.conn.execute("INSERT INTO people(name, name_key, created_at, updated_at) "
                                   "VALUES ('Person A', 'person a', ?, ?)", (NOW.isoformat(),) * 2).lastrowid
        speaker = home.conn.execute(
            "INSERT INTO speakers(session_id, label, person_id, talk_s, clip_path, created_at) "
            "VALUES (?, 1, ?, 40.0, ?, ?)", (session, person, str(clip), NOW.isoformat())).lastrowid
        home.conn.execute("INSERT INTO voiceprints(person_id, model, vector, source_session_id, "
                          "source_speaker_id, created_at) VALUES (?, 'm', x'00', ?, ?, ?)",
                          (person, session, speaker, NOW.isoformat()))

        run(home)

        row = home.row(seg)
        self.assertEqual((row["kept_audio_state"], row["kept_audio_path"]), ("expired", None))
        self.assertFalse(kept.exists())
        self.assertTrue(transcript.exists() and clip.exists())
        counts = [home.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("speakers", "people", "voiceprints")]
        self.assertEqual(counts, [1, 1, 1])
        self.assertIsNotNone(row["asr_segments"])

    def test_audio_younger_than_the_retention_stays(self):
        seg, kept = kept_segment(self.home, self.home.session())
        run(self.home, CREATED + timedelta(days=29))
        self.assertTrue(kept.exists())
        self.assertEqual(self.home.row(seg)["kept_audio_state"], "kept")

    def test_age_counts_from_when_the_app_stored_the_recording(self):
        session = self.home.session(created=LATER - timedelta(days=1))
        self.home.conn.execute("UPDATE sessions SET started_at = ? WHERE id = ?",
                               ((CREATED - timedelta(days=400)).isoformat(), session))
        seg, kept = kept_segment(self.home, session)
        run(self.home)
        self.assertTrue(kept.exists())

    def test_each_retention_choice(self):
        for days, gone in ((30, True), (90, False), (365, False), (None, False)):
            with self.subTest(days=days):
                self.home.settings = Settings(audio_retention_days=days)
                seg, kept = kept_segment(self.home, self.home.session())
                run(self.home, CREATED + timedelta(days=60))
                self.assertEqual(not kept.exists(), gone)

    def test_a_conversion_that_failed_for_good_loses_its_source_and_keeps_its_transcript(self):
        wav = self.home.place(speech_wav(60), "staging", "mic-failed.wav")
        seg = self.home.segment(self.home.session(), path=wav, state="failed")
        run(self.home)
        self.assertFalse(wav.exists())
        row = self.home.row(seg)
        self.assertEqual(row["kept_audio_state"], "expired")
        self.assertIsNotNone(row["asr_segments"])

    def test_a_crash_while_removing_a_failed_segments_source_is_finished_by_the_next_pass(self):
        wav = self.home.place(speech_wav(60), "staging", "mic-failed.wav")
        seg = self.home.segment(self.home.session(), path=wav, state="failed")

        class Crash(BaseException):
            pass
        with mock.patch.object(expire.guards, "remove_source", side_effect=Crash()), \
                self.assertRaises(Crash):
            run(self.home)
        run(self.home)

        self.assertFalse(wav.exists())
        self.assertEqual(self.home.row(seg)["kept_audio_state"], "expired")

    def test_a_naive_clock_is_refused(self):
        with self.assertRaises(ValueError):
            run(self.home, datetime(2027, 1, 1))

    def test_the_trashs_recordings_are_left_to_the_trash(self):
        session = self.home.session(review={"deleted": True, "trash_plan": {"files": []}})
        seg, kept = kept_segment(self.home, session)
        run(self.home)
        self.assertTrue(kept.exists())

    def test_expiry_marks_the_state_before_it_removes_the_file_and_finishes_after_a_crash(self):
        seg, kept = kept_segment(self.home, self.home.session())

        class Crash(BaseException):
            pass

        def crash(point):
            if point == "marked":
                raise Crash()
        with mock.patch.object(expire, "_checkpoint", crash), self.assertRaises(Crash):
            run(self.home)
        self.assertEqual(self.home.row(seg)["kept_audio_state"], "expired")
        self.assertTrue(kept.exists())

        self.home.settings = Settings(audio_retention_days=None)   # even "forever" finishes it
        run(self.home)
        self.assertFalse(kept.exists())
        self.assertIsNone(self.home.row(seg)["kept_audio_path"])


class UnfinishedExpiryTests(unittest.TestCase):
    """An expiry is finished only when the kept file and the source are both gone; until
    then the next pass takes the segment up again (A3)."""

    def setUp(self):
        self.home = AudioHome(self)
        self.source = self.home.place(speech_wav(60), "staging", "mic-synthetic.wav")

    def test_an_expiry_cut_short_after_the_kept_file_is_gone_is_finished_by_the_next_pass(self):
        seg, kept = kept_segment(self.home, self.home.session(), path=self.source)

        class Crash(BaseException):
            pass
        with mock.patch.object(expire.guards, "remove_source", side_effect=Crash()), \
                self.assertRaises(Crash):
            run(self.home)
        self.assertFalse(kept.exists())
        run(self.home)

        self.assertFalse(self.source.exists())
        self.assertEqual(self.home.row(seg)["kept_audio_state"], "expired")

    def test_a_failed_segments_source_that_cannot_go_yet_stays_failed_for_the_next_pass(self):
        seg = self.home.segment(self.home.session(), path=self.source, state="failed")
        second = self.home.root / "second-link.wav"
        os.link(self.source, second)   # the guard refuses a file with another link

        run(self.home)
        self.assertTrue(self.source.exists())
        self.assertEqual(self.home.row(seg)["kept_audio_state"], "failed")

        second.unlink()
        run(self.home)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.home.row(seg)["kept_audio_state"], "expired")

    def test_a_kept_segments_source_that_cannot_go_yet_is_taken_up_by_the_next_pass(self):
        seg, kept = kept_segment(self.home, self.home.session(), path=self.source)
        second = self.home.root / "second-link.wav"
        os.link(self.source, second)

        run(self.home)
        self.assertFalse(kept.exists())
        self.assertTrue(self.source.exists())

        second.unlink()
        run(self.home)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.home.row(seg)["kept_audio_state"], "expired")


class SharedSourceTests(unittest.TestCase):
    """A source two segments share (an import transcribed again over its staged copy,
    ``reingest_file``): each row's expiry ends, and the file goes with the last segment
    that needed it, never while one still does (A6) or while a pending command names a
    recording one of them belongs to (A8)."""

    def setUp(self):
        self.home = AudioHome(self)
        self.source = self.home.place(speech_wav(60), "staging", "synthetic-sha-1.wav")

    def failed_import(self, created=CREATED):
        """An import's segment whose conversion failed for good, on the shared copy."""
        session = self.home.session(kind="ingest", created=created)
        return self.home.segment(session, path=self.source, source="file", state="failed")

    def states(self, *segments):
        return [self.home.row(seg)["kept_audio_state"] for seg in segments]

    def test_two_failed_segments_sharing_a_source_both_expire_and_the_file_goes(self):
        first, second = self.failed_import(), self.failed_import()

        for day in range(3):   # three daily passes
            run(self.home, LATER + timedelta(days=day))

        self.assertEqual(self.states(first, second), ["expired", "expired"])
        self.assertFalse(self.source.exists())

    def test_the_file_stays_while_a_sharer_not_yet_due_needs_it_and_goes_with_that_sharer(self):
        due = self.failed_import()
        younger = self.failed_import(created=CREATED + timedelta(days=10))

        run(self.home)   # 31 days on: only the first is due
        self.assertEqual(self.states(due, younger), ["expired", "failed"])
        self.assertTrue(self.source.exists())

        run(self.home, LATER + timedelta(days=10))
        self.assertEqual(self.states(due, younger), ["expired", "expired"])
        self.assertFalse(self.source.exists())

    def test_a_file_a_failed_transcription_shares_stays_and_the_due_row_still_ends(self):
        due = self.failed_import()
        session = self.home.session(kind="ingest", status="failed")
        self.home.segment(session, path=self.source, source="file", status="failed")

        for day in range(3):
            run(self.home, LATER + timedelta(days=day))

        self.assertEqual(self.states(due), ["expired"])
        self.assertTrue(self.source.exists())   # AUD-5: a failed transcription's audio stays

    def test_a_file_a_sharer_names_in_another_spelling_stays(self):
        """APFS opens one file by any case and either Unicode form of its name."""
        composed = unicodedata.normalize("NFC", "reuni\u00f3n-1.wav")
        for name, other in (("synthetic-sha-1.wav", "SYNTHETIC-Sha-1.WAV"),
                            (composed, unicodedata.normalize("NFD", composed))):
            with self.subTest(other=ascii(other)):
                self.source = self.home.place(speech_wav(60), "staging", name)
                spelled = self.source.with_name(other)
                if not spelled.exists():
                    self.skipTest("this volume keeps the two spellings apart")
                due = self.failed_import()
                session = self.home.session(kind="ingest", status="failed")
                self.home.segment(session, path=spelled, source="file", status="failed")
                run(self.home)
                self.assertEqual(self.states(due), ["expired"])
                self.assertTrue(self.source.exists())   # AUD-5: the failed transcription's audio

    # -- AUD-5: a file a pending command needs stays, whatever the state of the segment
    # -- through which the command needs it (A8)

    def import_rows(self, *segments):
        """The watcher's record of each segment's import, all of one original (outside the
        home): the first segment's import, then a re-transcribe over the same staged copy.
        A kept import is finished (A4); the others are not yet."""
        original = self.home.root / "originals" / "synthetic.wav"
        original.parent.mkdir(exist_ok=True)
        original.write_bytes(b"synthetic original")
        rows = [self.home.row(seg) for seg in segments]
        return [self.home.conn.execute(
            "INSERT INTO ingest_files(sha256, attempt, size_bytes, original_path, original_name, "
            "source_kind, first_seen_at, session_id, status) VALUES ('synthetic-sha', ?, 1, ?, "
            "'synthetic.wav', 'watch', ?, ?, ?)",
            (attempt, str(original), CREATED.isoformat(), row["session_id"],
             "processed" if row["kept_audio_state"] == "kept" else "copied")).lastrowid
            for attempt, row in enumerate(rows, 1)]

    def sources(self, session):
        return [row[0] for row in self.home.conn.execute(
            "SELECT media_path FROM segments WHERE session_id = ?", (session,))]

    def events(self):
        return [row[0] for row in self.home.conn.execute("SELECT kind FROM events ORDER BY id")]

    def test_a_re_transcribe_pending_on_a_row_that_expired_keeps_the_file_and_then_runs(self):
        due = self.failed_import()
        younger = self.failed_import(created=CREATED + timedelta(days=10))
        first, _ = self.import_rows(due, younger)
        run(self.home)   # 31 days on: the due row ends and leaves the file to the younger one
        self.assertEqual(self.states(due, younger), ["expired", "failed"])
        retranscribe = {"ingest_file_id": first}
        self.home.command("reingest_file", retranscribe)   # the worker has not run it yet

        run(self.home, LATER + timedelta(days=10))   # the younger one is due now

        self.assertTrue(self.source.exists())
        session = dispatch(self.home.conn, self.home.paths, None, "reingest_file", retranscribe)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.sources(session), [str(self.source)])

    def test_a_kept_sharers_source_stays_while_a_pending_command_names_its_recording(self):
        # Kept with its source left: at its keep step the failed segment still needed it.
        kept, _ = kept_segment(self.home, self.home.session(kind="ingest"), path=self.source,
                               source="file")
        self.failed_import()
        (first,) = self.import_rows(kept)
        retranscribe = {"ingest_file_id": first}
        self.home.command("reingest_file", retranscribe)

        run(self.home)   # 31 days on: both are due; the kept one's recording is busy

        self.assertTrue(self.source.exists())
        session = dispatch(self.home.conn, self.home.paths, None, "reingest_file", retranscribe)
        self.assertEqual(self.sources(session), [str(self.source)])

    def test_a_pending_commands_hold_ends_with_the_command_and_the_file_then_goes(self):
        due = self.failed_import()
        younger = self.failed_import(created=CREATED + timedelta(days=10))
        run(self.home)
        # A command that takes no file: the rename dialog's, on the expired row's recording.
        self.home.command("rename_session", {"session_id": self.home.row(due)["session_id"],
                                             "title": "Synthetic title"})
        run(self.home, LATER + timedelta(days=10))
        self.assertTrue(self.source.exists())

        command = commands.take_next(self.home.conn, ["rename_session"])   # the worker runs it
        dispatch(self.home.conn, self.home.paths, None, command["kind"], commands.payload_of(command))
        commands.complete(self.home.conn, command["id"])
        run(self.home, LATER + timedelta(days=11))   # the next daily pass

        self.assertEqual(self.states(due, younger), ["expired", "expired"])
        self.assertFalse(self.source.exists())   # the hold ended with the command


class ProtectedAudioTests(unittest.TestCase):
    """AUD-5: each class below keeps its audio when the clock moves past the retention."""

    def setUp(self):
        self.home = AudioHome(self)

    def assertSurvives(self, *files):
        run(self.home)
        self.assertEqual([f.name for f in files if not f.exists()], [])

    def audio(self, folder, name):
        path = self.home.paths.home / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic audio")
        return path

    def test_a_segment_whose_transcription_failed(self):
        path = self.audio("staging", "mic-failed.wav")
        self.home.segment(self.home.session(), path=path, status="failed")
        self.assertSurvives(path)

    def test_a_quarantined_segment(self):
        gated = self.audio("gated", "offline-1.omiopus")
        failed = self.audio("failed", "mic-2.wav")
        self.home.segment(self.home.session(), path=gated, source="omi_offline", status="gated")
        self.home.segment(self.home.session(), path=failed, status="failed", state="failed")
        self.assertSurvives(gated, failed)

    def test_a_stranded_pull(self):
        blocks = self.audio("staging", "pull-default-1784768010.blocks")
        marker = self.audio("staging", "pull-default-1784768010.blocks.pending")
        kept_segment(self.home, self.home.session())
        self.assertSurvives(blocks, marker)

    def test_a_failed_part_of_an_import(self):
        path = self.audio("staging", "synthetic-sha-1.m4a")
        session = self.home.session(kind="ingest")
        self.home.segment(session, path=path, source="file", status="failed")
        self.assertSurvives(path)

    def test_audio_kept_by_0_2_10(self):   # AUD-10
        path = self.audio("audio", "offline-legacy.omiopus")
        self.home.segment(self.home.session(), path=path, source="omi_offline", state="legacy")
        self.assertSurvives(path)

    def test_a_file_a_pending_command_needs(self):
        session = self.home.session()
        seg, kept = kept_segment(self.home, session)
        self.home.command("retry_session", {"session_id": session})
        self.assertSurvives(kept)


class ExpireLoopTests(unittest.TestCase):
    def test_the_app_task_runs_a_pass_and_ends_when_the_app_stops(self):
        home = AudioHome(self)
        now = datetime.now(timezone.utc)
        seg, kept = kept_segment(home, home.session(created=now - timedelta(days=40)))
        home.stop.set()
        audio_store.expire_loop(home.service_ctx())
        self.assertFalse(kept.exists())


if __name__ == "__main__":
    unittest.main()
