"""Stand-ins for the speaker step's tests: tone recordings in the kept format, a store
with published recordings, and speaker models that tell voices apart by pitch.

Each "voice" is a pure tone. ``ToneModels`` labels a piece by finding the tone of every
quarter second, numbers the voices of each piece by first appearance (so the same voice
carries a different label in different pieces, as the real pipeline's do), and gives a
voiceprint that is one-hot on the tone. Everything else the step does runs for real:
``afconvert`` decodes the kept ``.m4a`` and encodes the clips, the pieces, the link across
pieces, the store writes and the clean-up.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import unittest
import wave
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import numpy as np

from escuchito_core import reconciler
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.settings import Settings
from escuchito_core.speakers import job

RATE = 16000
TONES = (350.0, 650.0, 950.0, 1250.0, 1550.0, 1850.0, 2150.0, 2450.0)
NOW = "2026-11-20T10:00:00+00:00"
FRAME_S = 0.25
EDGE = 0.3   # a turn edge may move by about one stand-in frame after HE-AAC


def tone_wav(path: Path, seconds: float, spans) -> None:
    """A 16 kHz mono WAV of ``seconds``: voice ``v``'s tone over each ``(start, end, v)``."""
    pcm = np.zeros(int(round(seconds * RATE)), np.float32)
    for start, end, voice in spans:
        a, b = int(start * RATE), int(end * RATE)
        t = np.arange(b - a) / RATE
        pcm[a:b] = 0.3 * np.sin(2 * np.pi * TONES[voice] * t)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((pcm * 32767).astype("<i2").tobytes())


def kept_m4a(wav: Path, m4a: Path) -> None:
    """The kept format (AUD-2): HE-AAC mono 32 kbps."""
    subprocess.run(["/usr/bin/afconvert", "-f", "m4af", "-d", "aach", "-b", "32000", str(wav), str(m4a)],
                   check=True, capture_output=True, timeout=120)


def m4a_seconds(path: Path) -> float:
    out = subprocess.run(["/usr/bin/afinfo", str(path)], check=True, capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "estimated duration" in line:
            return float(line.split(":")[1].split()[0])
    raise AssertionError(f"no duration in afinfo output for {path}")


def voice_of(samples) -> int:
    """The voice whose tone is strongest in ``samples``."""
    spectrum = np.abs(np.fft.rfft(np.asarray(samples, np.float64)))
    freqs = np.fft.rfftfreq(len(samples), 1 / RATE)
    return int(np.argmin([abs(freqs[int(np.argmax(spectrum))] - f) for f in TONES]))


class ToneModels:
    """``diarize.SpeakerModels``' interface, telling voices apart by pitch."""

    model_id = "tone-model"
    main = False   # repaired as the pipeline's labels are

    def __init__(self, *, present=True, on_diarize=None):
        self.present = present     # whether both models are installed
        self.on_diarize = on_diarize   # called with the piece's audio before labelling it
        self.loaded = False
        self.loads = self.releases = 0
        self.pieces = []

    def installed(self, paths) -> bool:
        return self.present

    def load(self, paths, threshold=None) -> bool:   # no clustering here: the pitch decides
        if not self.present:
            return False
        if not self.loaded:
            self.loads += 1
        self.loaded = True
        return True

    def release(self) -> None:
        if self.loaded:
            self.releases += 1
        self.loaded = False

    def diarize(self, pcm):
        assert self.loaded, "diarize called with the models released"
        self.pieces.append(len(pcm) / RATE)
        if self.on_diarize is not None:
            self.on_diarize(pcm)
        step = int(FRAME_S * RATE)
        labels, turns = {}, []
        for i in range(0, len(pcm) - step + 1, step):
            frame = pcm[i:i + step]
            if float(np.sqrt(np.mean(frame ** 2))) < 0.02:
                continue
            k = labels.setdefault(voice_of(frame), len(labels))
            start, end = i / RATE, (i + step) / RATE
            if turns and turns[-1][2] == k and abs(turns[-1][1] - start) < 1e-9:
                turns[-1][1] = end
            else:
                turns.append([start, end, k])
        return [tuple(t) for t in turns]

    def crowd(self, pcm, turns):
        return None   # these voices never use every number a labeller has

    def vec(self, samples):
        v = np.zeros(len(TONES), np.float32)
        v[voice_of(samples)] = 1.0
        return v


class Store:
    """Published recordings in a version 6 store, their audio kept as ``.m4a``."""

    def __init__(self, conn, paths, folder: Path):
        self.conn, self.paths, self.folder = conn, paths, folder
        self.n = 0

    def recording(self, segments, *, status="published", kept_state="kept", lines=None):
        """``segments``: per segment ``(seconds, spans)`` with ``spans`` as ``tone_wav``
        takes them, or ``("failed", seconds)`` for a failed segment. ``lines``: per
        segment its speech lines ``[start, end, text]``; by default one line per span."""
        self.n += 1
        cur = self.conn.execute(
            "INSERT INTO sessions(uuid, kind, status, started_at, created_at, updated_at, transcript_path) "
            "VALUES (?, 'live', ?, ?, ?, ?, ?)",
            (f"rec-{self.n}", status, NOW, NOW, NOW, str(self.folder / f"rec-{self.n}.md")))
        sid = cur.lastrowid
        (self.folder / f"rec-{self.n}.md").write_text(f"transcript {self.n}\n", encoding="utf-8")
        for seq, seg in enumerate(segments, start=1):
            if seg[0] == "failed":
                self.conn.execute(
                    "INSERT INTO segments(session_id, seq, source, status, started_at, start_reason, duration_s) "
                    "VALUES (?, ?, 'mic', 'failed', ?, 'voice', ?)", (sid, seq, NOW, seg[1]))
                continue
            seconds, spans = seg
            seg_lines = lines[seq - 1] if lines is not None else [[s, e, "word"] for s, e, _ in spans]
            gid = self.conn.execute(
                "INSERT INTO segments(session_id, seq, source, status, started_at, start_reason, duration_s, "
                "asr_segments) VALUES (?, ?, 'mic', 'transcribed', ?, 'voice', ?, ?)",
                (sid, seq, NOW, seconds, json.dumps([[s, e, t, None] for s, e, t in seg_lines]))).lastrowid
            kept = None
            if kept_state == "kept":
                wav = self.folder / f"{gid}.wav"
                tone_wav(wav, seconds, spans)
                self.paths.kept_dir.mkdir(parents=True, exist_ok=True)
                kept = self.paths.kept_dir / f"{gid}.m4a"
                kept_m4a(wav, kept)
                wav.unlink()
            self.conn.execute("UPDATE segments SET kept_audio_state = ?, kept_audio_path = ?, "
                              "kept_audio_format = ? WHERE id = ?",
                              (kept_state, None if kept is None else str(kept),
                               None if kept is None else "m4a", gid))
        return sid

    def status(self, sid):
        row = self.conn.execute("SELECT speakers_status, speaker_attempts FROM sessions WHERE id = ?",
                                (sid,)).fetchone()
        return row[0], row[1]

    def speakers(self, sid):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM speakers WHERE session_id = ? ORDER BY label", (sid,))]

    def turns(self, sid, speaker_id):
        return [(r[0], r[1]) for r in self.conn.execute(
            "SELECT start_s, end_s FROM speaker_turns WHERE session_id = ? AND speaker_id = ? "
            "ORDER BY start_s", (sid, speaker_id))]


def context(conn, paths, *, first_tick=False, waiting=False, stop=None, between_units=None):
    return reconciler.ReconcileContext(
        conn=conn, paths=paths, settings=Settings(),
        clock=lambda: datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc),
        first_tick=first_tick, transcription_waiting=waiting,
        between_units=between_units or (lambda: None), stop=stop or threading.Event())


class SpeakerJobTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = Paths(home=root / "home", transcripts_dir=root / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        (root / "work").mkdir()
        self.store = Store(self.conn, self.paths, root / "work")
        self.models = ToneModels()
        self.enterContext(mock.patch.object(job, "MODELS", self.models))

    def step(self, **kwargs):
        return job.reconcile_step(context(self.conn, self.paths, **kwargs))

    def assertTurns(self, got, want):
        self.assertEqual(len(got), len(want), got)
        for (s, e), (ws, we) in zip(got, want):
            self.assertAlmostEqual(s, ws, delta=EDGE)
            self.assertAlmostEqual(e, we, delta=EDGE)
