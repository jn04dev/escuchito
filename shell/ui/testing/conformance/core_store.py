"""The scratch store of the fake core's conformance sequences (``sequences.json`` ``store``), on
the real core: the fake's people and the recordings the sequences use, as ``core_answers.py``
opens each sequence on them, and a scratch Hugging Face cache holding the core's two obsolete
entries.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "core"))

from escuchito_core import review, storage_service  # noqa: E402
from escuchito_core.library import index  # noqa: E402
from escuchito_core.speakers import constants  # noqa: E402

NOW = "2026-11-20T15:40:00-07:00"


def recordings(ctx, store: dict) -> None:
    """The fake's people and the recordings the sequences use, with the fake's ids, kinds,
    starts and import times (a recording made here, with none, was made at ``NOW``). Each
    person has the fake's count of voiceprints, of the current model, which the core needs to
    show an offer of them (``suggest.shown``). A recording's review record holds its summary's
    state and, in Deleted, says so, as ``transcripts.review`` leaves it (``review.update``). A
    recording's ``turns`` (the fake's lines: speaker, start, end) are its speaker turns, for a
    move. One with ``segments`` (id, status, start, length) and ``lines`` (segment, start, end,
    text, on the recording's clock) has them as its parts and their stored lines, indexed for
    search, so the reader has rows and the list and search have speech to show; one with a
    failed part, or a part cut short, is published partial. A part may carry a fifth item
    (``parts``) for the reader's non-speech rows."""
    conn = ctx.conn()
    try:
        with conn:
            for pid, name, prints in store["people"]:
                conn.execute("INSERT INTO people(id, name, name_key, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                             (pid, name, name.casefold(), NOW, NOW))
                conn.executemany("INSERT INTO voiceprints(person_id, model, vector, created_at) VALUES (?, ?, ?, ?)",
                                 [(pid, constants.VOICEPRINT_MODEL_ID, b"\0" * 16, NOW)] * prints)
            for r in store["recordings"]:
                # The store does not publish, so it stamps `partial` as publish.py:674-677 does:
                # a part failed or stopped early (no withheld part here stopped early).
                partial = any(status == "failed" or (more and more[0].get("incomplete_reason"))
                              for _ident, status, _at, _length, *more in r.get("segments", []))
                conn.execute("INSERT INTO sessions(id, uuid, kind, status, started_at, ended_at, created_at, updated_at, "
                             "speakers_status, partial) VALUES (?, ?, ?, 'published', ?, ?, ?, ?, 'ready', ?)",
                             (r["id"], f"conformance-{r['id']}", r["kind"], r["started_at"], r["started_at"],
                              r["created_at"] or NOW, NOW, int(partial)))
                record = {**({"deleted": True, "deleted_at": NOW} if r["deleted"] else {}),
                          **({"analysis_status": r["summary"]} if r["summary"] else {})}
                if record:
                    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (f"{review.PREFIX}{r['id']}", json.dumps(record)))
                for s in r["speakers"]:
                    conn.execute("INSERT INTO speakers(id, session_id, label, person_id, merged_into, talk_s, dismissed, "
                                 "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (s["id"], r["id"], s["label"], s["person_id"], s["merged_into"], s["talk_s"], s["dismissed"], NOW))
                    if s["suggestion"]:
                        conn.execute("INSERT INTO speaker_suggestions(speaker_id, person_id, score, state, created_at) "
                                     "VALUES (?, ?, ?, 'offered', ?)", (s["id"], s["suggestion"]["person_id"], s["suggestion"]["score"], NOW))
                conn.executemany("INSERT INTO speaker_turns(session_id, speaker_id, start_s, end_s, source) "
                                 "VALUES (?, ?, ?, ?, 'engine')", [(r["id"], *turn) for turn in r.get("turns", [])])
                parts(conn, r)
        index.index_some(conn, len(store["recordings"]), ctx.settings().day_parts)
    finally:
        conn.close()


def parts(conn, r: dict) -> None:
    """The recording's parts, each with its stored lines (start, end, text and language, on the
    part's clock), as the worker leaves a transcribed part. A part's fifth item, when there is
    one, gives what the reader's non-speech rows come from (``library/body.py`` ``rows``): its
    ``source`` (else ``mic``), ``wall_s`` (when it started, in seconds after the recording's
    start, where that is not its place on the session clock: a pause), ``incomplete_reason``,
    ``withheld_reason`` (of a ``gated`` or ``discarded`` part) and ``markers`` (each its
    offset in the part and its wall-clock time)."""
    start = datetime.fromisoformat(r["started_at"])
    for seq, (ident, status, at, length, *more) in enumerate(r.get("segments", [])):
        part = more[0] if more else {}
        wall = start + timedelta(seconds=part.get("wall_s", at))
        lines = [[begin - at, end - at, text, "en"] for segment, begin, end, text in r["lines"] if segment == ident]
        conn.execute("INSERT INTO segments(id, session_id, seq, source, status, started_at, ended_at, duration_s, "
                     "start_reason, asr_language, asr_segments, incomplete_reason, withheld_reason) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'user_start', 'en', ?, ?, ?)",
                     (ident, r["id"], seq, part.get("source", "mic"), status, wall.isoformat(),
                      (wall + timedelta(seconds=length)).isoformat(), length, json.dumps(lines),
                      part.get("incomplete_reason"), part.get("withheld_reason")))
        conn.executemany("INSERT INTO markers(session_id, segment_id, wall_clock, audio_offset_s, created_at) "
                         "VALUES (?, ?, ?, ?, ?)", [(r["id"], ident, wall_clock, offset, NOW)
                                                    for offset, wall_clock in part.get("markers", [])])


def obsolete_cache(root: Path) -> Path:
    """A scratch Hugging Face cache: the core's first obsolete entry a folder holding one
    file, its second a link to a folder outside the cache."""
    cache, outside = root / "hf", root / "elsewhere"
    outside.mkdir()
    first, second = (cache / "models--{}--{}".format(*repo.split("/")) for repo in storage_service.store.obsolete_repos())
    first.mkdir(parents=True)
    (first / "weights.bin").write_bytes(b"\0" * 1000)
    second.symlink_to(outside, target_is_directory=True)
    return cache
