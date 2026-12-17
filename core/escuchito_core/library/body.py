"""A recording's body for the reader (LIB-4, SPK-4): its rows in the published file's order
and its speakers. ``query.recording_view`` puts them together with the recording's title,
times, day and kept audio (``library.audio_view``); ``library.service`` reads speakers for
passages.

``rows`` follows ``transcript_render.render_body``'s order rules line for line, from the
publisher's own loaders and clock (``index.session_segments``): speech lines, each cut
where the speaker changes (``library.turns``), and the seven non-speech rows. Nothing
stored is rewritten.
"""
from __future__ import annotations

import json
from typing import NamedTuple

from ..pipeline.publish import _load_withheld
from ..pipeline.transcript_render import PAUSE_GAP_S, _fmt_wall, _structural, render_withheld
from ..pipeline._timeutil import parse as _parse
from ..speakers import auto_match
from ..speakers.stale_clips import WITHDRAWN
from ..speakers.voiceprints import MARK as VOICE_MARK
from . import index, turns


class Speakers(NamedTuple):
    listed: list        # the speakers not merged into another, by label
    refs: dict          # every speaker id to its listed speaker (merges followed)
    turns: turns.TurnIndex


def speakers_of(conn, session_ids) -> dict:
    """``{session_id: Speakers}`` for each recording asked for, in two queries."""
    ids = list(dict.fromkeys(session_ids))
    marks = ",".join("?" * len(ids))
    found = conn.execute(   # a clip withdrawn as stale after an edit (L12) is not served
        "SELECT sp.id, sp.session_id, sp.label, sp.person_id, sp.merged_into, sp.talk_s, CASE WHEN w.key IS NULL "
        "THEN sp.clip_path END AS clip_path, CASE WHEN w.key IS NULL THEN sp.clip_at_s END AS clip_at_s, "
        "sp.dismissed, p.name, v.value AS mark FROM speakers sp LEFT JOIN people p ON p.id = sp.person_id "
        "LEFT JOIN meta w ON w.key = ? || sp.id LEFT JOIN meta v ON v.key = ? || sp.id "
        f"WHERE sp.session_id IN ({marks}) ORDER BY sp.session_id, sp.label",
        [WITHDRAWN, VOICE_MARK, *ids]).fetchall()
    final = turns.resolve_merges({r["id"]: r["merged_into"] for r in found})
    ref = {r["id"]: {"id": r["id"], "label": r["label"], "name": r["name"], "person_id": r["person_id"]}
           for r in found}
    out = {sid: Speakers([], {}, []) for sid in ids}
    for r in found:
        out[r["session_id"]].refs[r["id"]] = ref[final[r["id"]]]
        if r["merged_into"] is None:
            out[r["session_id"]].listed.append({**ref[r["id"]], "talk_s": r["talk_s"], "clip": r["clip_path"],
                                                "clip_at_s": r["clip_at_s"], "dismissed": bool(r["dismissed"]),
                                                "auto": auto_match.is_auto(r["mark"], r["person_id"])})
    for sid, speaker, start, end in conn.execute(
            f"SELECT session_id, speaker_id, start_s, end_s FROM speaker_turns WHERE session_id IN ({marks})", ids):
        out[sid].turns.append(turns.Turn(final.get(speaker, speaker), start, end))
    return {sid: Speakers(s.listed, s.refs, turns.TurnIndex(s.turns)) for sid, s in out.items()}


def _words(value, base: float) -> list:
    try:
        return sorted((base + float(w[0]), base + float(w[1]), str(w[2])) for w in json.loads(value or "[]"))
    except (TypeError, ValueError, IndexError):
        return []


def _line_rows(seg_lines, words, refs, index_):
    rows = []
    for line, own in zip(seg_lines, turns.words_for_lines([(l.start_s, l.end_s) for l in seg_lines], words)):
        near = index_.around(line.start_s, line.end_s)
        main = turns.main_speaker(line.start_s, line.end_s, near)
        pieces = [{"segment_id": line.segment_id, "start_s": p.start_s, "end_s": p.end_s, "text": p.text,
                   "speaker": refs.get(p.speaker_id)}
                  for p in turns.split(line.start_s, line.end_s, line.text, own, near)]
        rows.append((line.start_s, 0, {"type": "line", "segment_id": line.segment_id, "start_s": line.start_s,
                                       "end_s": line.end_s, "text": line.text, "speaker": refs.get(main),
                                       "pieces": pieces}))
    return rows


def _withheld_row(item) -> dict:
    return {"type": "quarantined" if item.status == "gated" else "discarded", "text": render_withheld(item),
            "seq": item.seq, "reason": item.reason, "retained": item.retained, "duration_s": item.duration_s}


def rows(conn, session_id, segments, extra, refs, index_) -> list:
    """The published body's rows in its order (``transcript_render.render_body``'s rules)."""
    lines_by_segment: dict = {}
    for line in index.session_lines(conn, session_id, segments):
        lines_by_segment.setdefault(line.segment_id, []).append(line)
    pending = sorted(_load_withheld(conn, session_id), key=lambda w: w.seq)
    out, prev = [], None
    for segment_id, seg in segments:
        while pending and pending[0].seq < seg.seq:
            out.append(_withheld_row(pending.pop(0)))
        if prev is not None:
            if (_parse(seg.started_at) - _parse(prev.ended_at)).total_seconds() > PAUSE_GAP_S:
                out.append({"type": "paused", "text": "[PAUSED]"})
            if seg.source != prev.source:
                out.append({"type": "source", "source": seg.source, "text": f"[SOURCE {seg.source}]"})
        events = []
        if seg.incomplete_reason:
            events.append((seg.base, 0, {"type": "incomplete", "segment_id": segment_id, "at_s": seg.base,
                                         "reason": seg.incomplete_reason,
                                         "text": f"[{_structural(seg.incomplete_reason)}]"}))
        if seg.status == "failed":
            events.append((seg.base, 0, {"type": "failed", "segment_id": segment_id, "at_s": seg.base,
                                         "text": "[TRANSCRIPTION FAILED (audio retained)]"}))
        else:
            words = _words(extra[segment_id]["asr_words"], seg.base)
            events.extend(_line_rows(lines_by_segment.get(segment_id, []), words, refs, index_))
        for m in seg.markers:
            at = seg.base + m.audio_offset_s
            events.append((at, 1, {"type": "marked", "segment_id": segment_id, "at_s": at,
                                   "wall_clock": m.wall_clock, "text": f"[MARKED {_fmt_wall(m.wall_clock)}]"}))
        events.sort(key=lambda e: (e[0], e[1]))
        out.extend(e[2] for e in events)
        prev = seg
    out.extend(_withheld_row(item) for item in pending)
    return out

