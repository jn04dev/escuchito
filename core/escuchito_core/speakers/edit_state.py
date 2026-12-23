"""A recording's speaker state, as an edit changes it and Undo writes it back (SPK-7, SPK-16).

``snapshot`` copies the state before an edit: the recording's speakers' names, merges,
talk and dismissals, its turns, its speakers' suggestions, the voiceprints taken from
them and kept for them (``heard``) and the voiceprint step's progress marks for them. ``restore`` writes such a copy back (Undo). ``settle`` does what
follows from an edit, from the state before and after it (``edits`` describes the rules).
"""
from __future__ import annotations

from . import auto_match, heard, stale_clips, voiceprints


def snapshot(conn, session_id: int) -> dict:
    ids = [r[0] for r in conn.execute("SELECT id FROM speakers WHERE session_id = ? ORDER BY id", (session_id,))]
    return {
        "speakers": {r["id"]: dict(r) for r in conn.execute(
            "SELECT id, person_id, merged_into, talk_s, dismissed, clip_path, clip_at_s FROM speakers "
            "WHERE session_id = ?",
            (session_id,))},
        "turns": [tuple(r) for r in conn.execute(
            "SELECT id, speaker_id, start_s, end_s, source FROM speaker_turns WHERE session_id = ? ORDER BY id",
            (session_id,))],
        "suggestions": [tuple(r) for r in conn.execute(
            "SELECT g.speaker_id, g.person_id, g.score, g.state, g.created_at FROM speaker_suggestions g "
            "JOIN speakers k ON k.id = g.speaker_id WHERE k.session_id = ? ORDER BY g.speaker_id, g.person_id",
            (session_id,))],
        "marks": voiceprints.marks(conn, ids),
        "withdrawn": stale_clips.withdrawn(conn, ids),
        "prints": voiceprints.taken_rows(conn, ids),
        "heard": heard.rows(conn, session_id),
    }


def restore(conn, session_id: int, snap: dict) -> int:
    """Write ``snap`` back. The voiceprints of the recording are then the ones it had: one
    the worker's step took since goes (the number of these is returned), and as the marks
    are the old ones too, the step takes again whatever is still due."""
    conn.executemany("UPDATE speakers SET person_id = ?, merged_into = ?, talk_s = ?, dismissed = ?, clip_path = ?, "
                     "clip_at_s = ? WHERE id = ?",
                     [(s["person_id"], s["merged_into"], s["talk_s"], s["dismissed"], s["clip_path"], s["clip_at_s"],
                       s["id"]) for s in snap["speakers"].values()])
    conn.execute("DELETE FROM speaker_turns WHERE session_id = ?", (session_id,))
    conn.executemany("INSERT INTO speaker_turns(id, session_id, speaker_id, start_s, end_s, source) "
                     "VALUES (?, ?, ?, ?, ?, ?)", [(t[0], session_id, *t[1:]) for t in snap["turns"]])
    ids = list(snap["speakers"])
    conn.execute(f"DELETE FROM speaker_suggestions WHERE speaker_id IN ({','.join('?' * len(ids))})", ids)
    conn.executemany("INSERT INTO speaker_suggestions(speaker_id, person_id, score, state, created_at) "
                     "VALUES (?, ?, ?, ?, ?)", snap["suggestions"])
    voiceprints.set_marks(conn, ids, snap["marks"])
    stale_clips.set_withdrawn(conn, ids, snap["withdrawn"])
    had = {r["id"] for r in snap["prints"]}
    since = sum(r["id"] not in had for r in voiceprints.taken_rows(conn, ids))
    voiceprints.drop_from(conn, ids)
    voiceprints.restore(conn, snap["prints"])
    heard.restore(conn, snap["heard"])
    return since


def turns_by_speaker(snap: dict) -> dict:
    out: dict = {k: [] for k in snap["speakers"]}
    for _id, speaker_id, s, e, _source in snap["turns"]:
        out[speaker_id].append((s, e))
    return {k: sorted(v) for k, v in out.items()}


def settle(conn, before: dict, after: dict) -> int:
    """What follows from an edit, from the state before and after it: voiceprints of a
    speaker whose name was removed or changed, or that a move took turns from, go (how many
    is returned; ``before`` holds them for Undo); those of speakers merged into another
    become its one voiceprint (``voiceprints.rehome``); the voiceprint kept for a voice
    (``heard``) goes with its turns or its dismissal; a speaker whose turns changed has its talk measured again, and its
    clip withdrawn if the edit made it stale (``stale_clips``; not a merged one's); every
    speaker that changed has its offered suggestions removed and its progress mark cleared;
    an auto-matched name removed or changed makes that pair's suggestion ``rejected``. A
    speaker that takes its name from an auto-matched one merged into it is auto-matched."""
    renamed = [k for k, s in before["speakers"].items()
               if s["person_id"] is not None and after["speakers"][k]["person_id"] != s["person_id"]]
    turns_before, turns_after = turns_by_speaker(before), turns_by_speaker(after)
    moved = [k for k in before["speakers"] if turns_before[k] != turns_after[k]]
    lost = [k for k in moved if k not in renamed and before["speakers"][k]["person_id"] is not None
            and after["speakers"][k]["merged_into"] is None and not set(turns_before[k]) <= set(turns_after[k])]
    for k in moved:
        conn.execute("UPDATE speakers SET talk_s = ? WHERE id = ?", (round(talk(turns_after[k]), 3), k))
    gone = [k for k in moved if k not in before["withdrawn"] and after["speakers"][k]["merged_into"] is None
            and stale_clips.stale(before["speakers"][k]["clip_at_s"], turns_before[k], turns_after[k])]
    stale_clips.set_withdrawn(conn, gone, gone)
    changed = [k for k, s in before["speakers"].items()
               if k in moved or any(s[f] != after["speakers"][k][f] for f in ("person_id", "merged_into", "dismissed"))]
    if changed:
        marks = ",".join("?" * len(changed))
        conn.execute(f"DELETE FROM speaker_suggestions WHERE state = 'offered' AND speaker_id IN ({marks})", changed)
        # An auto-matched speaker that keeps its name and is merged into none stays
        # auto-matched (v1.3): moving a turn is not Keep, so it still feeds no voiceprint.
        still_auto = {k: before["marks"][k] for k in changed
                      if auto_match.is_auto(before["marks"].get(k), before["speakers"][k]["person_id"])
                      and after["speakers"][k]["person_id"] == before["speakers"][k]["person_id"]
                      and after["speakers"][k]["merged_into"] is None}
        merged = {k: s["merged_into"] for k, s in after["speakers"].items()
                  if s["merged_into"] is not None and before["speakers"][k]["merged_into"] is None}
        still_auto.update(_auto_after_merge(conn, before, after, merged, still_auto))
        voiceprints.set_marks(conn, changed, still_auto)
        for into in set(merged.values()):
            voiceprints.rehome(conn, [k for k, r in merged.items() if r == into and k not in renamed], into)
    heard.drop(conn, [*moved, *(k for k, s in after["speakers"].items()
                                if s["dismissed"] and not before["speakers"][k]["dismissed"])])
    # An auto-matched name the user removed or changed is that pair's "Not them" (v1.3):
    # the step never puts it back on the speaker (``auto_match``).
    undone = [k for k in renamed if auto_match.is_auto(before["marks"].get(k), before["speakers"][k]["person_id"])]
    conn.executemany("UPDATE speaker_suggestions SET state = 'rejected' WHERE speaker_id = ? AND person_id = ?",
                     [(k, before["speakers"][k]["person_id"]) for k in undone])
    return voiceprints.drop_from(conn, renamed + lost)


def _auto_after_merge(conn, before: dict, after: dict, merged: dict, still_auto: dict) -> dict:
    """The marks of the speakers others were ``merged`` into, where the merge decides them:
    one with no name of its own that takes an auto-matched name is auto-matched too, so the
    name still feeds no voiceprint until the user keeps it; an auto-matched one that a
    speaker the user named the same is merged into is confirmed by that."""
    marks: dict = {}
    for k, into in merged.items():
        person = before["speakers"][k]["person_id"]
        if person is None or after["speakers"][into]["person_id"] != person:
            continue
        auto = auto_match.is_auto(before["marks"].get(k), person)
        if auto and before["speakers"][into]["person_id"] is None:
            marks[into] = before["marks"][k]
            conn.execute("INSERT INTO speaker_suggestions(speaker_id, person_id, score, state, created_at) "
                         "SELECT ?, person_id, score, state, created_at FROM speaker_suggestions "
                         "WHERE speaker_id = ? AND person_id = ? ON CONFLICT(speaker_id, person_id) "
                         "DO UPDATE SET state = excluded.state, score = excluded.score", (into, k, person))
        elif not auto:
            still_auto.pop(into, None)
    return marks


def talk(turns: list) -> float:
    """Seconds covered by ``turns``, overlaps counted once."""
    total, end = 0.0, None
    for s, e in sorted(turns):
        if end is None or s > end:
            total += e - s
            end = e
        elif e > end:
            total += e - end
            end = e
    return total
