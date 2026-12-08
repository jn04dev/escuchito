"""A scratch home for the kept-audio tests (lane L09; AUD-1 to AUD-10).

Everything here is made by the test: a store at version 6 in a temporary home (never a
real one), sessions and segments inserted directly, synthetic speech from macOS `say`
through L01's ``build/fixtures/say_fixture.py`` (plan 5.3), a pendant-born container built
from the committed synthetic ``.omiopus`` fixture, and the two contexts the seams take
(``reconciler.ReconcileContext`` and ``services.ServiceContext``).
"""
import atexit
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from escuchito_core.capture.opus_container import OpusContainerWriter, read_frames
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.reconciler import ReconcileContext
from escuchito_core.services import ServiceContext
from escuchito_core.settings import Settings

TESTS = Path(__file__).resolve().parent
FIXTURE_SCRIPT = TESTS.parents[1] / "build" / "fixtures" / "say_fixture.py"
SYNTHETIC_OMIOPUS = TESTS / "fixtures" / "synthetic-fs320.omiopus"
NOW = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
CREATED = NOW - timedelta(hours=1)

_cache_dir = None
_cache = {}


def _cache_root() -> Path:
    global _cache_dir
    if _cache_dir is None:
        _cache_dir = Path(tempfile.mkdtemp(prefix="l09-fixtures-"))
        atexit.register(shutil.rmtree, _cache_dir, True)
    return _cache_dir


def _say_fixture():
    module = sys.modules.get("say_fixture")
    if module is None:
        spec = importlib.util.spec_from_file_location("say_fixture", FIXTURE_SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules["say_fixture"] = module  # dataclasses look the module up by name
        spec.loader.exec_module(module)
    return module


def speech_wav(seconds: int = 60) -> Path:
    """A 16 kHz mono WAV of synthetic `say` speech, made once per length for the run."""
    key = ("say", seconds)
    if key not in _cache:
        fixture = _say_fixture()
        out = _cache_root() / f"say-{seconds}s.wav"
        fixture.make_fixture(out, [fixture.Speaker("Samantha", "en")], seconds, seconds)
        _cache[key] = out
    return _cache[key]


def pendant_container(repeats: int = 24) -> Path:
    """A pendant-born ``.omiopus``: the committed synthetic container's 2.5 s of frames,
    repeated (24 times is one minute), so the kept file's size per minute is not
    dominated by the m4a header."""
    key = ("omiopus", repeats)
    if key not in _cache:
        info, frames = read_frames(SYNTHETIC_OMIOPUS)
        frames = list(frames)
        out = _cache_root() / f"pendant-{repeats}.omiopus"
        writer = OpusContainerWriter(out, info.codec_id, info.frame_ms, info.sample_rate)
        for _ in range(repeats):
            for frame in frames:
                writer.add_frame(frame)
        writer.close()
        _cache[key] = out
    return _cache[key]


def afinfo(path: Path) -> dict:
    """Duration, format list and channel count of an audio file, read by macOS `afinfo`."""
    text = subprocess.run(["/usr/bin/afinfo", str(path)], capture_output=True, text=True,
                          check=True, timeout=60).stdout
    return {"duration": float(re.search(r"estimated duration: ([0-9.]+) sec", text).group(1)),
            "formats": re.findall(r"format:\s+(\d+) ch,\s+(\d+) Hz, (\w+)", text),
            "file_type": re.search(r"File type ID:\s+(\w+)", text).group(1)}


class AudioHome:
    """One scratch home with its store; removed when the test ends."""

    def __init__(self, test, settings: Settings = None):
        self.root = Path(tempfile.mkdtemp(prefix="l09-home-"))
        test.addCleanup(shutil.rmtree, self.root, True)
        self.paths = Paths(home=self.root / "home", transcripts_dir=self.root / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        test.addCleanup(self.conn.close)
        self.settings = settings or Settings()
        self.stop = threading.Event()

    # -- the store ---------------------------------------------------------------------
    def session(self, *, status="published", kind="live", created=CREATED, review=None) -> int:
        iso = created.isoformat()
        ident = self.conn.execute(
            "INSERT INTO sessions(uuid, kind, status, started_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (f"synthetic-{self.conn.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]}",
             kind, status, iso, iso, iso)).lastrowid
        if review is not None:
            self.review(ident, review)
        return ident

    def review(self, ident: int, data: dict) -> None:
        self.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) "
                          "DO UPDATE SET value = excluded.value", (f"review.{ident}", json.dumps(data)))

    def segment(self, session_id: int, *, path=None, source="mic", status="transcribed",
                duration_s=None, state=None, kept_path=None, asr=None) -> int:
        seq = self.conn.execute("SELECT COUNT(*) FROM segments WHERE session_id=?",
                                (session_id,)).fetchone()[0]
        lines = asr if asr is not None else [[0.0, 1.0, "synthetic line", "en"]]
        return self.conn.execute(
            "INSERT INTO segments(session_id, seq, source, status, started_at, start_reason, "
            "media_path, media_format, duration_s, asr_segments, kept_audio_state, kept_audio_path, "
            "kept_audio_format) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (session_id, seq, source, status, CREATED.isoformat(), "voice",
             None if path is None else str(path),
             None if path is None else Path(path).suffix.lstrip("."), duration_s,
             json.dumps(lines), state, None if kept_path is None else str(kept_path),
             None if kept_path is None else "m4a")).lastrowid

    def row(self, segment_id: int):
        return self.conn.execute("SELECT * FROM segments WHERE id=?", (segment_id,)).fetchone()

    def command(self, kind: str, payload: dict) -> int:
        return self.conn.execute("INSERT INTO commands(kind, payload, created_at) VALUES (?,?,?)",
                                 (kind, json.dumps(payload), NOW.isoformat())).lastrowid

    # -- files -------------------------------------------------------------------------
    def place(self, source: Path, folder: str, name: str) -> Path:
        """Copy a fixture into ``<home>/<folder>/<name>`` (made by the test)."""
        target = self.paths.home / folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        return target

    def kept_names(self) -> list:
        folder = self.paths.kept_dir
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    # -- contexts ----------------------------------------------------------------------
    def reconcile_ctx(self, *, first_tick=False, waiting=False, clock=NOW, conn=None) -> ReconcileContext:
        return ReconcileContext(conn or self.conn, self.paths, self.settings, lambda: clock,
                                first_tick, waiting, lambda: None, self.stop)

    def service_ctx(self) -> ServiceContext:
        def conn():
            return open_db(self.paths.store)
        return ServiceContext(conn, lambda: self.paths, lambda: self.settings, None,
                              lambda name, payload=None: None, lambda: None, self.stop)
