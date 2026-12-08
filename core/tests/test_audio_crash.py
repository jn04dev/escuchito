"""Crash-safe conversion (AUD-2; SAT-8 at the core) and the clean-up at the next worker start.

A crash is stood in for by stopping the step at one of the named points of AUD-2's
order (``convert.FAULT_POINTS``) with an exception the step does not catch, as a process
that dies there would leave things. The next worker start is a call with ``first_tick``.
"""
import unittest
from unittest import mock

from tests._audio_home import AudioHome, afinfo, speech_wav
from escuchito_core import audio_store
from escuchito_core.audio_store import convert
from tests.test_audio_keep import keep_error


class Crash(BaseException):
    """The process died here."""


def crash_at(point):
    def checkpoint(reached):
        if reached == point:
            raise Crash(point)
    return mock.patch.object(convert, "_checkpoint", checkpoint)


NEVER_CONVERT = mock.patch.object(convert, "AFCONVERT", ("/usr/bin/false",))


class InterruptedConversionTests(unittest.TestCase):
    def setUp(self):
        self.home = AudioHome(self)
        self.wav = self.home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        self.seg = self.home.segment(self.home.session(), path=self.wav, duration_s=60.0)
        self.final = self.home.paths.kept_dir / f"{self.seg}.m4a"

    def interrupt(self, point):
        with crash_at(point), self.assertRaises(Crash):
            audio_store.reconcile_step(self.home.reconcile_ctx())

    def restart(self, **ctx):
        return audio_store.reconcile_step(self.home.reconcile_ctx(first_tick=True, **ctx))

    def test_after_the_temporary_file_the_source_stays_and_the_retry_leaves_one_checked_file(self):
        self.interrupt("written")
        self.assertTrue(self.wav.exists())
        self.assertEqual(len(self.home.kept_names()), 1)
        self.assertTrue(self.home.kept_names()[0].startswith(".keep-"))

        self.restart()
        self.assertEqual(self.home.kept_names(), [])
        self.assertTrue(self.wav.exists())

        audio_store.reconcile_step(self.home.reconcile_ctx())   # the retry

        self.assertEqual(self.home.kept_names(), [f"{self.seg}.m4a"])
        self.assertEqual(self.home.row(self.seg)["kept_audio_state"], "kept")
        self.assertAlmostEqual(afinfo(self.final)["duration"], 60.0, delta=0.5)
        self.assertFalse(self.wav.exists())

    def test_the_start_up_clean_up_runs_even_while_a_segment_waits(self):
        self.interrupt("written")
        self.restart(waiting=True)
        self.assertEqual(self.home.kept_names(), [])
        self.assertTrue(self.wav.exists())

    def test_after_the_rename_the_next_start_adopts_the_file_and_converts_nothing_twice(self):
        self.interrupt("renamed")
        self.assertEqual(self.home.kept_names(), [f"{self.seg}.m4a"])
        self.assertIsNone(self.home.row(self.seg)["kept_audio_state"])

        with NEVER_CONVERT:
            self.restart()

        row = self.home.row(self.seg)
        self.assertEqual((row["kept_audio_state"], row["kept_audio_path"]), ("kept", str(self.final)))
        self.assertIsNone(keep_error(self.home, self.seg))
        self.assertFalse(self.wav.exists())

    def test_after_the_record_the_next_start_removes_the_source(self):
        self.interrupt("recorded")
        self.assertEqual(self.home.row(self.seg)["kept_audio_state"], "kept")
        self.assertTrue(self.wav.exists())

        with NEVER_CONVERT:
            self.restart()

        self.assertFalse(self.wav.exists())
        self.assertEqual(self.home.kept_names(), [f"{self.seg}.m4a"])


class AdoptCheckTests(unittest.TestCase):
    """A renamed file that was never recorded is adopted only after the same check."""

    def setUp(self):
        self.home = AudioHome(self)
        self.home.paths.kept_dir.mkdir()

    def test_a_renamed_file_that_fails_the_check_is_replaced_while_the_source_is_there(self):
        wav = self.home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        seg = self.home.segment(self.home.session(), path=wav, duration_s=60.0)
        final = self.home.paths.kept_dir / f"{seg}.m4a"
        final.write_bytes(b"a truncated file, not audio")

        audio_store.reconcile_step(self.home.reconcile_ctx(first_tick=True))

        self.assertEqual(self.home.row(seg)["kept_audio_state"], "kept")
        self.assertAlmostEqual(afinfo(final)["duration"], 60.0, delta=0.5)
        self.assertFalse(wav.exists())

    def test_a_renamed_file_is_never_deleted_when_its_source_is_gone(self):
        gone = self.home.paths.staging_dir / "mic-gone.wav"
        seg = self.home.segment(self.home.session(), path=gone, duration_s=60.0)
        final = self.home.paths.kept_dir / f"{seg}.m4a"
        final.write_bytes(speech_wav(60).read_bytes()[:4096])

        audio_store.reconcile_step(self.home.reconcile_ctx(first_tick=True))

        self.assertTrue(final.exists())
        self.assertIsNone(self.home.row(seg)["kept_audio_state"])
        self.assertTrue(keep_error(self.home, seg)["error"])

    def test_a_renamed_file_is_left_when_the_source_cannot_be_read_to_check_it(self):
        broken = self.home.paths.home / "audio" / "offline-broken.omiopus"
        broken.parent.mkdir()
        broken.write_bytes(b"not a container")
        seg = self.home.segment(self.home.session(kind="offline"), path=broken, source="omi_offline")
        final = self.home.paths.kept_dir / f"{seg}.m4a"
        final.write_bytes(b"synthetic m4a")

        audio_store.reconcile_step(self.home.reconcile_ctx(first_tick=True))

        self.assertTrue(final.exists())
        self.assertEqual(keep_error(self.home, seg)["attempts"], 1)


class RenameFailureTests(unittest.TestCase):
    def test_a_rename_that_fails_removes_the_temporary_file_and_counts_a_try(self):
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        seg = home.segment(home.session(), path=wav, duration_s=60.0)
        with mock.patch.object(convert, "atomic_publish", side_effect=OSError("disk full")):
            audio_store.reconcile_step(home.reconcile_ctx())
        self.assertEqual(home.kept_names(), [])
        self.assertTrue(wav.exists())
        self.assertIn("disk full", keep_error(home, seg)["error"])


class StartUpCleanUpTests(unittest.TestCase):
    def test_only_the_steps_own_temporary_files_are_removed(self):
        home = AudioHome(self)
        kept = home.paths.kept_dir
        kept.mkdir()
        ours = [kept / ".keep-7-0123456789abcdef0123456789abcdef.m4a",
                kept / ".keep-7-0123456789abcdef0123456789abcdef.wav", kept / ".tmp-7.m4a"]
        theirs = [kept / "notes.txt", kept / ".keep-notes.m4a",
                  home.paths.staging_dir / "pull-default-1784768010.blocks",
                  home.paths.staging_dir / ".keep-7-0123456789abcdef0123456789abcdef.m4a"]
        for path in ours + theirs:
            path.write_bytes(b"synthetic")

        audio_store.reconcile_step(home.reconcile_ctx(first_tick=True))

        self.assertEqual([p.exists() for p in ours], [False, False, False])
        self.assertEqual([p.exists() for p in theirs], [True, True, True, True])

    def test_the_source_of_a_kept_segment_whose_kept_file_is_gone_stays(self):
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        seg = home.segment(home.session(), path=wav, duration_s=60.0, state="kept",
                           kept_path=home.paths.kept_dir / "1.m4a")
        self.assertEqual(seg, 1)   # its kept file, kept/1.m4a, was never there

        audio_store.reconcile_step(home.reconcile_ctx(first_tick=True))

        self.assertTrue(wav.exists())


if __name__ == "__main__":
    unittest.main()
