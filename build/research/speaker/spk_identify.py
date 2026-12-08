#!/usr/bin/env python3
"""Work out which speaker label is which person, from voiceprints and the known facts.

Usage: spk_identify.py RESULTS_DIR

Reads RESULTS_DIR/voiceprints/<label>.json (from spk_voiceprints.py) and writes
RESULTS_DIR/identities.json. Facts used (from the brief): the owner is the one person in
every recording; speaker-2 is in field-B and memo-1 (maybe meeting-1); field-A holds the
owner and speaker-1; field-B holds the owner, speaker-2 and speaker-3. A meeting reference
that already carries roles is taken as given.

Method, per voiceprint model, on 30 s samples (cosine similarity of unit vectors):
1. owner: the choice of one main label per recording (main = 60 s or more of solo
   speech) with the highest mean similarity across recordings;
2. speaker-2: the pair (field-B label, memo-1 label), owner excluded, with the highest
   similarity; in meeting-1 a label is speaker-2 only if it beats every other label
   there by the same rule and its similarity is above the cross-recording owner level's
   lower end (5th percentile);
3. speaker-1 / speaker-3: the main label left in field-A / field-B with most solo speech;
4. every other label: compared, sample by sample, with each person in the same
   recording; it is called that person when its median similarity to the person is
   nearer the person's own same-person median than to the different-person median
   in that recording, otherwise "other voice".
The three models vote; the result records each model's answer and the margins.
"""
import itertools
import json
import os
import sys

import numpy as np

MAIN_S = 60.0
LEN = 30


def vecs(entry, model, length=LEN):
    v = [s["vec"][model] for s in entry["samples"] if s["len"] == length]
    return np.array(v, np.float32)


def centroid(entry, model):
    v = vecs(entry, model)
    if not len(v):
        v = vecs(entry, model, 15)
    if not len(v):
        v = vecs(entry, model, 5)
    c = v.mean(axis=0)
    return c / (np.linalg.norm(c) + 1e-12)


def med_sim(a, b, same=False):
    if not len(a) or not len(b):
        return None
    m = a @ b.T
    if same:
        iu = np.triu_indices(len(a), 1)
        m = m[iu]
    return float(np.median(m)) if m.size else None


def resolve(vp, model, given):
    recs = sorted(vp)
    cents = {r: {k: centroid(e, model) for k, e in vp[r]["speakers"].items()} for r in recs}
    mains = {r: [k for k, e in vp[r]["speakers"].items() if e["solo_s"] >= MAIN_S] for r in recs}
    roles = {r: dict(given.get(r, {})) for r in recs}
    notes = {}

    # 1. owner
    fixed = {r: [k for k, v in roles[r].items() if v == "owner"] for r in recs}
    choices = [fixed[r] or mains[r] for r in recs]
    best = None
    for combo in itertools.product(*choices):
        sims = [float(cents[a][x] @ cents[b][y]) for (a, x), (b, y)
                in itertools.combinations(zip(recs, combo), 2)]
        score = float(np.mean(sims))
        if best is None or score > best[0]:
            best = (score, combo, sims)
    ranked = sorted((float(np.mean([float(cents[a][x] @ cents[b][y]) for (a, x), (b, y)
                                     in itertools.combinations(zip(recs, c), 2)])), c)
                    for c in itertools.product(*choices))
    notes["owner_score"] = round(best[0], 3)
    notes["owner_runner_up"] = round(ranked[-2][0], 3) if len(ranked) > 1 else None
    owner_min = min(best[2])
    for r, k in zip(recs, best[1]):
        roles[r][k] = "owner"

    # 2. speaker-2
    if "field-B" in recs and "memo-1" in recs:
        b_opts = [k for k in mains["field-B"] if k not in roles["field-B"]]
        m_opts = [k for k in mains["memo-1"] if k not in roles["memo-1"]]
        pairs = sorted(((float(cents["field-B"][x] @ cents["memo-1"][y]), x, y)
                        for x in b_opts for y in m_opts), reverse=True)
        if pairs:
            s, x, y = pairs[0]
            roles["field-B"][x], roles["memo-1"][y] = "speaker-2", "speaker-2"
            notes["speaker_2_score"] = round(s, 3)
            notes["speaker_2_runner_up"] = round(pairs[1][0], 3) if len(pairs) > 1 else None
            if "meeting-1" in recs and "speaker-2" not in roles["meeting-1"].values():
                pc = (cents["field-B"][x] + cents["memo-1"][y])
                pc /= np.linalg.norm(pc)
                opts = sorted(((float(pc @ cents["meeting-1"][k]), k) for k in mains["meeting-1"]
                               if k not in roles["meeting-1"]), reverse=True)
                notes["speaker_2_in_meeting_best"] = round(opts[0][0], 3) if opts else None
                notes["owner_cross_min"] = round(owner_min, 3)
                if opts and opts[0][0] >= owner_min:
                    roles["meeting-1"][opts[0][1]] = "speaker-2"

    def compare_to_named(r, k):
        """Rule 4: call label k the same person as a named label in recording r, or 'other voice'."""
        sp = vp[r]["speakers"]
        named = {kk: v for kk, v in roles[r].items() if kk in sp and v not in ("other voice",)
                 and not v.startswith("same as")}
        kv = vecs(sp[k], model, 5)
        detail, call, best_gap = {}, "other voice", None
        for nk, person in named.items():
            pv = vecs(sp[nk], model, 5)
            own = med_sim(pv, pv, same=True)
            others = [med_sim(pv, vecs(sp[ok], model, 5)) for ok in named if ok != nk]
            others = [o for o in others if o is not None]
            diff = float(np.median(others)) if others else None
            sim = med_sim(kv, pv)
            detail[person] = {"median_sim": None if sim is None else round(sim, 3),
                              "person_same": None if own is None else round(own, 3),
                              "person_diff": None if diff is None else round(diff, 3)}
            if None not in (sim, own, diff) and abs(sim - own) < abs(sim - diff):
                gap = abs(sim - diff) - abs(sim - own)
                if best_gap is None or gap > best_gap:
                    best_gap, call = gap, person
        return call, detail

    # 3. speaker-1, speaker-3 and meeting voices: the largest remaining main label that does
    #    not sound like someone already named in that recording
    extra = {}
    for r, role in (("field-A", "speaker-1"), ("field-B", "speaker-3")):
        if r in recs:
            for k in sorted((k for k in mains[r] if k not in roles[r]),
                            key=lambda k: -vp[r]["speakers"][k]["solo_s"]):
                call, detail = compare_to_named(r, k)
                if call == "other voice":
                    roles[r][k] = role
                    break
                roles[r][k] = call
                extra[f"{r}:{k}"] = {"call": call, "solo_s": vp[r]["speakers"][k]["solo_s"], "detail": detail}
    if "meeting-1" in recs:
        n = 2 + sum(1 for v in roles["meeting-1"].values() if v.startswith("meeting-"))
        for k in sorted(mains["meeting-1"], key=lambda k: -vp["meeting-1"]["speakers"][k]["solo_s"]):
            if k not in roles["meeting-1"]:
                call, detail = compare_to_named("meeting-1", k)
                if call == "other voice":
                    roles["meeting-1"][k] = f"meeting-{n}"
                    n += 1
                else:
                    roles["meeting-1"][k] = call
                    extra[f"meeting-1:{k}"] = {"call": call, "solo_s": vp["meeting-1"]["speakers"][k]["solo_s"],
                                               "detail": detail}

    # 4. the rest: same person as someone in the recording, or another voice
    for r in recs:
        for k in vp[r]["speakers"]:
            if k in roles[r]:
                continue
            call, detail = compare_to_named(r, k)
            roles[r][k] = call
            extra[f"{r}:{k}"] = {"call": call, "solo_s": vp[r]["speakers"][k]["solo_s"], "detail": detail}
    return roles, notes, extra


def main():
    res = sys.argv[1]
    vdir = os.path.join(res, "voiceprints")
    vp = {}
    for f in sorted(os.listdir(vdir)):
        if f.endswith(".json"):
            with open(os.path.join(vdir, f)) as fh:
                d = json.load(fh)
            vp[d["label"]] = d
    given = {}
    if "meeting-1" in vp and vp["meeting-1"]["source"] == "reference":
        given["meeting-1"] = {k: k for k in vp["meeting-1"]["speakers"]}  # already roles
    out = {"method": __doc__.split("Method", 1)[1].strip(), "per_model": {}, "sources":
           {r: vp[r]["source"] for r in vp}}
    for model in vp[next(iter(vp))]["models"]:
        roles, notes, extra = resolve(vp, model, given)
        out["per_model"][model] = {"roles": roles, "notes": notes, "extra_labels": extra}
    # vote
    final, agree = {}, {}
    for r in vp:
        final[r] = {}
        for k in vp[r]["speakers"]:
            calls = [out["per_model"][m]["roles"][r].get(k, "unresolved") for m in out["per_model"]]
            top = max(set(calls), key=calls.count)
            final[r][k] = top if calls.count(top) >= 2 else "unresolved"
            agree[f"{r}:{k}"] = calls
    out["roles"] = final
    out["model_calls"] = agree
    with open(os.path.join(res, "identities.json"), "w") as f:
        json.dump(out, f, indent=1)
    print(json.dumps({"roles": final, "calls": agree}, indent=1))
    for m, v in out["per_model"].items():
        print(m, v["notes"])


if __name__ == "__main__":
    main()
