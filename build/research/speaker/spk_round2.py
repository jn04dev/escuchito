#!/usr/bin/env python3
"""Round 2 scoring (escuchito #17): a fair person-level tuning of the sherpa-onnx pipeline in
the app's shape (10-minute pieces linked by voiceprint), with a cheap repair after clustering.

Usage: spk_round2.py RESULTS_DIR

Linking with repair, piece by piece:
  A. a piece speaker with under N seconds of speech is folded into the nearest larger speaker
     of the same piece (by voiceprint when both have one, else the one whose turns are
     nearest in time);
  B. piece speakers whose voiceprints are at least L similar are merged (repeatedly, best
     pair first, on summed voiceprints);
  C. each merged group is linked one-to-one to the best earlier global speaker at similarity
     L or more, else it starts a new global speaker.
"Round-1 linking" is C alone at the round-1 threshold (0.46 for 3ds).
Scores are at person level (reference labels merged into the people they were resolved to).
Writes RESULTS_DIR/round2/scores2.json; prints the tables.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

from spk_common import GRID_S, compare, frames, load_reference  # noqa: E402
from spk_score import People, link_accuracy  # noqa: E402

ROUND1_LINK = 0.4596
LINKS = (0.2, 0.3, 0.4, 0.5)
MIN_S = (0, 5, 15, 30)
HEADCOUNT = {"field-A": 2, "field-B": 3, "field-A30": 2, "meeting-1": 4, "synth-1": 7, "field-B-kept": 3}


def unit(v):
    return v / (np.linalg.norm(v) + 1e-12)


def link_repair(d, link, min_s=0, merge=True):
    turns = d["turns"]
    glob, mapping, decisions = [], {}, []
    for i, p in enumerate(d["pieces"]):
        spk = list(p["speakers"])
        dur = {k: 0.0 for k in spk}
        spans = {k: [] for k in spk}
        for s, e, k, _ in turns:
            if k in dur:
                dur[k] += e - s
                spans[k].append((s, e))
        vec = {k: np.array(v["vec"], np.float32) for k, v in p.get("voiceprints", {}).items()}
        owner = {k: k for k in spk}  # piece speaker -> representative
        # A. fold small speakers into the nearest larger one
        big = [k for k in spk if dur[k] >= min_s]
        if min_s and big:
            for k in spk:
                if k in big:
                    continue
                cands = [b for b in big if b in vec] if k in vec else []
                if cands:
                    owner[k] = max(cands, key=lambda b: float(unit(vec[k]) @ unit(vec[b])))
                else:
                    def gap(b):
                        return min(abs(x[0] - y[1]) if x[0] >= y[1] else abs(y[0] - x[1]) if y[0] >= x[1] else 0.0
                                   for x in spans[k] for y in spans[b])
                    owner[k] = min(big, key=gap)
        # groups with summed voiceprints
        groups = {}
        for k in spk:
            r = owner[k]
            groups.setdefault(r, {"members": [], "vec": None})["members"].append(k)
        for r, g in groups.items():
            vs = [vec[m] * max(dur[m], 1e-3) for m in g["members"] if m in vec]
            g["vec"] = unit(np.sum(vs, axis=0)) if vs else None
        # B. merge groups whose voiceprints are close
        if merge:
            while True:
                keys = [r for r, g in groups.items() if g["vec"] is not None]
                best = None
                for a in range(len(keys)):
                    for b in range(a + 1, len(keys)):
                        sim = float(groups[keys[a]]["vec"] @ groups[keys[b]]["vec"])
                        if sim >= link and (best is None or sim > best[0]):
                            best = (sim, keys[a], keys[b])
                if best is None:
                    break
                _, ka, kb = best
                ga, gb = groups[ka], groups.pop(kb)
                wa = sum(dur[m] for m in ga["members"])
                wb = sum(dur[m] for m in gb["members"])
                ga["vec"] = unit(ga["vec"] * wa + gb["vec"] * wb)
                ga["members"] += gb["members"]
        # C. link groups to earlier global speakers
        pairs = sorted(((float(g["vec"] @ unit(G)), r, gi) for r, g in groups.items() if g["vec"] is not None
                        for gi, G in enumerate(glob)), reverse=True)
        used_r, used_g = set(), set()
        for sim, r, gi in pairs:
            if sim < link or r in used_r or gi in used_g:
                continue
            used_r.add(r)
            used_g.add(gi)
            for m in groups[r]["members"]:
                mapping[m] = f"g{gi}"
            decisions.append({"piece": i, "spk": groups[r]["members"][0], "action": "link", "to": f"g{gi}"})
            glob[gi] = glob[gi] + groups[r]["vec"] * sum(dur[m] for m in groups[r]["members"])
        for r, g in groups.items():
            if r in used_r:
                continue
            if g["vec"] is not None:
                glob.append(g["vec"] * sum(dur[m] for m in g["members"]))
                tag = f"g{len(glob) - 1}"
                decisions.append({"piece": i, "spk": g["members"][0], "action": "new", "to": tag})
            else:
                tag = f"u{r}"
                decisions.append({"piece": i, "spk": g["members"][0], "action": "unlinked", "to": tag})
            for m in g["members"]:
                mapping[m] = tag
    return mapping, decisions


def reference(people, label, max_s=None):
    base = "field-A" if label == "field-A30" else label
    ref = load_reference(base)
    if ref is None:
        return None
    ref = people.ref_persons(base, ref)
    if max_s:
        ref = [[s, min(e, max_s), k] for s, e, k in ref if s < max_s]
    return ref


def score(d, ref, mapping, n, headcount):
    linked = [[s, e, mapping[k]] for s, e, k, _ in d["turns"]]
    r = compare(ref, linked, n)
    return {"confusion": r["confusion"], "missed": r["missed"], "extra_min": r["extra_min"],
            "n_hyp": r["n_hyp"], "n_hyp_30s": r["n_hyp_30s"], "headcount": headcount,
            "per_ref_coverage": {k: v["coverage"] for k, v in r["per_ref"].items()}}


def settings():
    yield ("round-1 linking", ROUND1_LINK, 0, False)
    for L in LINKS:
        yield (f"link {L}", L, 0, False)
        for N in MIN_S:
            yield (f"repair L={L} N={N}", L, N, True)


def evaluate(path, label, people):
    with open(path) as f:
        d = json.load(f)
    max_s = d["audio_s"] if label == "field-A30" else None
    ref = reference(people, label, max_s)
    n = frames(d["audio_s"])
    rows = {}
    for name, L, N, merge in settings():
        mapping, decisions = link_repair(d, L, N, merge)
        row = {"link": L, "min_s": N, "merge": merge}
        if ref:
            row.update(score(d, ref, mapping, n, HEADCOUNT.get(label)))
            if label == "meeting-1":  # the platform's big tag holds more than one voice
                part = [x for x in ref if x[2] != "tag-1"]
                row["without_tag_1"] = score(d, part, mapping, n, 3)
        else:
            ks = {}
            for s, e, k, _ in d["turns"]:
                ks[mapping[k]] = ks.get(mapping[k], 0) + e - s
            row.update({"n_hyp": len(ks), "n_hyp_30s": sum(v >= 30 for v in ks.values())})
        rows[name] = row
    meta = {"threshold": d.get("threshold"), "run_s": d["run_s"], "audio_s": d["audio_s"],
            "max_rss_mb": d.get("max_rss_mb"), "piece_speakers": sum(len(p["speakers"]) for p in d["pieces"])}
    return {"meta": meta, "settings": rows}


def best(results, label):
    """Lowest person-level confusion; ties go to speakers (30 s+) nearest the head count."""
    cands = []
    for th, res in results.items():
        for name, r in res["settings"].items():
            if "confusion" in r:
                cands.append((round(r["confusion"], 4), abs(r["n_hyp_30s"] - HEADCOUNT[label]), th, name))
    cands.sort()
    return cands[0]


def main():
    res = sys.argv[1]
    people = People(res)
    raw = os.path.join(res, "round2", "raw")
    out = {"sweeps": {}, "runs": {}}
    for d in sorted(os.listdir(raw)):
        if not d.startswith("S-pya-3ds-t"):
            continue
        th = d.split("-t")[1]
        for f in sorted(os.listdir(os.path.join(raw, d))):
            label = f.split(".p")[0]
            out["sweeps"].setdefault(label, {})[th] = evaluate(os.path.join(raw, d, f), label, people)
    # runs in the app's shape with fixed settings: tuned S-pya-3ds and S-sort, 10-minute pieces
    for cand, folder in (("S-pya-3ds", os.path.join(raw, "S-pya-3ds")), ("S-sort", os.path.join(raw, "S-sort")),
                         ("S-sort", os.path.join(res, "raw", "S-sort"))):
        if not os.path.isdir(folder):
            continue
        for f in sorted(os.listdir(folder)):
            if f.endswith(".p10.json"):
                label = f[:-len(".p10.json")]
                out["runs"].setdefault(cand, {}).setdefault(label, evaluate(os.path.join(folder, f), label, people))
    for label, results in out["sweeps"].items():
        if label in HEADCOUNT and any("confusion" in r for x in results.values() for r in x["settings"].values()):
            out.setdefault("best", {})[label] = best(results, label)
    with open(os.path.join(res, "round2", "scores2.json"), "w") as f:
        json.dump(out, f, indent=1, default=float)
    for label, results in out["sweeps"].items():
        print(f"\n## {label}: best {out.get('best', {}).get(label)}")
        print("| threshold | piece speakers | run s | setting | confusion | missed | speakers (30 s+) / head |")
        print("|---|---|---|---|---|---|---|")
        for th, r in sorted(results.items(), key=lambda kv: float(kv[0])):
            for name, x in r["settings"].items():
                if name in ("round-1 linking", "link 0.3", "repair L=0.3 N=15", "repair L=0.3 N=30",
                            "repair L=0.4 N=15", "repair L=0.4 N=30", "repair L=0.5 N=15", "repair L=0.2 N=30") \
                        or out.get("best", {}).get(label, [None] * 4)[3] == name:
                    print(f"| {th} | {r['meta']['piece_speakers']} | {r['meta']['run_s']:.0f} | {name} | "
                          f"{100 * x.get('confusion', float('nan')):.1f}% | {100 * x.get('missed', float('nan')):.1f}% | "
                          f"{x['n_hyp']} ({x['n_hyp_30s']}) / {HEADCOUNT.get(label)} |")


if __name__ == "__main__":
    main()
