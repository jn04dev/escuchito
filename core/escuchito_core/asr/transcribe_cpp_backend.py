"""The ``transcribe_cpp`` speech backend: Parakeet Ultra through ``transcribe.cpp`` (ENG-1).

The worker transcribes a recording's WAV in pieces of at most 10 minutes (``pieces``),
hands each piece to the engine with no language (ENG-4), moves the engine's times onto
the recording's clock (ENG-11), and turns the spans into lines of at most 15 seconds
with the two carried filters applied (``postfilter``; ENG-3, ENG-5). It returns word
times (ENG-2) and no language (OD-3).

The engine's package says "Development Status :: 1 - Planning" and has changed its
interface once, so every call this lane makes into it is in ``_Engine`` below, and an
interface change lands there alone. ``transcribe_cpp`` is imported only when a model
is loaded: importing it loads the native library and starts Metal, which an idle
worker, and the core suite, must not pay for.
"""
from __future__ import annotations

import gc
import logging
import time
from pathlib import Path

from . import pieces, postfilter
from .backend import ASRBackend, SAMPLE_RATE, Segment, TranscriptionResult, Word

log = logging.getLogger(__name__)
_native = log.getChild("native")

# The package's levels (TRANSCRIBE_LOG_LEVEL_*: 1 info, 2 warn, 3 error, 4 debug, 5 a
# continued line) as the core's. Info is per kernel and per run, so it goes to debug; a
# continued line takes the level of the line before it.
_NATIVE_LEVELS = {2: logging.WARNING, 3: logging.ERROR}
_CONTINUED = 5
_last_level = logging.DEBUG  # the level of the last line that was not a continuation
_log_routed_for = None  # the package module whose callback is installed

# MOD-6: after a load raises, the same file is tried again once this long has passed (or
# at once when the store finds another file or that one changes), so a passing error (a
# short read, memory pressure) does not hold recordings until the worker restarts.
RETRY_LOAD_S = 600.0
_now = time.monotonic  # the clock of that wait (a seam for the tests)


def _route_native_log(level: int, message: str) -> None:
    """Called from the native library's threads; ``logging`` is thread-safe. Lines of two
    threads that interleave may give a continued line the other thread's level."""
    global _last_level
    if level != _CONTINUED:
        _last_level = _NATIVE_LEVELS.get(level, logging.DEBUG)
    _native.log(_last_level, "%s", message.rstrip("\n"))


def route_native_log(transcribe_cpp) -> None:
    """Send the package's own log to ours: once per process, before the first model, as the
    package asks. About 50 lines of Metal start-up still reach stderr before any callback
    can run."""
    global _log_routed_for
    if _log_routed_for is not transcribe_cpp:
        transcribe_cpp.set_log_callback(_route_native_log)
        _log_routed_for = transcribe_cpp


class _Engine:
    """One loaded model and its session: every call into ``transcribe_cpp``."""

    def __init__(self, model_path: Path):
        import transcribe_cpp

        route_native_log(transcribe_cpp)
        self._tc = transcribe_cpp
        self._model = transcribe_cpp.Model(str(model_path))
        try:
            self._session = self._model.session()
        except BaseException:
            self._model.close()  # a model no engine owns would keep its memory
            raise

    def run(self, samples, number: int, offset_s: float) -> tuple[list[postfilter.Span], int]:
        """The engine's spans for piece ``number`` (from 1), at ``offset_s``, in seconds
        from the piece's start, and how many words it numbered into no segment (dropped).
        No language is passed (ENG-4); times are asked per word (ENG-2).

        Every engine error is raised and fails the segment, its audio kept (ENG-7). A stop
        (``OutputTruncated``, its ``OutputRepetition`` loop guard, or ``Aborted``) is
        raised as ``EngineStopped`` naming the piece and the stop; the partial transcript
        it carries is not kept, so no part of the recording is published as if whole."""
        try:
            result = self._session.run(samples, timestamps="word")
        except (self._tc.OutputTruncated, self._tc.Aborted) as exc:
            raise EngineStopped(f"the engine stopped on piece {number} (at {offset_s:.1f}s): "
                                f"{type(exc).__name__}: {exc}") from exc
        words: list[list[Word]] = [[] for _ in result.segments]
        unplaced = 0
        for w in result.words:
            if 0 <= w.seg_index < len(words):
                words[w.seg_index].append(Word(w.t0_ms / 1000, w.t1_ms / 1000, w.text))
            else:
                unplaced += 1
        return [(Segment(s.t0_ms / 1000, s.t1_ms / 1000, s.text), words[i])
                for i, s in enumerate(result.segments)], unplaced

    def close(self) -> None:
        """Free the session, then the model (the package frees in that order anyway); the
        model is closed even when the session's close raises."""
        try:
            self._session.close()
        finally:
            self._model.close()


def _identity(path) -> tuple:
    """A resolved model file as the load knew it: a new download or a replaced file differs."""
    try:
        st = Path(path).stat()
    except OSError:
        return (str(path), None)
    return (str(path), st.st_size, st.st_mtime_ns, st.st_ino)


class EngineStopped(RuntimeError):
    """The engine stopped a piece early; the message names the piece and the stop."""


class ModelNotInstalled(RuntimeError):
    """The catalogue's model is not installed (or its file no longer checks out)."""


class TranscribeCppBackend(ASRBackend):
    """``model_id`` is the catalogue id in ``settings.model``; its file is found through
    ``models.store.resolve(model_id, paths)``, the one way the model reaches the backend
    (plan 6.2). It is asked again before every claim, so a model installed while the
    worker runs is used without a restart.

    ``name`` is what ``sessions.model`` records (ENG-8): the loaded model file's name
    without its extension (``parakeet-ultra-Q8_0``), and the catalogue id until a model
    has been loaded."""

    def __init__(self, model_id: str, paths):
        self.name = model_id
        self._model_id = model_id
        self._paths = paths
        self._engine: _Engine | None = None
        self._failed: tuple | None = None  # the file whose load last raised (``_identity``)
        self._failed_at = 0.0  # when it raised (``_now``)

    def _resolve(self) -> Path | None:
        from ..models import store

        return store.resolve(self._model_id, self._paths)

    def available(self) -> bool:
        """MOD-6: false while the store finds no usable model file, so the drain claims
        nothing and recordings stay queued. As cheap as ``resolve``, which is built to be
        asked before every claim (it hashes a file again only when the file changes).

        Also false for a file whose load raised (a Metal or native load error), until the
        store resolves another file or that one changes, ``RETRY_LOAD_S`` has passed, or the
        worker restarts: the drain then stops after the one recording it had claimed, which
        stays queued, instead of failing every recording in the queue."""
        found = self._resolve()
        if found is None:
            return False
        if self._failed is None or _identity(found) != self._failed:
            return True
        return _now() - self._failed_at >= RETRY_LOAD_S

    def load(self) -> None:
        """Load the model ``resolve`` finds. A load that raises is kept in memory (see
        ``available``) and in the record ``health`` reads (``models.load_record``); one that
        succeeds removes that record."""
        from ..models import load_record

        if self._engine is not None:
            return
        found = self._resolve()
        if found is None:
            raise ModelNotInstalled(f"the speech model {self._model_id} is not installed")
        try:
            self._engine = _Engine(found)
        except Exception as exc:
            self._failed, self._failed_at = _identity(found), _now()
            log.warning("the speech model %s failed to load; recordings stay queued until the file changes, "
                        "the load is tried again in %d minutes, or the worker restarts",
                        found, RETRY_LOAD_S // 60, exc_info=True)
            load_record.note(self._paths, self._model_id, found, exc)
            raise
        self._failed = None
        load_record.clear(self._paths, self._model_id)
        self.name = Path(found).stem

    def unload(self) -> None:
        """ENG-6: free the session and the model when a batch ends
        (``TranscriptionDriver.drain`` calls this); the next batch loads it again. Safe
        before any load and twice.

        Not everything comes back: measured on a mini, the native library keeps a pool of
        about 130 to 210 MB for the life of the process (reused by the next batch, so it
        does not grow), and its import costs about 80 MB. Only the process's exit returns
        those; that is the plan's OD-2 memory trigger, reported in lane L05's result."""
        engine, self._engine = self._engine, None
        if engine is not None:
            engine.close()
            del engine
            gc.collect()

    def transcribe(self, wav_path: str | Path) -> TranscriptionResult:
        """A 16 kHz mono PCM16 WAV as lines, words and no language (see the module)."""
        self.load()
        t0 = time.monotonic()
        spans: list[postfilter.Span] = []
        count, audio_s, unplaced = 0, 0.0, 0
        for piece in pieces.read(wav_path):
            offset = piece.offset_s
            count, audio_s = count + 1, offset + len(piece.samples) / SAMPLE_RATE
            found, missed = self._engine.run(piece.samples, count, offset)
            unplaced += missed
            for segment, words in found:
                spans.append((Segment(segment.start + offset, segment.end + offset, segment.text),
                              [Word(w.start + offset, w.end + offset, w.text) for w in words]))
            del piece  # the next piece is read only once this one is gone (ENG-11)
        lines = postfilter.clean(spans)
        elapsed = time.monotonic() - t0
        log.info("transcribed %.1fs of audio in %d piece(s) in %.1fs (%.1fx realtime): %d line(s), "
                 "%d dropped by the filters, %d word(s) outside their line held to its edge, %d word(s) "
                 "in no line dropped, %d cut span(s) whose text and words differ; model=%s", audio_s, count,
                 elapsed, audio_s / elapsed if elapsed else 0.0, len(lines.segments), lines.dropped,
                 lines.words_held, unplaced, lines.text_differs, self.name)
        return TranscriptionResult(text=" ".join(s.text for s in lines.segments), language=None,
                                   segments=lines.segments, words=lines.words)
