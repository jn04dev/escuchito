"""Max-windowed RMS measurement for away-capture audio. IT NO LONGER GATES ANYTHING.

FR-9 was amended on 2026-08-31 and the energy gate this module used to be is RETIRED.
What survives here is the measurement (``score_wav`` / ``max_windowed_rms``), recorded on
the row by ``record_energy_diagnostic`` for plan task 31's calibration, and the crash-safe
quarantine transition (``quarantine_segment``) that the new gate reuses. The junk VERDICT
now comes from ``pipeline.transcript_gate``, after transcription, and is applied by
``worker._judge_transcript``.

WHY IT WAS RETIRED RATHER THAN RETUNED. Measured across every real Omi recording on the
development machine (21 files), the metric ranks the corpus BACKWARDS: the clearest junk
file in it (96 s of "Thank you. We'll be right back.") scores 839, HIGHER than three files
full of real conversation at 638, 743 and 791. No value of the threshold is correct,
because the ordering itself is wrong. The interim drop from 900 to 600 (commit `590b2eb`)
bought margin on that corpus and was never a calibration.

``DEFAULT_RMS_THRESHOLD`` REMAINS ONLY AS A RECORDED FIGURE, so a later calibration can
see what the retired gate WOULD have done on a given recording. Nothing reads it to make
a decision, and ``decide_rms`` is retained for the same reason: it computes the retired
verdict for the record, and its result is written to the row, not acted on.

CORRECTION, and it is worth keeping because the wrong version was written into the SPC
before anyone measured it: an earlier draft of this docstring said Whisper's
``no_speech_prob`` and the repetition signature were "what actually distinguish these
cases". Both were then scored over the labelled corpus and both are wrong.
``no_speech_prob`` is emitted on every span of every file with the value 0.0, and the
repetition drop ratio ranks backwards just as energy does. The signal that works is
distinct word 4-grams over the transcript; see ``pipeline.transcript_gate``.
"""
from __future__ import annotations

import logging
import sqlite3
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

import numpy as np

from ._rowutil import value as _row_value
from .gated_transition import (
    GATED_SOURCE,
    _clear_gate_intent,
    _commit_gate_transition,
    _delete_original_after_commit,
    _new_gate_intent,
    _require_autocommit,
    _require_intent_store,
)
from .quarantine import QuarantineKind, copy_audio


log = logging.getLogger(__name__)

DEFAULT_RMS_THRESHOLD = 600.0  # was 900; see the module docstring for the measurements
DEFAULT_WINDOW_SECONDS = 30.0


@dataclass(frozen=True)
class RmsDecision:
    """Pure RMS result and its inclusive gate decision."""

    rms_score: float
    threshold: float
    gated: bool


@dataclass(frozen=True)
class GateResult:
    """Outcome of applying, or scope-skipping, the segment gate."""

    segment_id: int
    source: str
    applied: bool
    gated: bool
    rms_score: Optional[float]
    threshold: float
    media_path: Optional[Path]


def _validate_scoring(sample_rate: int, window_seconds: float) -> int:
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate}")
    if window_seconds <= 0:
        raise ValueError(f"window_seconds must be positive, got {window_seconds}")
    frames = int(round(sample_rate * window_seconds))
    if frames <= 0:
        raise ValueError("window is shorter than one sample")
    return frames


def _rms(samples: np.ndarray) -> float:
    if samples.size == 0:
        return 0.0
    work = np.asarray(samples, dtype=np.float64)
    if not np.all(np.isfinite(work)):
        raise ValueError("samples must be finite")
    return float(np.sqrt(np.dot(work, work) / work.size))


def max_windowed_rms(
    samples,
    sample_rate: int,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
) -> float:
    """Return the maximum RMS over fixed consecutive windows.

    ``samples`` are amplitude values in the PCM16 scale. Conversion to float64 is
    performed one window at a time so long offline segments do not require a
    second full-size audio allocation.
    """
    window_frames = _validate_scoring(sample_rate, window_seconds)
    arr = np.asarray(samples)
    if arr.ndim != 1:
        raise ValueError(f"expected 1-D mono samples, got ndim={arr.ndim}")
    if arr.size == 0:
        return 0.0

    maximum = 0.0
    for start in range(0, int(arr.size), window_frames):
        maximum = max(maximum, _rms(arr[start : start + window_frames]))
    return maximum


def decide_rms(
    rms_score: float, threshold: float = DEFAULT_RMS_THRESHOLD
) -> RmsDecision:
    """Gate exactly when no window exceeds the threshold."""
    if not np.isfinite(rms_score) or rms_score < 0:
        raise ValueError(f"rms_score must be finite and non-negative, got {rms_score}")
    if not np.isfinite(threshold) or threshold < 0:
        raise ValueError(f"threshold must be finite and non-negative, got {threshold}")
    score = float(rms_score)
    ruled_threshold = float(threshold)
    return RmsDecision(score, ruled_threshold, score <= ruled_threshold)


def score_wav(
    wav_path: Union[str, Path],
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
) -> float:
    """Stream-score a mono PCM16 WAV without loading the whole file."""
    path = Path(wav_path).expanduser()
    with wave.open(str(path), "rb") as wav:
        sample_rate = wav.getframerate()
        channels = wav.getnchannels()
        sample_width = wav.getsampwidth()
        compression = wav.getcomptype()
        if channels != 1 or sample_width != 2 or compression != "NONE":
            raise ValueError(
                f"{path}: RMS gate needs mono PCM16 WAV, got "
                f"{channels} ch / {sample_width * 8} bit / {compression}"
            )
        window_frames = _validate_scoring(sample_rate, window_seconds)
        maximum = 0.0
        while True:
            raw = wav.readframes(window_frames)
            if not raw:
                break
            samples = np.frombuffer(raw, dtype="<i2")
            maximum = max(maximum, _rms(samples))
        return maximum


def _ruled_threshold(threshold: float) -> float:
    """Validate and normalise the ruled threshold on its own.

    Previously this was obtained as ``decide_rms(0.0, threshold).threshold``, which
    ran a whole gate decision against a dummy score purely for its validation side
    effect. Naming the intent keeps the scope-skip path (which has no score to decide
    on) honest."""
    if not np.isfinite(threshold) or threshold < 0:
        raise ValueError(f"threshold must be finite and non-negative, got {threshold}")
    return float(threshold)


def _write_gate_row(
    conn: sqlite3.Connection,
    segment_id: int,
    decision: "RmsDecision",
) -> None:
    """Persist kept-audio audit values under the offline captured CAS guard."""
    cur = conn.execute(
        "UPDATE segments SET rms_score=?, threshold=? "
        "WHERE id=? AND status='captured' AND source='omi_offline'",
        (decision.rms_score, decision.threshold, segment_id),
    )
    if cur.rowcount != 1:
        raise RuntimeError(f"segment {segment_id} changed while RMS gate was applied")


def _require_threshold_column(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(segments)")}
    if "threshold" not in columns:
        raise RuntimeError(
            "segments.threshold is required by the RMS audit contract; "
            "refusing to gate without retaining the ruled threshold"
        )


def record_energy_diagnostic(
    conn: sqlite3.Connection,
    segment_id: int,
    wav_path: Union[str, Path],
    *,
    threshold: Optional[float] = None,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
) -> "RmsDecision":
    """Measure max-windowed RMS and record it on the row. DECIDES NOTHING.

    This is what remains of the energy gate after FR-9's 2026-08-31 amendment. The
    measurement is still worth taking -- plan task 31's calibration wants it, and the
    row keeps rms_score/threshold exactly as before, so the tuning data keeps
    accumulating -- but it no longer withholds anything. On this project's own corpus the
    metric ranks the recordings BACKWARDS: the clearest junk file scores 839 against three
    real conversations at 638, 743 and 791, so no threshold can separate them and the
    constant was retired rather than retuned. The junk verdict now comes from the
    transcript (``pipeline.transcript_gate``), after ASR.

    ``threshold`` is recorded alongside the score purely so a later calibration can see
    what the retired gate WOULD have done; nothing reads it to make a decision.
    """
    decision = decide_rms(
        score_wav(wav_path, window_seconds),
        _ruled_threshold(threshold if threshold is not None else DEFAULT_RMS_THRESHOLD),
    )
    _write_gate_row(conn, segment_id, decision)
    return decision


def quarantine_segment(
    conn: sqlite3.Connection,
    segment_id: int,
    recoverable: Path,
    app_support_root: Union[str, Path],
    *,
    vault_root: Optional[Union[str, Path]] = None,
    withheld_reason: str,
    rms_score: Optional[float] = None,
    threshold: Optional[float] = None,
    source_status: str = "captured",
    now=None,
) -> Path:
    """Move one segment's audio into the gated quarantine, crash-safely.

    Lifted out of ``gate_segment`` unchanged when the FR-9 gate moved after
    transcription, because BOTH gates need exactly this and neither should own a second
    copy of it. The four steps and their order are the crash-safety contract: copy with
    evidence, commit the intent and the row transition in ONE transaction, only then
    delete the original, and only then clear the intent. A crash anywhere replays.

    ``source_status`` is the segment status the transition moves FROM: ``captured`` for a
    pre-ASR gate (FR-57 ambient), ``transcribing`` for the post-ASR FR-9 transcript gate,
    which holds the claim while it judges. The guarded UPDATE uses it, so a segment that
    moved on under a concurrent writer is left alone rather than overwritten.
    """
    copied = copy_audio(
        recoverable,
        app_support_root,
        QuarantineKind.GATED,
        vault_root=vault_root,
        now=now,
    )
    intent = _new_gate_intent(
        segment_id,
        copied,
        withheld_reason=withheld_reason,
        source_status=source_status,
        rms_score=rms_score,
        threshold=threshold,
    )
    _commit_gate_transition(conn, intent)
    _delete_original_after_commit(intent, app_support_root, vault_root=vault_root)
    _clear_gate_intent(conn, intent)
    return copied.path


def gate_segment(
    conn: sqlite3.Connection,
    segment_id: int,
    wav_path: Union[str, Path],
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
    audio_path: Optional[Union[str, Path]] = None,
    threshold: float = DEFAULT_RMS_THRESHOLD,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
    now=None,
) -> GateResult:
    """Score and possibly quarantine one captured offline segment.

    ``wav_path`` is the canonical decoded WAV used only for scoring. ``audio_path``
    is the recoverable source audio to quarantine and defaults to the segment's
    ``media_path``. Supplying it separately lets an ``omiopus`` source be scored
    through its staged WAV while retaining the original container.

    Both ``rms_score`` and ``threshold`` are written for every eligible segment,
    whether it is gated or kept. A gated transition commits a durable intent with
    the guarded row update before the original audio is removed.
    """
    row = conn.execute(
        "SELECT id, source, status, media_path FROM segments WHERE id=?",
        (segment_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"no segment id={segment_id!r}")

    source = str(_row_value(row, "source", 1))
    status = str(_row_value(row, "status", 2))
    row_media = _row_value(row, "media_path", 3)
    ruled_threshold = _ruled_threshold(threshold)

    if source != GATED_SOURCE:
        log.info(
            "rms gate segment_id=%d source=%s applied=false decision=never_gate",
            segment_id,
            source,
        )
        return GateResult(
            segment_id=segment_id,
            source=source,
            applied=False,
            gated=False,
            rms_score=None,
            threshold=ruled_threshold,
            media_path=Path(row_media) if row_media else None,
        )

    if status != "captured":
        raise ValueError(
            f"RMS gate requires captured omi_offline segment, got status={status!r}"
        )

    _require_threshold_column(conn)
    _require_intent_store(conn)
    _require_autocommit(conn, "junk gate")
    decision = decide_rms(score_wav(wav_path, window_seconds), ruled_threshold)
    log.info(
        "rms gate segment_id=%d source=%s rms_score=%.6f threshold=%.6f "
        "window_seconds=%.3f decision=%s",
        segment_id,
        source,
        decision.rms_score,
        decision.threshold,
        window_seconds,
        "gated" if decision.gated else "kept",
    )

    if not decision.gated:
        _write_gate_row(conn, segment_id, decision)
        return GateResult(
            segment_id=segment_id,
            source=source,
            applied=True,
            gated=False,
            rms_score=decision.rms_score,
            threshold=decision.threshold,
            media_path=Path(row_media) if row_media else None,
        )

    quarantined_path = quarantine_segment(
        conn,
        segment_id,
        Path(audio_path if audio_path is not None else row_media or wav_path),
        app_support_root,
        vault_root=vault_root,
        withheld_reason=(
            f"low audio energy: max windowed RMS {decision.rms_score:.0f} "
            f"at or below {decision.threshold:.0f}"
        ),
        rms_score=decision.rms_score,
        threshold=decision.threshold,
        now=now,
    )

    return GateResult(
        segment_id=segment_id,
        source=source,
        applied=True,
        gated=True,
        rms_score=decision.rms_score,
        threshold=decision.threshold,
        media_path=quarantined_path,
    )
