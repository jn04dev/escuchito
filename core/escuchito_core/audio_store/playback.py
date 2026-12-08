"""A recording's kept files as one timeline (AUD-3, the core half of ``library.audio``).

The reader plays a recording's segment files in order, on the session clock its
transcript lines use. That clock is the published transcript's own: the segments
``publish`` projects (``transcribed`` and ``failed``, in ``seq`` order), each starting
at the sum of the audio lengths before it (``transcript_render.rebase``). Both are
frozen and called here unchanged, so a line's time and the player's position cannot
disagree. A segment with no kept file (still to be kept, failed, expired, or kept by
0.2.10, which 1.0.0 never plays, AUD-10) keeps its place on the clock and offers no
file. Only an existing regular file at ``<home>/kept/<segment id>.m4a`` is offered:
the shell's asset scope reaches ``kept/`` and ``clips/`` and nothing else (AUD-4).
"""
from __future__ import annotations

from ..pipeline.publish import _load_segments
from ..pipeline.transcript_render import rebase
from . import states


def recording_audio(conn, paths, session_id: int) -> dict:
    """``{"session_id", "duration_s", "files": [{"segment_id", "path", "start_s",
    "duration_s"}]}``; raises ``ValueError`` for an unknown recording."""
    if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None:
        raise ValueError(f"no recording {session_id}")
    segs = _load_segments(conn, session_id)
    rebase(segs)
    kept = {int(row["seq"]): int(row["id"]) for row in conn.execute(
        f"SELECT id, seq FROM segments WHERE session_id = ? AND {states.playable()}", (session_id,))}
    files = []
    for seg in segs:
        segment_id = kept.get(seg.seq)
        if segment_id is not None and states.has_kept_file(paths, segment_id):
            files.append({"segment_id": segment_id, "path": str(states.kept_file(paths, segment_id)),
                          "start_s": seg.base, "duration_s": seg.audio_len()})
    return {"session_id": session_id, "duration_s": sum(seg.audio_len() for seg in segs),
            "files": files}
