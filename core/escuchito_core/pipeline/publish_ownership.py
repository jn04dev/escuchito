"""Transcript destination ownership and filename collision policy.

Extracted from ``pipeline/publish.py`` by responsibility so destination classification
and collision-free naming live in a focused module while ``publish.py`` re-exports
every public name for backward compatibility.
"""
from __future__ import annotations

import enum
import hashlib
import itertools
import os
from pathlib import Path
from typing import Optional

from .publish_intent import file_matches_digest


def reuses_recorded_path(existing_path: Optional[str], out_dir: Path) -> bool:
    """True when a session's recorded transcript path is still under ``out_dir``.

    Necessary but not sufficient for overwrite: proves directory identity only;
    per-file authorship lives in ``classify_recorded_path``.
    """
    try:
        if not existing_path:
            return False
        prior_parent = Path(existing_path).expanduser().parent
        return prior_parent.samefile(Path(out_dir).expanduser())
    except (OSError, RuntimeError):
        return False


class Ownership(enum.Enum):
    """What the session's recorded transcript path currently holds."""

    OWN_OVERWRITE = "own_overwrite"
    OWN_VACANT = "own_vacant"
    NOT_OWNED = "not_owned"


def content_digest(content: str) -> str:
    """The recorded ownership evidence for published transcript bytes (UTF-8 SHA-256)."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def classify_recorded_path(
    existing_path: Optional[str],
    recorded_sha256: Optional[str],
    out_dir: Path,
) -> Ownership:
    """Decide whether publication may overwrite the session's recorded path."""
    if not existing_path or not reuses_recorded_path(existing_path, out_dir):
        return Ownership.NOT_OWNED
    recorded = Path(str(existing_path)).expanduser()
    try:
        occupied = os.path.lexists(recorded)
    except OSError:
        return Ownership.NOT_OWNED
    if not occupied:
        return Ownership.OWN_VACANT
    if recorded_sha256 and file_matches_digest(recorded, str(recorded_sha256)):
        return Ownership.OWN_OVERWRITE
    return Ownership.NOT_OWNED


def transcript_filename(
    started_at: str,
    existing_path: Optional[str],
    title: Optional[str],
    out_dir: Path,
    taken: set,
    *,
    ownership: Ownership,
) -> str:
    """``YYYY-MM-DD HHMM - <title>.md`` (SAT-G1); seconds added only on collision."""
    from . import titling

    if ownership in (Ownership.OWN_OVERWRITE, Ownership.OWN_VACANT):
        return Path(str(existing_path)).name

    def _free(name: str) -> bool:
        return (
            str(out_dir / name) not in taken
            and not os.path.lexists(out_dir / name)
        )

    candidate = titling.transcript_filename(started_at, title)
    if _free(candidate):
        return candidate
    candidate = titling.transcript_filename(started_at, title, seconds=True)
    if _free(candidate):
        return candidate
    stem = Path(candidate).stem
    for n in itertools.count(2):
        numbered = f"{stem} ({n}).md"
        if _free(numbered):
            return numbered
