"""Live tests of the speech engine: the real ``transcribe-cpp`` package and Parakeet model.

Lane L05's in-lane SATs at the core: SAT-4 (both languages reach the published
transcript), SAT-5 (lines of 15 seconds at most that run on across the pieces), the
release of memory after a batch (ENG-6), Parakeet's own output on ambient audio made here
(ENG-5), and a check that the package still offers every call the backend makes.

Behind a switch, with an environment that has the engine (L01's):

    ESCUCHITO_ENGINE_LIVE=1 ESCUCHITO_ENGINE_MODEL=<parakeet-ultra-Q8_0.gguf> \\
    [ESCUCHITO_ENGINE_LONG_WAV=<a say_fixture.py WAV, its manifest beside it as .json>] \\
    [ESCUCHITO_ENGINE_REPORT=<a JSON file for the long run's numbers>] \\
        python -m unittest tests.test_engine_live -v

Without the switch the class is skipped once, in ``setUpClass``. With it, a missing
model fails rather than skips. Only the model is stood in for: ``models.store.resolve``
(L06's seam) is patched to name the file given.
"""
import dataclasses
import functools
import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from escuchito_core import asr
from escuchito_core.asr import pieces
from escuchito_core.capture.controller import MicCaptureController
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.sessions import SessionEngine
from escuchito_core.settings import Settings
from escuchito_core.worker import WorkerCoordinator
from tests._sat5_check import sat5_report

REPO = Path(__file__).resolve().parents[2]
SWITCH = "ESCUCHITO_ENGINE_LIVE"


@functools.lru_cache(maxsize=1)
def smoke_engine():
    spec = importlib.util.spec_from_file_location("smoke_engine", REPO / "build" / "smoke_engine.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FixtureMic:
    """The capture controller's microphone, playing a WAV file: the recording is the file."""

    def __init__(self, wav: Path, on_frames):
        self.wav, self._on_frames, self.overflow_events, self.writer = wav, on_frames, 0, None

    def start(self, wav_path):
        shutil.copyfile(self.wav, wav_path)
        with wave.open(str(wav_path), "rb") as w:
            frames = w.getnframes()
        self.writer = SimpleNamespace(frames_written=frames, overflow_events=0)
        if self._on_frames is not None:
            self._on_frames(frames)

    def stop(self):
        return None


class EngineLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get(SWITCH) != "1":
            raise unittest.SkipTest(f"live engine tests: set {SWITCH}=1 and ESCUCHITO_ENGINE_MODEL "
                                    "(the Parakeet model file), in an environment with transcribe-cpp")
        cls.model = Path(os.environ.get("ESCUCHITO_ENGINE_MODEL", ""))
        if not cls.model.is_file():
            raise FileNotFoundError(f"ESCUCHITO_ENGINE_MODEL is not a file: {cls.model}")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        resolve = mock.patch("escuchito_core.models.store.resolve", return_value=self.model)
        resolve.start()
        self.addCleanup(resolve.stop)

    def publish(self, wav: Path):
        """Record ``wav`` through the capture controller, then one worker tick with the real
        backend: transcribe, store and publish. Returns the session and its segments."""
        paths = Paths(home=self.root / "home", transcripts_dir=self.root / "transcripts")
        paths.ensure_dirs()
        conn = open_db(paths.store)
        self.addCleanup(conn.close)
        controller = MicCaptureController(conn, paths, SessionEngine(conn),
                                          source_factory=lambda device, on_frames: FixtureMic(wav, on_frames))
        controller.start_capture(None)
        controller.stop_capture(None)
        controller.end_session(None)
        result = WorkerCoordinator(conn, paths, asr.worker_backend(Settings(), paths)).tick()
        self.assertEqual(len(result.published), 1, result)
        session = conn.execute("SELECT * FROM sessions WHERE id=?", (result.published[0],)).fetchone()
        segments = conn.execute("SELECT * FROM segments WHERE session_id=? ORDER BY seq", (session["id"],)).fetchall()
        return session, segments

    def test_the_package_offers_every_call_the_backend_makes(self):
        """The early-stage package changed its interface once (OD-2); the offline tests use
        a stand-in, so this pins the stand-in's surface to the real one."""
        import transcribe_cpp as t

        self.assertEqual(t.__version__, "0.6.0")
        self.assertTrue(issubclass(t.OutputTruncated, t.TranscribeError))
        run = inspect.signature(t.Session.run).parameters
        self.assertEqual((run["language"].default, run["timestamps"].default), (None, "auto"))
        for name in ("session", "close"):
            self.assertTrue(callable(getattr(t.Model, name)))
        self.assertTrue(callable(t.Session.close) and callable(t.set_log_callback))
        fields = {cls: {f.name for f in dataclasses.fields(cls)} for cls in (t.Result, t.Segment, t.Word)}
        self.assertLessEqual({"text", "language", "segments", "words"}, fields[t.Result])
        self.assertLessEqual({"text", "t0_ms", "t1_ms"}, fields[t.Segment])
        self.assertLessEqual({"text", "t0_ms", "t1_ms", "seg_index"}, fields[t.Word])
        self.assertTrue(issubclass(t.OutputRepetition, t.OutputTruncated))
        self.assertTrue(hasattr(t.OutputTruncated, "partial_result"))
        self.assertTrue(issubclass(t.Aborted, t.TranscribeError))  # E2: a stop fails the segment

    def test_sat4_both_languages_reach_the_published_transcript(self):
        smoke = smoke_engine()
        wav = self.root / "sat4.wav"
        smoke.make_fixture(wav)
        session, segments = self.publish(wav)
        text = Path(session["transcript_path"]).read_text(encoding="utf-8")
        for phrase in smoke.PHRASES:
            self.assertIn(phrase, smoke.fold(text))
        self.assertEqual(session["model"], self.model.stem)  # ENG-8: the model file's name
        self.assertIn("- Language (auto-detected): unknown", text)
        self.assertTrue(json.loads(segments[0]["asr_words"]))  # ENG-2: word times stored

    def test_room_tone_and_silence_give_no_line(self):
        """ENG-5's Parakeet side: on ambient audio made here (no recording), the engine and the
        filters together write nothing."""
        rng, rate = np.random.default_rng(0), 16000
        pink = np.fft.irfft(np.fft.rfft(rng.standard_normal(60 * rate)) / np.sqrt(np.arange(1, 30 * rate + 2)), 60 * rate)
        hum = sum(np.sin(2 * np.pi * 60 * h * np.arange(30 * rate) / rate) / h for h in (1, 2, 3))
        parts = [np.zeros(60 * rate), pink / np.sqrt(np.mean(pink ** 2)) * 10 ** (-30 / 20),
                 hum / np.sqrt(np.mean(hum ** 2)) * 10 ** (-35 / 20)]
        wav = self.root / "ambient.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes((np.concatenate(parts) * 32767).astype(np.int16).tobytes())
        backend = asr.worker_backend(Settings(), SimpleNamespace())
        out = backend.transcribe(wav)
        backend.unload()
        self.assertEqual((out.segments, out.words, out.text), ([], [], ""))

    def test_a_batch_releases_its_memory(self):
        """ENG-6, in a fresh interpreter set up as the worker is (the engine is imported only
        at the first load): two batches, each ``transcribe`` then ``unload``.

        Asserted: ``unload`` gives back the model's share at once, and a second batch leaves
        no more behind than the first (nothing grows batch by batch). Printed, not asserted:
        the plan's OD-2 memory trigger (plan review I6), the footprint after ``unload`` over
        the figure before load. Measured on the mini on 2026-11-20 with the five-minute
        pilot: 16 MB before load, 96 after the engine's import, 275 loaded, 225 after unload
        and still 225 at +200 s; Python itself held 5 MB of it, so the rest is held inside
        the native library for the life of the process. The lane's result reports it."""
        script = (
            "import json, os, re, subprocess, sys, time\n"
            "from pathlib import Path\nfrom types import SimpleNamespace\nfrom unittest import mock\n"
            "def fp():\n"
            "    out = subprocess.check_output(['/usr/bin/footprint', str(os.getpid())], text=True)\n"
            "    v, u = re.search(r'phys_footprint:\\s+([\\d.]+)\\s+([KMG]?)B', out).groups()\n"
            "    return float(v) * {'': 1 / 1024 ** 2, 'K': 1 / 1024, 'M': 1.0, 'G': 1024.0}[u]\n"
            "from escuchito_core import asr\nfrom escuchito_core.settings import Settings\n"
            "row = {'before_load': fp()}\n"
            "with mock.patch('escuchito_core.models.store.resolve', return_value=Path(sys.argv[1])):\n"
            "    b = asr.worker_backend(Settings(), SimpleNamespace())\n"
            "    for n in (1, 2):\n"
            "        b.transcribe(sys.argv[2]); row[f'loaded_{n}'] = fp()\n"
            "        b.unload(); time.sleep(5); row[f'after_unload_{n}'] = fp()\n"
            "print(json.dumps(row))\n")
        wav = smoke_engine_fixture(self.root)
        done = subprocess.run([sys.executable, "-c", script, str(self.model), str(wav)], cwd=str(REPO / "core"),
                              capture_output=True, text=True, timeout=1800)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        row = json.loads(done.stdout.strip().splitlines()[-1])
        print(f"\nfootprint MB: {json.dumps({k: round(v) for k, v in row.items()})}; OD-2 trigger figure "
              f"(after unload over before load): {row['after_unload_1'] - row['before_load']:.0f} MB", flush=True)
        self.assertLess(row["after_unload_1"], row["loaded_1"] - 20.0)
        self.assertLess(row["after_unload_2"], row["after_unload_1"] + 16.0)

    def test_sat5_the_long_fixture_gives_lines_of_15_seconds_at_most_that_run_on(self):
        wav = os.environ.get("ESCUCHITO_ENGINE_LONG_WAV")
        if not wav:
            self.skipTest("set ESCUCHITO_ENGINE_LONG_WAV to a say_fixture.py WAV with its .json manifest")
        wav = Path(wav)
        manifest = json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))
        started = time.monotonic()
        session, segments = self.publish(wav)
        elapsed = time.monotonic() - started
        lines = [line for seg in segments for line in json.loads(seg["asr_segments"])]
        cuts = [begin / 16000 for begin, _ in pieces.cuts(wav)[1:]]
        report = sat5_report(lines, manifest, cuts, elapsed)
        if os.environ.get("ESCUCHITO_ENGINE_REPORT"):
            Path(os.environ["ESCUCHITO_ENGINE_REPORT"]).write_text(json.dumps(report, indent=2))
        print("\n" + json.dumps({k: v for k, v in report.items() if k != "stored_lines"}), flush=True)
        self.assertTrue(lines)
        for check in ("over_15s", "out_of_order", "outside", "jumps", "at_cuts", "turns_under_floor", "doubled"):
            self.assertEqual(report[check], [], check)


def smoke_engine_fixture(root: Path) -> Path:
    wav = root / "sat4.wav"
    if not wav.exists():
        smoke_engine().make_fixture(wav)
    return wav


if __name__ == "__main__":
    unittest.main()
