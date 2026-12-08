"""Shared time (de)serialization helpers for the session/segment state machines.

Both sessions.py and segments.py persist timezone-aware datetimes as ISO-8601
text (the frozen schema stores timestamps as TEXT). These two helpers were
previously copied verbatim into both modules; they live here now so the pair
agrees on the exact serialize/parse format by construction, and so there is a
single place to change if the storage format ever moves (it will not for v1: the
schema is frozen).
"""
from __future__ import annotations

from datetime import datetime


def now() -> datetime:
    """A timezone-aware 'now' in the local zone: the injectable wall-clock default.

    The identical ``def _default_now(): return datetime.now().astimezone()`` had been
    copied verbatim into nine pipeline/capture modules; it lives here once now, and each
    of those nine keeps importing it under its existing name (``from ._timeutil import
    now as _default_now``), so every injection seam is unchanged. NOTE: this is not yet
    the single wall clock for the whole package -- a few modules still inline the same
    expression as a ``now=None`` parameter default (e.g. publish, publish_intent,
    markers, heartbeat); those were a different pattern and were left untouched.
    """
    return datetime.now().astimezone()


def iso(now: datetime) -> str:
    return now.isoformat()


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value)
