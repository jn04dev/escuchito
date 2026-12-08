"""ENG-7: a crash counts against the segment being transcribed, and the second fails it.

``reclaim_transcribing`` runs at every worker start (the frozen ``startup.role_startup``):
a segment found ``transcribing`` is one the last worker died on. These tests drive it on a
real store, then rehearse SAT-23's counts in the lane: the real ``worker`` role in a child
process, its engine replaced by one that kills the process mid-transcription (SIGKILL, as
a native crash: no ``finally`` runs), started again after each kill.
"""
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
from contextlib import closing
from pathlib import Path

from escuchito_core import runtime, services
from escuchito_core.asr import attempts, retry_service
from escuchito_core.asr.backend import ASRBackend, Segment, TranscriptionResult
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.transcribe import TranscriptionDriver, reclaim_transcribing
from escuchito_core.settings import Settings

CORE = Path(__file__).resolve().parents[1]
NOW = "2026-11-20T12:00:00+00:00"
CHILD = "import sys; from tests.test_crash_counts import worker_start; worker_start(sys.argv[1])"


def transcript():
    return TranscriptionResult(text="synthetic", language="en", segments=[Segment(0.0, 1.0, "synthetic")])


class Engine(ASRBackend):
    """A stand-in engine: it kills its own process on the audio files named in ``crash_on``."""
    name = "fake"

    def __init__(self, crash_on=()):
        self.crash_on = set(crash_on)

    def load(self):
        pass

    def transcribe(self, wav_path):
        if Path(wav_path).name in self.crash_on:
            os.kill(os.getpid(), signal.SIGKILL)
        return transcript()


def worker_start(plan):
    """The child: one start of the real ``worker`` role in the home its environment names. The
    engine kills the process on each audio file named in the file ``plan``; the worker stops
    after one tick, so a start that is not killed ends with exit 0."""
    from escuchito_core import asr, worker
    crash_on = Path(plan).read_text(encoding="utf-8").split()
    asr.worker_backend = lambda settings, paths: Engine(crash_on)
    tick = worker.WorkerCoordinator.tick

    def one_tick(self):
        try:
            return tick(self)
        finally:
            self._stop.set()

    worker.WorkerCoordinator.tick = one_tick
    worker.run_worker([])


def start_worker(paths, *crash_on, child=CHILD):
    """One start of the real worker role in a child, in ``paths``' home (``worker_start``, or
    the code ``child`` names, given the plan file)."""
    plan = paths.home.parent / "plan.txt"
    plan.write_text(" ".join(crash_on), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("ESCUCHITO_")}
    env.update(ESCUCHITO_HOME=str(paths.home), ESCUCHITO_TRANSCRIPTS_DIR=str(paths.transcripts_dir))
    return subprocess.run([sys.executable, "-c", child, str(plan)], cwd=CORE, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = Paths(home=self.root / "home", transcripts_dir=self.root / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        self.n = 0

    def recording(self, status="captured", attempts_so_far=0):
        """One ended recording of one part, its audio on disk; returns (segment id, audio)."""
        self.n += 1
        audio = self.paths.staging_dir / f"part-{self.n}.wav"
        with wave.open(str(audio), "wb") as out:   # half a second of synthetic silence
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            out.writeframes(b"\0\0" * 8000)
        session = self.conn.execute(
            "INSERT INTO sessions(uuid,kind,status,started_at,ended_at,created_at,updated_at) "
            "VALUES (?,'live','ended',?,?,?,?)", (f"s-{self.n}", NOW, NOW, NOW, NOW)).lastrowid
        segment = self.conn.execute(
            "INSERT INTO segments(session_id,seq,source,status,started_at,ended_at,start_reason,"
            "media_path,asr_attempts) VALUES (?,0,'mic',?,?,?,'user_start',?,?)",
            (session, status, NOW, f"2026-11-20T12:00:{self.n:02d}+00:00", str(audio),
             attempts_so_far)).lastrowid
        return segment, audio

    def row(self, segment):
        return self.conn.execute("SELECT status, asr_attempts, media_path, error FROM segments "
                                 "WHERE id=?", (segment,)).fetchone()

    def reclaim(self):
        with runtime.single_instance_lock(self.paths.lock_file(runtime.WORKER),
                                          role=runtime.WORKER) as lock:
            return reclaim_transcribing(self.conn, lock)


class ReclaimCountsTests(StoreCase):
    def test_the_first_crash_counts_one_and_requeues_the_segment(self):
        segment, _ = self.recording("transcribing")
        self.assertEqual(self.reclaim(), [segment])
        self.assertEqual(tuple(self.row(segment))[:2], ("captured", 1))

    def test_the_second_crash_fails_the_segment_with_its_audio_kept(self):
        segment, audio = self.recording("transcribing", attempts_so_far=1)
        self.assertEqual(self.reclaim(), [])
        row = self.row(segment)
        self.assertEqual((row["status"], row["asr_attempts"], row["media_path"]), ("failed", 2, str(audio)))
        self.assertTrue(audio.is_file())
        self.assertIn("stopped", row["error"])

    def test_after_a_deliberate_stop_the_reclaim_requeues_and_counts_nothing(self):
        first, _ = self.recording("transcribing")
        second, _ = self.recording("transcribing", attempts_so_far=1)
        attempts.mark_deliberate_stop(self.paths)
        self.assertEqual(self.reclaim(), [first, second])
        self.assertEqual([tuple(self.row(s))[:2] for s in (first, second)], [("captured", 0), ("captured", 1)])

    def test_a_crash_counts_against_no_segment_that_was_not_being_transcribed(self):
        others = [self.recording(status)[0] for status in ("captured", "transcribed", "failed")]
        self.assertEqual(self.reclaim(), [])   # the worker died idle, or between parts
        running, _ = self.recording("transcribing")
        self.assertEqual(self.reclaim(), [running])
        self.assertEqual([tuple(self.row(s))[:2] for s in others],
                         [("captured", 0), ("transcribed", 0), ("failed", 0)])

    def test_reaching_transcribed_sets_the_count_back_to_0(self):
        segment, _ = self.recording("captured", attempts_so_far=1)
        self.assertEqual(TranscriptionDriver(self.conn, Engine()).run_once(), segment)
        self.assertEqual(tuple(self.row(segment))[:2], ("transcribed", 0))


class Sat23CountsTests(StoreCase):
    """SAT-23's counts at the core level: kill the worker twice while it transcribes one
    recording. The app's restart is ``test_worker_restart``'s; here each start is a child."""

    def start(self, *crash_on):
        return start_worker(self.paths, *crash_on)

    def test_two_kills_fail_it_with_audio_kept_the_next_runs_and_a_retry_resets_the_count(self):
        first, audio = self.recording()
        second, _ = self.recording()
        done = self.start(audio.name)
        self.assertEqual(done.returncode, -signal.SIGKILL, done.stderr)
        self.assertEqual(tuple(self.row(first))[:2], ("transcribing", 0))
        done = self.start(audio.name)   # the restart: the reclaim counts the first kill
        self.assertEqual(done.returncode, -signal.SIGKILL, done.stderr)
        self.assertEqual(tuple(self.row(first))[:2], ("transcribing", 1))
        done = self.start(audio.name)   # the second count fails it; the next recording runs
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(tuple(self.row(first))[:3], ("failed", 2, str(audio)))
        self.assertTrue(audio.is_file())
        self.assertEqual(tuple(self.row(second))[:2], ("transcribed", 0))
        ctx = services.ServiceContext(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                      settings=Settings, jobs=None, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=threading.Event())
        retry_service.handlers(ctx)["library.retry_part"]({"segment_id": first})   # the user's retry
        self.assertEqual(tuple(self.row(first))[:2], ("failed", 0))
        done = self.start()   # the worker answers today's retry_segment, unchanged
        self.assertEqual(done.returncode, 0, done.stderr)
        command = self.conn.execute("SELECT done_at, result FROM commands").fetchone()
        self.assertIsNotNone(command["done_at"])
        self.assertNotIn("error", command["result"])
        # The worker published the recording with its failed part, so today's command keeps
        # that note and ingests the kept audio as a new recording (``_recover_published``).
        retried = self.conn.execute("SELECT status, asr_attempts FROM segments WHERE id > ?",
                                    (second,)).fetchall()
        self.assertEqual([tuple(r) for r in retried], [("transcribed", 0)])
        self.assertEqual(tuple(self.row(first))[:2], ("failed", 0))


if __name__ == "__main__":
    unittest.main()
