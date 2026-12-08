#!/usr/bin/env python3
"""Voice matching on the kept audio format (HE-AAC 32 kbps, decoded) against the WAV originals.

Usage: spk_kept_score.py RESULTS_DIR

Reads RESULTS_DIR/voiceprints/{field-B,memo-1}.json (WAV), RESULTS_DIR/kept-voiceprints/
{field-B,memo-1}-kept.json (same sample times, kept format) and identities.json. Writes
RESULTS_DIR/kept_scores.json and prints a markdown summary. For the models titanet and 3ds:
1. shift: similarity between the WAV and kept voiceprint of the very same sample;
2. cross-recording pairs (field-B against memo-1) in three pairings: WAV-WAV, kept-kept,
   WAV-kept (both directions pooled): same-person pairs are the owner and speaker-2,
   different-person pairs are every other pairing of people; score spread, equal-error
   threshold, and the false accepts / false rejects at the threshold proposed on WAV;
3. the same inside field-B (the scale the clustering and piece linking work on);
4. the suggestion trial between the two recordings: enrol from one 60 s sample per person
   in one recording and format, test each person of the other recording in the other format.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

from spk_score import eer, pct  # noqa: E402

MODELS = ("tit", "3ds")
WAV_PROPOSED = {"tit": 0.401, "3ds": 0.457}  # cross-recording 60 s, 1% false accepts, on WAV
RECS = ("field-B", "memo-1")


def load(res):
    with open(os.path.join(res, "identities.json")) as f:
        roles = json.load(f)["roles"]
    out = {}
    for rec in RECS:
        for fmt, path in (("wav", f"voiceprints/{rec}.json"), ("kept", f"kept-voiceprints/{rec}-kept.json")):
            with open(os.path.join(res, path)) as f:
                d = json.load(f)
            for spk, e in d["speakers"].items():
                person = roles[rec].get(spk, "unresolved")
                if person in ("unresolved", "other voice"):
                    continue
                for s in e["samples"]:
                    key = (rec, spk, s["len"], s["start"], s["end"])
                    out.setdefault(key, {"rec": rec, "person": person, "len": s["len"]})[fmt] = \
                        {m: np.array(s["vec"][m], np.float32) for m in MODELS if m in s["vec"]}
    return {k: v for k, v in out.items() if "wav" in v and "kept" in v}


def pairs(samples, model, length, fa, fb, scope):
    same, diff = [], []
    S = [s for s in samples.values() if s["len"] == length]
    for i, a in enumerate(S):
        for j, b in enumerate(S):
            if scope == "cross" and not (a["rec"] == "field-B" and b["rec"] == "memo-1"):
                continue
            if scope == "inside" and not (a["rec"] == b["rec"] == "field-B" and i < j):
                continue
            v = float(a[fa][model] @ b[fb][model])
            (same if a["person"] == b["person"] else diff).append(v)
    return np.array(same), np.array(diff)


def summary(same, diff, th):
    e, t = eer(same, diff)
    return {"same": pct(same), "different": pct(diff), "eer": e, "eer_threshold": t,
            "false_accept_at_wav_threshold": round(float(np.mean(diff >= th)), 4) if len(diff) else None,
            "false_reject_at_wav_threshold": round(float(np.mean(same < th)), 4) if len(same) else None}


def trial(samples, model, th, enrol_rec, enrol_fmt, test_fmt):
    first = {}
    for k in sorted(samples):
        s = samples[k]
        if s["len"] == 60:
            first.setdefault((s["rec"], s["person"]), s)
    test_rec = [r for r in RECS if r != enrol_rec][0]
    library = {p: s[enrol_fmt][model] for (r, p), s in first.items() if r == enrol_rec}
    rows = []
    for (r, p), s in first.items():
        if r != test_rec:
            continue
        sc = sorted(((float(s[test_fmt][model] @ e), q) for q, e in library.items()), reverse=True)
        best, who = sc[0]
        margin = best - sc[1][0] if len(sc) > 1 else None
        if best >= th:
            outcome = "right" if who == p else "wrong"
        else:
            outcome = "missed" if p in library else "correctly absent"
        rows.append({"enrol": f"{enrol_rec}/{enrol_fmt}", "test": f"{test_rec}/{test_fmt}", "person": p,
                     "best": who, "score": round(best, 3),
                     "margin": None if margin is None else round(margin, 3), "outcome": outcome})
    return rows


def main():
    res = sys.argv[1]
    samples = load(res)
    out = {"n_paired_samples": len(samples), "per_model": {}}
    md = []
    for m in MODELS:
        mo = {"shift": {}, "cross": {}, "inside_field_B": {}, "trial": []}
        for L in (5, 15, 30, 60):
            S = [s for s in samples.values() if s["len"] == L]
            mo["shift"][str(L)] = pct(np.array([float(s["wav"][m] @ s["kept"][m]) for s in S]))
            for name, fa, fb in (("wav-wav", "wav", "wav"), ("kept-kept", "kept", "kept"), ("wav-kept", None, None)):
                for scope, key in (("cross", "cross"), ("inside", "inside_field_B")):
                    if fa:
                        same, diff = pairs(samples, m, L, fa, fb, scope)
                    else:
                        s1, d1 = pairs(samples, m, L, "wav", "kept", scope)
                        s2, d2 = pairs(samples, m, L, "kept", "wav", scope)
                        same, diff = np.concatenate([s1, s2]), np.concatenate([d1, d2])
                    mo[key].setdefault(name, {})[str(L)] = summary(same, diff, WAV_PROPOSED[m])
        for enrol_rec in RECS:
            for ef, tf in (("wav", "wav"), ("kept", "kept"), ("wav", "kept"), ("kept", "wav")):
                mo["trial"] += trial(samples, m, WAV_PROPOSED[m], enrol_rec, ef, tf)
        out["per_model"][m] = mo
        md.append(f"\n{m}: same-sample WAV vs kept similarity (p5/median/p95): " + "; ".join(
            f"{L} s {v['p5']}/{v['median']}/{v['p95']}" for L, v in mo["shift"].items()))
        for key in ("cross", "inside_field_B"):
            md.append(f"\n| {m} {key} | sample s | same p5/median/p95 | different p5/median/p95 | EER (threshold) | FA / FR at WAV threshold {WAV_PROPOSED[m]} |")
            md.append("|---|---|---|---|---|---|")
            for name, per in mo[key].items():
                for L, v in per.items():
                    sa, di = v["same"], v["different"]
                    md.append(f"| {name} | {L} | {sa['p5']}/{sa['median']}/{sa['p95']} (n {sa['n']}) | "
                              f"{di['p5']}/{di['median']}/{di['p95']} (n {di['n']}) | {100 * v['eer']:.1f}% ({v['eer_threshold']}) | "
                              f"{100 * v['false_accept_at_wav_threshold']:.1f}% / {100 * v['false_reject_at_wav_threshold']:.1f}% |")
        tally = {}
        for r in mo["trial"]:
            k = (r["enrol"].split("/")[1], r["test"].split("/")[1])
            tally.setdefault(k, {}).setdefault(r["outcome"], 0)
            tally[k][r["outcome"]] += 1
        mo["trial_tally"] = {f"{a}->{b}": v for (a, b), v in tally.items()}
        md.append(f"\n{m} suggestion trial at {WAV_PROPOSED[m]} (enrol format -> test format): " + "; ".join(
            f"{k}: {v}" for k, v in mo["trial_tally"].items()))
        md.append(f"{m} owner/speaker-2 scores and margins: " + "; ".join(
            f"{r['enrol']}->{r['test']} {r['person']}: {r['score']} (+{r['margin']})" for r in mo["trial"]
            if r["person"] in ("owner", "speaker-2")))
    with open(os.path.join(res, "kept_scores.json"), "w") as f:
        json.dump(out, f, indent=1)
    print("\n".join(md))


if __name__ == "__main__":
    main()
