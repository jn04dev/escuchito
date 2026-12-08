"""A stand-in ``transcribe_cpp`` package for the backend's tests (lane L05).

It offers the calls ``asr/transcribe_cpp_backend.py`` makes into the real package 0.4.2,
with the same names, arguments and result shapes (times in whole milliseconds), and no
native library: the core suite's environment does not install the engine. The live test
``test_engine_live`` checks that the real package still offers each of these names.

``FakeEngine(outcomes)`` answers the n-th ``Session.run`` with ``outcomes[n]``: a
``Result`` (see ``result``), an exception to raise, or a callable given the samples.
"""
from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field

_ABSENT = object()


def install(test, module):
    """Put ``module`` in ``sys.modules`` as ``transcribe_cpp`` for one test, and take only
    that entry back after it. ``mock.patch.dict(sys.modules)`` would restore the whole
    table and so drop numpy too, when the test imported it first; numpy cannot load twice."""
    before = sys.modules.get("transcribe_cpp", _ABSENT)
    sys.modules["transcribe_cpp"] = module

    def restore():
        if before is _ABSENT:
            sys.modules.pop("transcribe_cpp", None)
        else:
            sys.modules["transcribe_cpp"] = before

    test.addCleanup(restore)


class TranscribeError(RuntimeError):
    pass


class OutputTruncated(TranscribeError):
    partial_result = None


class OutputRepetition(OutputTruncated):
    pass


class Aborted(TranscribeError):
    partial_result = None


@dataclass(frozen=True)
class Segment:
    text: str
    t0_ms: int
    t1_ms: int
    first_word: int = 0
    n_words: int = 0
    first_token: int = 0
    n_tokens: int = 0
    speaker_id: int = 0


@dataclass(frozen=True)
class Word:
    text: str
    t0_ms: int
    t1_ms: int
    seg_index: int = 0
    first_token: int = 0
    n_tokens: int = 0


@dataclass(frozen=True)
class Result:
    text: str
    language: str
    segments: tuple = ()
    words: tuple = ()
    raw_text: str = ""
    timestamp_kind: str = "word"
    speaker_segments: tuple = ()
    tokens: tuple = ()
    timings: object = None


def result(*spans, language="en"):
    """A Result from spans ``(text, t0_ms, t1_ms, [(word, t0_ms, t1_ms), ...])``."""
    segments, words = [], []
    for index, (text, t0, t1, ws) in enumerate(spans):
        segments.append(Segment(text, t0, t1, first_word=len(words), n_words=len(ws)))
        words.extend(Word(w, a, b, seg_index=index) for w, a, b in ws)
    return Result(" ".join(s[0] for s in spans), language, tuple(segments), tuple(words))


@dataclass
class FakeEngine:
    outcomes: list = field(default_factory=list)
    opened: list = field(default_factory=list)     # model paths, in order
    closed: int = 0                                 # models closed
    runs: list = field(default_factory=list)       # (samples, keyword arguments) per run
    log_handler: object = None
    log_installs: int = 0
    keep_samples: bool = True                       # False: ``runs`` holds the length only
    load_error: BaseException | None = None         # raised by ``Model(...)`` when set
    loads: int = 0                                  # ``Model(...)`` calls, raising ones included

    def module(self):
        engine = self

        class Session:
            def __init__(self, model):
                self._model = model

            def run(self, pcm, **kwargs):
                if self._model.closed:
                    raise TranscribeError("model is closed")
                engine.runs.append((pcm if engine.keep_samples else len(pcm), kwargs))
                outcome = engine.outcomes[len(engine.runs) - 1]
                if callable(outcome) and not isinstance(outcome, type):
                    outcome = outcome(pcm)
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

            def close(self):
                pass

        class Model:
            def __init__(self, path, **kwargs):
                engine.loads += 1
                if engine.load_error is not None:
                    raise engine.load_error
                engine.opened.append(str(path))
                self.closed = False

            def session(self, **kwargs):
                return Session(self)

            def close(self):
                if not self.closed:
                    self.closed = True
                    engine.closed += 1

        def set_log_callback(handler):
            engine.log_handler = handler
            engine.log_installs += 1

        mod = types.ModuleType("transcribe_cpp")
        mod.__version__ = "0.4.2"
        mod.Model, mod.set_log_callback = Model, set_log_callback
        mod.TranscribeError, mod.OutputTruncated = TranscribeError, OutputTruncated
        mod.OutputRepetition, mod.Aborted = OutputRepetition, Aborted
        mod.Result, mod.Segment, mod.Word = Result, Segment, Word
        return mod
