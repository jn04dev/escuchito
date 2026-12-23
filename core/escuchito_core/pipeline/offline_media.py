"""One-shot decode staging for drained Omi container segments.

``segments.media_path`` names the drained Opus CONTAINER, which no ASR backend reads.
This module decodes it once to a canonical staging WAV and hands that back as the
claim's ``PreparedAudio`` (see ``pipeline.transcribe.PrepareFn``); the row is never
rewritten to point at the derived file, so ``media_path`` stays the source of record
for the FR-38 delete decision.

Lifetime: the WAV belongs to the claim that prepared it. ``worker._prepare_claim``
releases it if preparation RAISES; otherwise it is returned and released by the
claim -- on the transcribed path, the failed path, or a claim whose row was gated
out from under it. The container follows the ordinary FR-38 rule in
``transcribe.py``: deleted after the transcribed commit when retention is off,
retained on ``failed`` for retry (FR-39).
"""
from __future__ import annotations

import logging
import os
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Union

from ..capture.container_pcm import decode_container


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StagedOfflineMedia:
    segment_id: int
    container_path: Path
    wav_path: Path
    duration_s: float

    def delete(self) -> None:
        """Best-effort removal of this derived artefact, never its container."""
        try:
            os.unlink(self.wav_path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("could not delete decoded offline WAV %s: %r", self.wav_path, exc)


DecodeFn = Callable[[Path], tuple[bytes, object]]


def decode_segment(
    conn: sqlite3.Connection,
    segment_id: int,
    staging_dir: Union[str, Path],
    *,
    decode: Optional[DecodeFn] = None,
) -> StagedOfflineMedia:
    """Decode one captured ``omi_offline`` container to one canonical staging WAV."""
    row = conn.execute(
        "SELECT source, status, media_path, COALESCE(duration_s, 0) AS duration_s "
        "FROM segments WHERE id=?",
        (segment_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"no segment id={segment_id!r}")
    if row["source"] != "omi_offline" or row["status"] != "captured":
        raise ValueError(
            "offline decode requires a captured omi_offline segment, got "
            f"source={row['source']!r} status={row['status']!r}"
        )
    if not row["media_path"]:
        raise ValueError(f"offline segment {segment_id} has no container media_path")

    container = Path(row["media_path"]).expanduser().absolute()
    staging = Path(staging_dir).expanduser().absolute()
    wav_path = staging / f"offline-{segment_id}-{uuid.uuid4().hex}.wav"
    decode_fn = decode if decode is not None else decode_container
    pcm, stats = decode_fn(container)
    try:
        # This helper is the sole owner of the 16 kHz / mono / PCM16 WAV header.
        # Import lazily so a worker with no offline work does not pull the mic DSP
        # dependency chain merely by importing its coordinator.
        from ..capture.mic import stage_wav_16k_mono

        stage_wav_16k_mono(pcm, wav_path)
    except BaseException:
        try:
            os.unlink(wav_path)
        except FileNotFoundError:
            pass
        raise
    duration = float(getattr(stats, "duration_s", row["duration_s"]))
    return StagedOfflineMedia(segment_id, container, wav_path, duration)
