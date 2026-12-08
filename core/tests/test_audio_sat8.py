"""SAT-8 through the real worker tick (Proof C's core-level rehearsal; the card's done-check).

An imported ``say`` WAV, as SAT-4 drops one, goes through ``WorkerCoordinator.tick``:
transcribed (by a fake backend: no speech model on a mini), published, and kept by the
same tick's reconciler pass. A pendant-born container is kept by a tick too. Then no
``.wav`` or ``.omiopus`` is left anywhere in the home and each kept file is at most
0.33 MB a minute; with the expiry clock moved 31 days on, the audio goes and the
transcript stays, and the reader is offered no file.
"""
import os
import subprocess
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from tests._audio_home import AudioHome, afinfo, pendant_container, speech_wav
from escuchito_core import storage_service
from escuchito_core.asr.backend import ASRBackend, Segment, TranscriptionResult
from escuchito_core.audio_store import convert, expire
from escuchito_core.pipeline.decode import DecodingFolderSource
from escuchito_core.pipeline.ingest import PriorityWorkQueue, WatchIngest
from escuchito_core.worker import WorkerCoordinator

MB_PER_MINUTE = 0.33


class OneLineBackend(ASRBackend):
    name = "fake"

    def load(self):
        pass

    def transcribe(self, wav_path):
        return TranscriptionResult(text="synthetic line", language="en",
                                   segments=[Segment(0.0, 1.0, "synthetic line")])


def audio_left(home):
    found = []
    for parent, _dirs, files in os.walk(home.paths.home):
        found += [name for name in files if name.lower().endswith((".wav", ".omiopus"))]
    return sorted(found)


def audio_outside_home(home):
    """Every audio file under the scratch root but outside the app's home (AUD-7): the
    export folder ``transcripts_dir`` sits there too."""
    found = []
    for parent, _dirs, files in os.walk(home.root):
        if not Path(parent).is_relative_to(home.paths.home):
            found += [os.path.join(parent, n) for n in files
                      if n.lower().endswith((".wav", ".omiopus", ".m4a", ".mp3", ".aac", ".caf"))]
    return sorted(found)


class Sat8Tests(unittest.TestCase):
    def setUp(self):
        self.home = AudioHome(self)

    def assertKeptSmall(self, segment_id):
        kept = self.home.paths.kept_dir / f"{segment_id}.m4a"
        info = afinfo(kept)
        self.assertIn(("1", "16000", "aach"), info["formats"])
        self.assertLessEqual(kept.stat().st_size / 1e6, MB_PER_MINUTE * info["duration"] / 60)
        return kept

    def test_an_imported_wav_is_kept_small_by_the_worker_tick_and_expires_after_31_days(self):
        home = self.home
        watch = home.root / "watch"
        watch.mkdir()
        original = watch / "dropped.wav"
        subprocess.run(["/usr/bin/afconvert", "-f", "WAVE", "-d", "LEI16@44100", "-c", "2",
                        str(speech_wav(60)), str(original)], check=True, timeout=120)
        before = original.read_bytes()
        WatchIngest(home.conn, PriorityWorkQueue(),
                    DecodingFolderSource(watch, home.paths.staging_dir)).ingest_path(original.name)
        seg, session = home.conn.execute("SELECT id, session_id FROM segments").fetchone()

        result = WorkerCoordinator(home.conn, home.paths, OneLineBackend()).tick()

        self.assertEqual((result.transcribed, result.published), ([seg], [session]))
        kept = self.assertKeptSmall(seg)
        self.assertEqual(audio_left(home), [])
        self.assertEqual(original.read_bytes(), before)   # the user's original, untouched (AUD-9)
        self.assertEqual(audio_outside_home(home), [str(original)])   # AUD-7

        created = home.conn.execute("SELECT created_at FROM sessions").fetchone()[0]
        expire.expire(home.conn, home.paths, home.settings,
                      datetime.fromisoformat(created) + timedelta(days=31))

        self.assertFalse(kept.exists())
        transcript = home.conn.execute("SELECT transcript_path FROM sessions").fetchone()[0]
        self.assertIn("synthetic line", open(transcript, encoding="utf-8").read())
        audio = storage_service.handlers(home.service_ctx())["library.audio"]({"session_id": session})
        self.assertEqual(audio["files"], [])

    def test_a_pendant_born_recording_is_kept_by_the_worker_tick_and_nothing_else_is_left(self):
        home = self.home
        container = home.place(pendant_container(), "audio", "offline-synthetic-1.omiopus")
        seg = home.segment(home.session(kind="offline"), path=container, source="omi_offline",
                           duration_s=60.0)

        WorkerCoordinator(home.conn, home.paths, OneLineBackend()).tick()

        self.assertEqual(home.row(seg)["kept_audio_state"], "kept")
        self.assertKeptSmall(seg)
        self.assertEqual(audio_left(home), [])


    def test_a_conversion_that_always_fails_ends_with_speakers_unavailable_then_expires(self):
        home = self.home
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        session = home.session()
        seg = home.segment(session, path=wav, duration_s=60.0)
        worker = WorkerCoordinator(home.conn, home.paths, OneLineBackend())

        with mock.patch.object(convert, "AFCONVERT", ("/usr/bin/false",)):
            for _ in range(convert.KEEP_TRIES + 1):
                worker.tick()

        self.assertTrue(wav.exists())
        self.assertEqual(home.row(seg)["kept_audio_state"], "failed")
        speakers = home.conn.execute("SELECT speakers_status FROM sessions").fetchone()[0]
        self.assertEqual(speakers, "failed")   # "Speakers unavailable: the audio could not be kept"

        created = home.conn.execute("SELECT created_at FROM sessions").fetchone()[0]
        expire.expire(home.conn, home.paths, home.settings,
                      datetime.fromisoformat(created) + timedelta(days=31))

        self.assertFalse(wav.exists())
        self.assertIsNotNone(home.row(seg)["asr_segments"])


if __name__ == "__main__":
    unittest.main()
