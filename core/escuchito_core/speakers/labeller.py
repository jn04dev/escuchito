"""Who speaks when, by one model: Nemotron 3 Diarization through ``transcribe.cpp``.

The main labeller since 2026-12-23 (SPK-14 step 1, for up to 8 speakers in a piece). It
hears a piece whole and gives each voice one number from start to end, so it does not cut
the audio into windows and group them afterwards as the ``sherpa-onnx`` pipeline does.
Measured beside that pipeline (Linux, the kept format): the share of time given to the
wrong person went from 7.8 to 0.0 % (3 speakers), 9.1 to 0.0 % (6), 16.8 to 6.4 % (8) and
11.6 to 0.7 % (30-second excerpts of real meetings). It leaves out more quiet speech
there: 33 % of the talk missed against 25 %.

``clean`` applies SPK-14's two lengths to its turns, as the pipeline does to its own.
``transcribe_cpp`` is imported only when a claimed job loads the model (SPK-1), as
``diarize`` says of ``sherpa_onnx``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

import numpy as np

from . import constants


class Labeller:
    """The loaded model and its session."""

    def __init__(self, model_path: Path):
        import transcribe_cpp

        from ..asr.transcribe_cpp_backend import route_native_log

        route_native_log(transcribe_cpp)
        self._model = transcribe_cpp.Model(str(model_path))
        try:
            self._session = transcribe_cpp.DiarizeSession(self._model, n_threads=constants.LABELLER_THREADS)
        except BaseException:
            self._model.close()   # a model no labeller owns would keep its memory
            raise

    def run(self, pcm: np.ndarray) -> list:
        """``(start_s, end_s, speaker)`` for one piece, in the piece's own seconds."""
        if not len(pcm):
            return []
        found = self._session.run(np.ascontiguousarray(pcm, dtype=np.float32))
        return clean((s.t0_ms / 1000.0, s.t1_ms / 1000.0, int(s.speaker_id)) for s in found)

    def close(self) -> None:
        """Give back the session, then the model it uses."""
        try:
            self._session.close()
        finally:
            self._model.close()


def clean(turns: Iterable) -> list:
    """Each speaker's turns joined across pauses of up to ``MIN_DURATION_OFF``, then those
    of ``MIN_DURATION_ON`` or less left out, in time order."""
    by_speaker: dict = {}
    for start, end, speaker in sorted(turns):
        spans = by_speaker.setdefault(speaker, [])
        if spans and start - spans[-1][1] <= constants.MIN_DURATION_OFF:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    return sorted((s, e, k) for k, spans in by_speaker.items() for s, e in spans
                  if e - s > constants.MIN_DURATION_ON)


def is_full(turns: Iterable) -> bool:
    """Whether every speaker number the model has is in use: there may be more people."""
    return len({t[2] for t in turns}) >= constants.LABELLER_MAX_SPEAKERS
