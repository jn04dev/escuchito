"""The reconciler's keep-audio step (AUD-1, AUD-2, AUD-9, AUD-10; SAT-8 at the core).

Each test builds a scratch home, calls ``audio_store.reconcile_step`` as the reconciler
does, and reads the result where the rest of the app reads it: the segment's kept-audio
columns (spec appendix A), the files in ``<home>/kept/`` and the source left behind.
The conversion is the real one, macOS ``afconvert`` with the arguments of T0-1.
"""
import json
import subprocess
import unittest
from unittest import mock

from tests._audio_home import CREATED, AudioHome, afinfo, pendant_container, speech_wav
from escuchito_core import audio_store
from escuchito_core.audio_store import convert

MB_PER_MINUTE = 0.33  # AUD-2: at most 20 MB an hour; the card's done-check


class KeepWavTests(unittest.TestCase):
    def test_a_wav_recording_is_kept_as_one_small_he_aac_file_and_the_wav_goes(self):
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        seg = home.segment(home.session(), path=wav, source="mic", duration_s=60.0)

        done = audio_store.reconcile_step(home.reconcile_ctx())

        kept = home.paths.kept_dir / f"{seg}.m4a"
        row = home.row(seg)
        self.assertEqual(done, 1)
        self.assertEqual((row["kept_audio_state"], row["kept_audio_path"], row["kept_audio_format"]),
                         ("kept", str(kept), "m4a"))
        self.assertFalse(wav.exists())
        self.assertEqual(home.kept_names(), [f"{seg}.m4a"])
        info = afinfo(kept)
        self.assertEqual(info["file_type"], "m4af")
        self.assertIn(("1", "16000", "aach"), info["formats"])
        self.assertAlmostEqual(info["duration"], 60.0, delta=0.5)
        self.assertLessEqual(kept.stat().st_size / 1e6, MB_PER_MINUTE * info["duration"] / 60)

    def test_a_pendant_born_recording_is_decoded_kept_and_its_container_goes(self):
        home = AudioHome(self)
        container = home.place(pendant_container(), "audio", "offline-synthetic-1.omiopus")
        seg = home.segment(home.session(kind="offline"), path=container, source="omi_offline",
                           duration_s=60.0)

        self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 1)

        kept = home.paths.kept_dir / f"{seg}.m4a"
        self.assertEqual(home.row(seg)["kept_audio_state"], "kept")
        self.assertFalse(container.exists())
        self.assertEqual(home.kept_names(), [f"{seg}.m4a"])
        info = afinfo(kept)
        self.assertIn(("1", "16000", "aach"), info["formats"])
        self.assertAlmostEqual(info["duration"], 60.0, delta=0.5)
        self.assertLessEqual(kept.stat().st_size / 1e6, MB_PER_MINUTE * info["duration"] / 60)


class KeepImportTests(unittest.TestCase):
    def test_the_apps_copy_of_an_import_is_kept_in_mono_and_the_original_is_never_touched(self):
        home = AudioHome(self)
        original = home.root / "originals" / "import.wav"   # outside the home: the user's file
        original.parent.mkdir()
        subprocess.run(["/usr/bin/afconvert", "-f", "WAVE", "-d", "LEI16@44100", "-c", "2",
                        str(speech_wav(60)), str(original)], check=True, timeout=120)
        before = original.read_bytes()
        copy = home.place(original, "staging", "synthetic-sha-1.wav")
        session = home.session(kind="ingest")
        seg = home.segment(session, path=copy, source="file", duration_s=60.0)
        home.conn.execute(
            "INSERT INTO ingest_files(sha256, size_bytes, original_path, original_name, source_kind, "
            "first_seen_at, session_id, status) VALUES ('synthetic-sha', ?, ?, 'import.wav', 'dragdrop', "
            "?, ?, 'processed')", (len(before), str(original), CREATED.isoformat(), session))

        self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 1)

        info = afinfo(home.paths.kept_dir / f"{seg}.m4a")
        self.assertIn(("1", "16000", "aach"), info["formats"])
        self.assertAlmostEqual(info["duration"], 60.0, delta=0.5)
        self.assertFalse(copy.exists())
        self.assertEqual(original.read_bytes(), before)



def keep_error(home, segment_id):
    """The error record a failed keep leaves (``audio_store`` documents the key)."""
    row = home.conn.execute("SELECT value FROM meta WHERE key = ?",
                            (f"kept_audio.{segment_id}",)).fetchone()
    return None if row is None else json.loads(row[0])


class KeepFailureTests(unittest.TestCase):
    def test_a_conversion_that_always_fails_keeps_the_source_and_ends_failed_after_three_tries(self):
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        session = home.session()
        seg = home.segment(session, path=wav, duration_s=60.0)

        with mock.patch.object(convert, "AFCONVERT", ("/usr/bin/false",)):
            states = []
            for _ in range(3):
                audio_store.reconcile_step(home.reconcile_ctx())
                states.append((home.row(seg)["kept_audio_state"], keep_error(home, seg)["attempts"]))
            self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 0)

        self.assertEqual(states, [(None, 1), (None, 2), ("failed", 3)])
        self.assertTrue(keep_error(home, seg)["error"])
        self.assertTrue(wav.exists())
        self.assertEqual(home.kept_names(), [])
        status = home.conn.execute("SELECT speakers_status FROM sessions WHERE id=?", (session,)).fetchone()[0]
        self.assertEqual(status, "failed")

    def test_a_segment_that_fails_does_not_hold_up_the_next_one(self):
        home = AudioHome(self)
        broken = home.paths.staging_dir / "mic-broken.wav"
        broken.write_bytes(b"not audio at all")
        first = home.segment(home.session(), path=broken)
        good = home.segment(home.session(), path=home.place(speech_wav(60), "staging", "mic-ok.wav"),
                            duration_s=60.0)

        audio_store.reconcile_step(home.reconcile_ctx())
        audio_store.reconcile_step(home.reconcile_ctx())

        self.assertEqual(keep_error(home, first)["attempts"], 1)
        self.assertEqual(home.row(good)["kept_audio_state"], "kept")
        self.assertTrue(broken.exists())



class KeepScopeTests(unittest.TestCase):
    """What the step passes over: it converts nothing and removes nothing for these."""

    def setUp(self):
        self.home = AudioHome(self)
        self.wav = self.home.place(speech_wav(60), "staging", "mic-synthetic.wav")

    def assertPassedOver(self, seg, **ctx):
        self.assertEqual(audio_store.reconcile_step(self.home.reconcile_ctx(**ctx)), 0)
        self.assertTrue(self.wav.exists())
        self.assertEqual(self.home.kept_names(), [])
        self.assertIsNone(self.home.row(seg)["kept_audio_path"])

    def test_audio_kept_by_0_2_10_is_legacy_and_left_alone(self):   # AUD-10
        self.assertPassedOver(self.home.segment(self.home.session(), path=self.wav, state="legacy"))

    def test_a_recording_not_yet_published(self):
        self.assertPassedOver(self.home.segment(self.home.session(status="ended"), path=self.wav))

    def test_a_deleted_recording(self):
        session = self.home.session(review={"deleted": True})
        self.assertPassedOver(self.home.segment(session, path=self.wav))

    def test_a_recording_on_its_way_to_the_trash(self):
        session = self.home.session(review={"deleted": True, "trash_plan": {"files": []}})
        self.assertPassedOver(self.home.segment(session, path=self.wav))

    def test_a_recording_with_a_pending_command(self):
        for kind, key in (("retry_session", "session_id"), ("reingest_file", "ingest_file_id"),
                          ("retry_segment", "segment_id")):
            with self.subTest(kind=kind):
                session = self.home.session(kind="ingest")
                seg = self.home.segment(session, path=self.wav)
                owner = {"session_id": session, "segment_id": seg}.get(key)
                if key == "ingest_file_id":
                    owner = self.home.conn.execute(
                        "INSERT INTO ingest_files(sha256, size_bytes, original_path, original_name, "
                        "source_kind, first_seen_at, session_id, status) VALUES (?, 1, '/x', 'x.wav', "
                        "'dragdrop', ?, ?, 'processed')", (f"sha-{seg}", CREATED.isoformat(), session)).lastrowid
                command = self.home.command(kind, {key: owner})
                self.assertPassedOver(seg)
                self.home.conn.execute("UPDATE commands SET done_at = ? WHERE id = ?",
                                       (CREATED.isoformat(), command))
                self.home.conn.execute("UPDATE segments SET status = 'failed' WHERE id = ?", (seg,))

    def test_while_a_segment_waits_for_transcription(self):
        # With a usable speech model; with none, the step keeps audio (L09 row 27).
        with mock.patch.object(convert.store, "resolve", return_value=self.home.root / "model.gguf"):
            self.assertPassedOver(self.home.segment(self.home.session(), path=self.wav), waiting=True)



class SourceRemovalGuardTests(unittest.TestCase):
    """The step removes only the segment's own source, and only where AUD-2 allows; in
    every case below the checked copy is still recorded and the source is left."""

    def setUp(self):
        self.home = AudioHome(self)

    def keep(self, source, **segment):
        seg = self.home.segment(self.home.session(), path=source, duration_s=60.0, **segment)
        self.assertEqual(audio_store.reconcile_step(self.home.reconcile_ctx()), 1)
        self.assertEqual(self.home.row(seg)["kept_audio_state"], "kept")
        self.assertTrue(source.exists() or source.is_symlink())
        return seg

    def test_audio_in_the_quarantines_is_never_removed(self):
        for folder in ("gated", "failed"):
            with self.subTest(folder=folder):
                self.keep(self.home.place(speech_wav(60), folder, f"mic-{folder}.wav"))

    def test_a_file_outside_the_home_is_never_removed(self):
        outside = self.home.root / "elsewhere" / "mic-outside.wav"
        outside.parent.mkdir()
        outside.write_bytes(speech_wav(60).read_bytes())
        self.keep(outside)

    def test_a_symlink_is_never_removed_or_followed(self):
        target = self.home.root / "target.wav"
        target.write_bytes(speech_wav(60).read_bytes())
        link = self.home.paths.staging_dir / "mic-link.wav"
        link.symlink_to(target)
        self.keep(link)
        self.assertTrue(target.exists())

    def test_a_source_another_segment_still_needs_is_left(self):
        shared = self.home.place(speech_wav(60), "staging", "mic-shared.wav")
        self.home.segment(self.home.session(), path=shared, state="legacy")
        self.keep(shared)


if __name__ == "__main__":
    unittest.main()
