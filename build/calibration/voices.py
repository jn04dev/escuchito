#!/usr/bin/env python3
"""How well the stored voices of one store are told apart, and what naming limits would do.

    python3 build/calibration/voices.py COPY_OF_THE_STORE

The naming limits (``speakers/constants.py``) come from recorded speeches; a real store has its
own people, rooms and microphones. This takes every stored voiceprint in turn as an unknown
voice, twice: against profiles made without its recording (it should be named as its person),
and against those of everybody else (it should not be named). It opens the store read only
and prints counts and person ids, never a name. The voices are the ones the user named, so a
wrong name given in the app counts here as an error of the rule.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core"))
from escuchito_core.speakers import auto_match, constants, profile, suggest  # noqa: E402


def trials(conn, model: str) -> tuple:
    """``(known, strangers)``: ``(person, profile.Match)`` for every voiceprint, with its own
    person's other recordings among the profiles, and with that person left out."""
    by: dict = {}
    for pid, blob, sid, talk in conn.execute(
            "SELECT v.person_id, v.vector, v.source_session_id, k.talk_s FROM voiceprints v "
            "LEFT JOIN speakers k ON k.id = v.source_speaker_id WHERE v.model = ? ORDER BY v.id", (model,)):
        by.setdefault(int(pid), []).append(profile.Stored(np.frombuffer(blob, dtype="<f4"), sid, talk))
    whole = {pid: profile.build(pid, prints) for pid, prints in by.items()}
    known, strangers = [], []
    for pid, prints in by.items():
        others = {k: p for k, p in whole.items() if k != pid and p is not None}
        for one in prints:
            left = [p for p in prints if p is not one and (p.session_id is None or p.session_id != one.session_id)]
            mine = profile.build(pid, left)
            found = profile.match(one.vector, {**others, pid: mine}) if mine is not None else None
            if found is not None:
                known.append((pid, found))
            found = profile.match(one.vector, others)
            if found is not None:
                strangers.append((pid, found))
    return known, strangers


def named(match, growing: float, mature: float) -> bool:
    level = auto_match.maturity(match.sessions)
    return (level != auto_match.NEW and match.score >= (mature if level == auto_match.MATURE else growing)
            and (match.runner_up is None or match.margin >= constants.AUTO_MIN_MARGIN))


def report(known: list, strangers: list) -> str:
    out = [f"{len(known)} known voices, {len(strangers)} strangers"]
    if not known or not strangers:
        return out[0] + ": too few saved voices to measure"
    right = [(pid, m) for pid, m in known if m.person_id == pid]
    out.append(f"right person first: {len(right)} of {len(known)}")
    wrong = [m for pid, m in (*known, *strangers) if m.person_id != pid]
    top = max(wrong, key=lambda m: m.score, default=None)
    if top is not None:
        out.append(f"highest score of a wrong person: {top.score:.3f} (lead {top.margin:.3f}, "
                   f"person {top.person_id}, {auto_match.maturity(top.sessions)} profile)")
    offered = sum(suggest.choose(m) is not None for _pid, m in right)
    false = sum(suggest.choose(m) is not None for m in wrong)
    out.append(f"suggested: {offered} of {len(known)} rightly, {false} of {len(wrong)} wrongly")
    out.append("named by itself (score needed: growing profile, mature profile):")
    now = (constants.AUTO_MIN_SCORE, constants.AUTO_MIN_SCORE_MATURE)
    for growing, mature in dict.fromkeys(((0.88, 0.88), now, (0.88, 0.84), (0.86, 0.84), (0.84, 0.82))):
        ok = sum(named(m, growing, mature) for _pid, m in right)
        bad = sum(named(m, growing, mature) for m in wrong)
        out.append(f"  {growing:.2f}, {mature:.2f}: {ok} rightly, {bad} wrongly"
                   + ("   <- the app's limits" if (growing, mature) == now else ""))
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("store", type=Path, help="a copy of the app's store")
    path = parser.parse_args().store.resolve()
    if not path.is_file():
        parser.error(f"no store at {path}")
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        print(report(*trials(conn, constants.VOICEPRINT_MODEL_ID)))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
