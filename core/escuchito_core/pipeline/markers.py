"""Live device-marker placement and persistence (plan task 25).

A marker has two clocks with deliberately different jobs:

* ``audio_offset_s`` is cumulative decoded-audio duration within one segment. It
  places the marker in the published transcript.
* ``mono_offset_s`` is elapsed monotonic time since that segment started. It is
  diagnostic only and must never be used for placement.

``SegmentAudioClock`` is per-segment. The live decoder advances it only for
samples that actually enter the decoded audio stream, so packet loss and failed
decodes do not create fictional audio. ``record_tap`` accepts the actionable
``Tap`` emitted by device_control and writes only a single tap. The insert is one
atomic ``INSERT ... SELECT`` whose predicate rechecks the frozen live-state
boundary: the clock's exact segment must still be recording in a capturing live
session. Muted, idle, stale, ingest, and offline clocks therefore insert nothing.

The return value is the inserted marker id, or ``None`` when no marker was
recorded. Device wiring can use that result as the haptic acknowledgement gate.
"""
from __future__ import annotations

import math
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from ..capture.device_control.buttons import Tap
from ._timeutil import iso as _iso


@dataclass(frozen=True)
class MarkerPlacement:
    """The two within-segment offsets captured at one tap instant."""

    audio_offset_s: float
    mono_offset_s: float


def place_on_audio_clock(
    decoded_samples: int,
    sample_rate: int,
    segment_started_mono: float,
    tap_mono: float,
) -> MarkerPlacement:
    """Calculate marker offsets without touching the database.

    ``decoded_samples / sample_rate`` is the placement basis. The monotonic
    subtraction is retained only for diagnostics. Keeping this math pure makes
    the packet-loss rule testable independently from SQLite.
    """
    if isinstance(decoded_samples, bool) or not isinstance(decoded_samples, int):
        raise TypeError("decoded_samples must be an integer")
    if decoded_samples < 0:
        raise ValueError("decoded_samples must be non-negative")
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int):
        raise TypeError("sample_rate must be an integer")
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")

    started = float(segment_started_mono)
    tapped = float(tap_mono)
    if not math.isfinite(started) or not math.isfinite(tapped):
        raise ValueError("monotonic timestamps must be finite")
    mono_offset = tapped - started
    if mono_offset < 0:
        raise ValueError("tap_mono precedes the segment start")

    return MarkerPlacement(
        audio_offset_s=decoded_samples / sample_rate,
        mono_offset_s=mono_offset,
    )


class SegmentAudioClock:
    """Thread-safe decoded-sample clock for exactly one live segment.

    Construct a fresh instance at every segment start or rotation. Segment and
    session ids never change, which prevents a stale pre-rotation clock from
    silently placing a tap in its successor.
    """

    def __init__(
        self,
        session_id: int,
        segment_id: int,
        sample_rate: int,
        segment_started_mono: float,
    ) -> None:
        if isinstance(session_id, bool) or not isinstance(session_id, int) or session_id <= 0:
            raise ValueError("session_id must be a positive integer")
        if isinstance(segment_id, bool) or not isinstance(segment_id, int) or segment_id <= 0:
            raise ValueError("segment_id must be a positive integer")
        # Validate the rate and monotonic origin through the same pure seam used
        # for every later snapshot.
        place_on_audio_clock(0, sample_rate, segment_started_mono, segment_started_mono)

        self.session_id = session_id
        self.segment_id = segment_id
        self.sample_rate = sample_rate
        self.segment_started_mono = float(segment_started_mono)
        self._decoded_samples = 0
        self._lock = threading.Lock()

    @property
    def decoded_samples(self) -> int:
        with self._lock:
            return self._decoded_samples

    @property
    def audio_offset_s(self) -> float:
        with self._lock:
            return self._decoded_samples / self.sample_rate

    def advance_samples(self, decoded_samples: int) -> float:
        """Advance by successfully decoded samples and return total audio seconds."""
        if isinstance(decoded_samples, bool) or not isinstance(decoded_samples, int):
            raise TypeError("decoded_samples must be an integer")
        if decoded_samples < 0:
            raise ValueError("decoded_samples must be non-negative")
        with self._lock:
            self._decoded_samples += decoded_samples
            return self._decoded_samples / self.sample_rate

    def advance_pcm(
        self,
        pcm: bytes,
        *,
        channels: int = 1,
        sample_width_bytes: int = 2,
    ) -> float:
        """Advance from an interleaved PCM block returned by a live decoder.

        One decoded sample means one sample frame across all channels. A partial
        frame is rejected because rounding it would corrupt the audio clock.
        """
        if isinstance(channels, bool) or not isinstance(channels, int) or channels <= 0:
            raise ValueError("channels must be a positive integer")
        if (
            isinstance(sample_width_bytes, bool)
            or not isinstance(sample_width_bytes, int)
            or sample_width_bytes <= 0
        ):
            raise ValueError("sample_width_bytes must be a positive integer")
        frame_width = channels * sample_width_bytes
        if len(pcm) % frame_width:
            raise ValueError("PCM byte count is not a whole sample frame")
        return self.advance_samples(len(pcm) // frame_width)

    def placement(self, tap_mono: float) -> MarkerPlacement:
        """Atomically snapshot the sample count and calculate this tap's offsets."""
        with self._lock:
            samples = self._decoded_samples
        return place_on_audio_clock(
            samples,
            self.sample_rate,
            self.segment_started_mono,
            tap_mono,
        )


def _aware_iso(value: datetime, field: str) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return _iso(value)


def record_single_tap(
    conn: sqlite3.Connection,
    audio_clock: SegmentAudioClock,
    *,
    tap_mono: Optional[float] = None,
    wall_clock: Optional[datetime] = None,
    created_at: Optional[datetime] = None,
) -> Optional[int]:
    """Record one already-routed device single tap, if capture is still live.

    The exact clock segment must be the current recording segment of an open,
    capturing, ``kind='live'`` session. Only live audio sources are accepted.
    SQLite evaluates the state gate and insert as one statement, so a concurrent
    stop or rotation cannot pass a stale Python-side check and then insert later.
    """
    tapped_mono = time.monotonic() if tap_mono is None else tap_mono
    tapped_wall = datetime.now().astimezone() if wall_clock is None else wall_clock
    inserted_at = tapped_wall if created_at is None else created_at
    placement = audio_clock.placement(tapped_mono)

    cur = conn.execute(
        "INSERT INTO markers "
        "(session_id, segment_id, wall_clock, audio_offset_s, mono_offset_s, created_at) "
        "SELECT s.id, g.id, ?, ?, ?, ? "
        "FROM sessions AS s JOIN segments AS g ON g.session_id=s.id "
        "WHERE s.id=? AND g.id=? "
        "AND s.kind='live' AND s.status='open' AND s.live_state='capturing' "
        "AND g.status='recording' AND g.source IN ('omi','mic')",
        (
            _aware_iso(tapped_wall, "wall_clock"),
            placement.audio_offset_s,
            placement.mono_offset_s,
            _aware_iso(inserted_at, "created_at"),
            audio_clock.session_id,
            audio_clock.segment_id,
        ),
    )
    if cur.rowcount != 1:
        return None
    return int(cur.lastrowid)


def record_tap(
    conn: sqlite3.Connection,
    tap: Tap,
    audio_clock: SegmentAudioClock,
    *,
    tap_mono: Optional[float] = None,
    wall_clock: Optional[datetime] = None,
    created_at: Optional[datetime] = None,
) -> Optional[int]:
    """Consume an actionable device tap; only ``Tap.SINGLE`` can make a marker."""
    if tap is not Tap.SINGLE:
        return None
    return record_single_tap(
        conn,
        audio_clock,
        tap_mono=tap_mono,
        wall_clock=wall_clock,
        created_at=created_at,
    )
