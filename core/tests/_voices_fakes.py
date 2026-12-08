"""Stand-ins for lane L12's tests: labelled recordings in a version 6 store, the two
service modules' handlers on a real store, and a voiceprint model that tells the tone
"voices" of ``tests._speakers_fakes`` apart by pitch.

A labelled recording is what lane L11's step leaves: a published recording whose
speakers and turns are rows (``speakers``, ``speaker_turns``) and whose
``speakers_status`` is ``ready``. Its audio is kept as ``.m4a`` when a test needs it
(the voiceprint step decodes it for real with ``afconvert``), or marked expired when a
test only edits names.
"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

from datetime import datetime, timezone
from unittest import mock

from escuchito_core import reconciler, services
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.settings import Settings, save_settings
from escuchito_core.speakers import people_service, service, voice_job

from tests._speakers_fakes import NOW, RATE, TONES, Store, voice_of


class ToneEmbedder:
    """``voiceprints.Embedder``'s interface: a voiceprint one-hot on the tone heard."""

    model_id = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced"

    def __init__(self, *, present=True):
        self.present = present
        self.loaded = False
        self.loads = self.releases = self.vecs = 0

    def installed(self, paths) -> bool:
        return self.present

    def load(self, paths) -> bool:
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

    def vec(self, samples):
        assert self.loaded, "vec called with the model released"
        self.vecs += 1
        v = np.zeros(len(TONES), np.float32)
        v[voice_of(samples)] = 1.0
        return v


def one_hot(voice: int) -> np.ndarray:
    v = np.zeros(len(TONES), np.float32)
    v[voice] = 1.0
    return v


class VoicesTestCase(unittest.TestCase):
    """A scratch home with a version 6 store and both service modules' handlers."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = Paths(home=self.root / "home", transcripts_dir=self.root / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        (self.root / "work").mkdir()
        self.store = Store(self.conn, self.paths, self.root / "work")
        self.settings = Settings()
        self.setUpHandlers()

    def setUpHandlers(self):
        """The handlers of one app; called again, a restarted app's."""
        self.ctx = services.ServiceContext(
            conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
            settings=lambda: self.settings, jobs=None, push=lambda *a: None,
            blocked_reason=lambda: None, stop=threading.Event())
        self.handlers = {**service.handlers(self.ctx), **people_service.handlers(self.ctx)}

    def call(self, method, params=None):
        return self.handlers[method](params)

    def switch(self, on: bool) -> None:
        """Set ``suggest_names`` as Settings does: in the app and in ``settings.json``."""
        self.settings = Settings(suggest_names=on)
        save_settings(self.paths.home, self.settings)

    def labelled(self, voices, *, kept=False, seconds=None, segments=None):
        """A recording labelled by the speaker step. ``voices``: per speaker (label 1, 2,
        ...) its turns ``(start_s, end_s)`` on the session clock; each speaker speaks
        the tone of its own index (``voice`` 0, 1, ...) unless ``voices`` maps a label
        to ``(voice, turns)``. Returns ``(session id, [speaker ids by label])``."""
        spec = [v if isinstance(v, tuple) and isinstance(v[0], int) else (i, v)
                for i, v in enumerate(voices)]
        spans = sorted((s, e, voice) for voice, turns in spec for s, e in turns)
        end = seconds or max(e for _s, e, _v in spans) + 1.0
        sid = self.store.recording(segments or [(end, spans)], kept_state="kept" if kept else "expired")
        ids = []
        for label, (_voice, turns) in enumerate(spec, start=1):
            clip = self.paths.clips_dir / f"{sid}-{label}.m4a"
            kid = self.conn.execute(
                "INSERT INTO speakers(session_id, label, talk_s, clip_path, clip_at_s, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sid, label, sum(e - s for s, e in turns), str(clip), turns[0][0], NOW)).lastrowid
            self.conn.executemany(
                "INSERT INTO speaker_turns(session_id, speaker_id, start_s, end_s, source) "
                "VALUES (?, ?, ?, ?, 'engine')", [(sid, kid, s, e) for s, e in turns])
            ids.append(kid)
        self.conn.execute("UPDATE sessions SET speakers_status = 'ready' WHERE id = ?", (sid,))
        return sid, ids

    def speaker(self, speaker_id) -> dict:
        return dict(self.conn.execute("SELECT * FROM speakers WHERE id = ?", (speaker_id,)).fetchone())

    def turns(self, speaker_id) -> list:
        return [tuple(r) for r in self.conn.execute(
            "SELECT start_s, end_s FROM speaker_turns WHERE speaker_id = ? ORDER BY start_s", (speaker_id,))]

    def people(self) -> list:
        return self.call("people.list")["people"]

    def stored_print(self, person_id, speaker_id, *, voice=0, model=ToneEmbedder.model_id) -> int:
        """A voiceprint as the worker's step stores it, taken from ``speaker_id``."""
        sid = self.speaker(speaker_id)["session_id"]
        return self.conn.execute(
            "INSERT INTO voiceprints(person_id, model, vector, source_session_id, source_speaker_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (person_id, model, one_hot(voice).astype("<f4").tobytes(), sid, speaker_id, NOW)).lastrowid

    def prints(self) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT id, person_id, model, source_session_id, source_speaker_id FROM voiceprints ORDER BY id")]


class VoiceJobTestCase(VoicesTestCase):
    """``VoicesTestCase`` with the worker's voiceprint step and a tone embedder."""

    def setUp(self):
        super().setUp()
        self.embedder = ToneEmbedder()
        self.enterContext(mock.patch.object(voice_job, "EMBEDDER", self.embedder))
        self.enterContext(mock.patch.object(voice_job, "_held_since", None))
        self.stop = threading.Event()

    def step(self, *, first_tick=False, waiting=False, between_units=None):
        ctx = reconciler.ReconcileContext(
            conn=self.conn, paths=self.paths, settings=self.settings,
            clock=lambda: datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc),
            first_tick=first_tick, transcription_waiting=waiting,
            between_units=between_units or (lambda: None), stop=self.stop)
        return voice_job.reconcile_step(ctx)

    def run_steps(self, limit=20) -> int:
        """Step until there is nothing left to do; returns how many steps did work."""
        for n in range(limit):
            if not self.step():
                return n
        raise AssertionError(f"the step still had work after {limit} steps")

    def suggestions(self) -> list:
        return [tuple(r) for r in self.conn.execute(
            "SELECT speaker_id, person_id, state FROM speaker_suggestions ORDER BY speaker_id, person_id")]


__all__ = ["NOW", "RATE", "ToneEmbedder", "VoiceJobTestCase", "VoicesTestCase", "one_hot"]
