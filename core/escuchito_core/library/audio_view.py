"""A recording's kept audio as the reader sees it: ``query.recording_view``'s ``audio`` and
``speakers_reason`` (LIB-4, AUD-2, AUD-3; L09 deferred rows 28 and 29).

``of(segments, extra, speakers_status)`` reads both in one pass over the recording's
segments (``index.session_segments``) and their kept-audio columns (``extra``, by segment
id). The states and the test of a playable file are ``audio_store.states``' own.
"""
from __future__ import annotations

from typing import Optional

from ..audio_store import states as kept_audio


def of(segments, extra, speakers_status) -> tuple:
    """``(audio, speakers_reason)``. Only transcribed segments are kept (LIB-9): a failed
    one has no keep state of its own, so it neither makes a recording ``pending`` or
    ``not_kept`` nor holds a file. A kept file is offered only as a regular file
    (``states.regular_file``), as ``library.audio``."""
    states, files = [], []
    for segment_id, seg in segments:
        if seg.status != "transcribed":
            continue
        row = extra[segment_id]
        states.append(row["kept_audio_state"])
        if row["kept_audio_state"] == kept_audio.KEPT and kept_audio.regular_file(row["kept_audio_path"] or ""):
            files.append({"segment_id": segment_id, "path": row["kept_audio_path"],
                          "format": row["kept_audio_format"], "start_s": seg.base, "duration_s": seg.audio_len()})
    state = next((name for name, test in ((kept_audio.KEPT, bool(files)), ("pending", None in states),
                                          (kept_audio.EXPIRED, kept_audio.EXPIRED in states),
                                          (kept_audio.FAILED, kept_audio.FAILED in states))
                  if test), "never")
    audio = {"state": state, "player": state == kept_audio.KEPT, "files": files}
    return audio, _reason(speakers_status, kept_audio.FAILED in states, state)


def _reason(status, not_kept: bool, state) -> Optional[str]:
    """Why a recording has no speakers: ``no_audio`` (it never had kept audio), none once
    they are ``ready``, else ``not_kept`` (the audio of one of its transcribed parts could
    not be kept, AUD-2), ``no_audio`` (its audio state is ``never``, SPK-13; L10 deferred
    row 4) or ``expired`` (its audio expired before it was labelled)."""
    if status == "no_audio":
        return "no_audio"
    if status == "ready":
        return None
    if not_kept:
        return "not_kept"
    return "no_audio" if state == "never" else "expired" if state == kept_audio.EXPIRED else None
