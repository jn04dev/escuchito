"""ASRBackend seam (plan task 15).

Backend-agnostic transcription interface. The worker gets its backend from
``asr.worker_backend`` alone; an in-process engine and an out-of-process one both
implement this SAME interface. Nothing downstream of the seam may know, or need to
know, which engine ran.

Why a WAV FILE PATH is the seam's currency (not in-memory PCM bytes):
an out-of-process sidecar consumes a file path natively (it shells out to a
whisper.cpp binary that reads the file); an in-process engine just reads the
file itself. A path is the one input both an in-process and a subprocess engine
can take without one of them having to marshal audio across a process boundary.
The seam therefore takes a path and stays silent on how the engine consumes it.

V2 CHANGE OF CURRENCY (deliberate). V1's seam took transient in-memory PCM16 bytes
and its NFR-3 guaranteed that PCM was NEVER persisted. V2 changes the seam to a WAV
FILE PATH specifically to enable the out-of-process sidecar (task 56), which can only
consume a file. That supersedes the V1 "PCM never persisted" note with a narrower
guarantee: audio is staged as a WAV FILE, but ONLY under the app-support directory
(never the vault); the vault receives transcripts only, never raw audio. Confirm this
staging-location rule against the V2 spec (the successor to V1 NFR-3) before relying
on it.

Contract of the input file: 16 kHz, mono, signed 16-bit little-endian PCM WAV.
``read_wav_pcm16`` enforces that so every backend can rely on it.
"""
from __future__ import annotations

import wave
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2  # bytes; PCM16
CHANNELS = 1


@dataclass(frozen=True)
class Segment:
    """One transcribed span. Times are seconds from the start of the WAV."""

    start: float
    end: float
    text: str


@dataclass(frozen=True)
class Word:
    """One word and its times, in seconds from the start of the WAV (ENG-2)."""

    start: float
    end: float
    text: str


@dataclass(frozen=True)
class TranscriptionResult:
    """Backend-agnostic output. ``language`` is the engine's auto-detected ISO
    code (or None if the engine could not decide). ``segments`` carry the
    timing the transcript renderer and any later diarization step consume.
    ``words`` is optional (ENG-2): a time for every word, written to
    ``segments.asr_words`` for the speaker step, or None from an engine without them.

    NO QUALITY/CONFIDENCE FIELDS, deliberately, and this seam briefly carried some. A
    ``Quality`` record was added on 2026-08-31 to feed the FR-9 post-ASR gate with the
    engine's no-speech probability and its degenerate-span drop ratio. Both were then
    MEASURED over the labelled corpus and both are useless here: the engine emitted
    ``no_speech_prob`` on every span of every file with the value 0.0, and the drop ratio
    ranks the corpus backwards (73 drops on the real conversation, none on five junk
    files). The adopted signal, distinct word 4-grams, reads ``text``, which this seam
    already carried. The record was removed rather than left in place, because a seam
    field is a contract every future backend must satisfy -- the Windows whisper.cpp
    sidecar (task 56) would have implemented a signal this project had already disproved.
    Do not re-add one without a requirement that reads it."""

    text: str
    language: str | None
    segments: list[Segment] = field(default_factory=list)
    words: list[Word] | None = None


def read_wav_pcm16(wav_path: str | Path) -> bytes:
    """Read a 16 kHz / mono / PCM16 WAV into raw little-endian PCM bytes.

    Rejects anything that is not exactly that format rather than silently
    resampling: upstream (capture, ingest, migration) is responsible for
    producing the canonical format, so a mismatch here is a real bug to surface,
    not something the ASR layer should paper over.
    """
    path = Path(wav_path)
    with wave.open(str(path), "rb") as w:
        rate, channels, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        if rate != SAMPLE_RATE or channels != CHANNELS or width != SAMPLE_WIDTH:
            raise ValueError(
                f"{path}: need {SAMPLE_RATE} Hz mono PCM16 WAV, got "
                f"{rate} Hz / {channels} ch / {width * 8} bit"
            )
        return w.readframes(w.getnframes())


class ASRBackend(ABC):
    """Seam every transcription engine implements.

    ``name`` is the engine/model identifier recorded per session so the record
    says which engine produced a transcript. ``load`` gives an engine a place to
    warm state (fetch/JIT/spawn a sidecar) up front; ``transcribe`` is the one
    method the pipeline calls per session.
    """

    name: str

    def available(self) -> bool:
        """False when no usable model is installed (or the one in use has gone): the
        drain then claims nothing and recordings stay queued (MOD-6). Asked before every
        claim, so it must be cheap. True unless an engine says otherwise."""
        return True

    def unload(self) -> None:
        """Release idle engine resources after a batch; safe before/after load.

        The serial caller must finish inference first. Engines without retained
        resources need no action. A later load/transcribe must work again.
        """

    @abstractmethod
    def load(self) -> None:
        """Prepare the engine (warm the model / spawn the sidecar). May be a
        no-op for engines that load lazily on first ``transcribe``. Idempotent."""

    @abstractmethod
    def transcribe(self, wav_path: str | Path) -> TranscriptionResult:
        """Transcribe a 16 kHz mono PCM16 WAV with multilingual auto-detection."""
