#!/usr/bin/env python3
"""Score the speaker-labelling test (escuchito #17): every measure, numbers only.

Usage: spk_score.py RESULTS_DIR

Reads RESULTS_DIR/raw/<candidate>/<label>[.pN].json, meta/, voiceprints/,
identities.json, synth/, and yesterday's transcripts (results/engine/raw/P-auto and
W-gguf). Writes RESULTS_DIR/scores.json and RESULTS_DIR/tables.md. Holds no names or text.

Conventions
- 100 ms grid. Reference speech = union of reference word spans (meeting: cue spans).
- Label level: reference labels as written. Person level: reference labels replaced by
  the person each was resolved to (identities.json); "other voice" labels stay apart.
- Confusion = reference speech frames the candidate labelled where no active candidate
  speaker maps (one-to-one, most overlap) to an active reference speaker, over all
  reference speech frames the candidate labelled.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

from spk_common import (ENGINE_RAW, GRID_S, RECORDINGS, compare, frames, load_reference,  # noqa: E402
                        merge_spans, solo_spans, to_grid)

WHOLE = ["S-sort", "S-pya-wes", "S-pya-tit", "S-pya-3ds"]
REF_LABELS = ["pilot", "field-B", "field-A", "meeting-1", "field-B-kept"]
ALL_LABELS = ["pilot", "field-B", "field-A", "memo-1", "meeting-1"]
HEADCOUNT = {"field-A": 2, "field-B": 3, "meeting-1": 5, "memo-1": 2}
ORDER = ["field-A", "field-B", "memo-1", "meeting-1"]  # enrolment order for the suggestion trial
SENT_END = re.compile(r"[.?!…]['\")\]]*$")


def jload(path):
    with open(path) as f:
        return json.load(f)


def raw_path(res, cand, label):
    return os.path.join(res, "raw", cand, f"{label}.json")


def hyp_turns(res, cand, label):
    p = raw_path(res, cand, label)
    if not os.path.exists(p):
        return None, None
    d = jload(p)
    return [t[:3] for t in d["turns"]], d


LINKED = {}  # label -> {"<cand> <mode> linked": (turns, audio_s)}, filled in main()


def hyps_for(res, label, linked=True):
    """Every whole-file run of the recording, plus (by default) each piece run with its
    speakers linked across pieces. {name: (turns, audio_s)}."""
    out = {}
    for c in sorted(os.listdir(os.path.join(res, "raw"))):
        t, d = hyp_turns(res, c, label)
        if t is not None and d.get("mode") == "whole":
            out[c] = (t, d["audio_s"])
    if linked:
        out.update(LINKED.get(label, {}))
    return out


def build_linked(res, thresholds):
    for label in ALL_LABELS + ["synth-1", "field-B-kept"]:
        for c in sorted(os.listdir(os.path.join(res, "raw"))):
            for mode in ("p30", "p10"):
                t, d = hyp_turns(res, c, f"{label}.{mode}")
                if t is None:
                    continue
                key = link_key(d)
                if thresholds.get(key) is None:
                    continue
                mapping, _ = link_pieces(d, thresholds[key])
                LINKED.setdefault(label, {})[f"{c} {mode} linked"] = (
                    [[s, e, mapping[k]] for s, e, k in t], d["audio_s"])


def link_key(d):
    model = os.path.basename(d.get("link_model") or "")
    for k, word in (("wes", "wespeaker"), ("tit", "titanet"), ("3ds", "3dspeaker")):
        if word in model:
            return k
    return None


def clean(x):
    """JSON-safe copy (numpy scalars to Python)."""
    if isinstance(x, dict):
        return {str(k): clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if isinstance(x, np.generic):
        return x.item()
    return x


# ------------------------------------------------------------------ identities

class People:
    def __init__(self, res):
        p = os.path.join(res, "identities.json")
        self.roles = jload(p)["roles"] if os.path.exists(p) else {}

    @staticmethod
    def base(label):
        """The recording a label's speakers belong to (pilot is cut from field-B; a kept-format
        copy holds the same people as its original)."""
        label = label.replace("-kept", "")
        return "field-B" if label == "pilot" else label

    def person(self, label, spk):
        rec = self.base(label)
        r = self.roles.get(rec, {}).get(str(spk))
        if r is None or r == "unresolved":
            return f"unresolved:{spk}"
        if r == "other voice":
            return f"other:{rec}:{spk}"
        return r

    def ref_persons(self, label, ref):
        # the synthetic truth and the meeting platform's tags are already people / tags
        if label in ("synth-1", "meeting-1") or not self.roles.get(self.base(label)):
            return ref
        return [[s, e, self.person(label, k)] for s, e, k in ref]


# ------------------------------------------------------------------ measure 1

def measure1(res, people):
    out = {}
    for label in REF_LABELS + ["memo-1"]:
        ref = load_reference(label)
        hyps = hyps_for(res, label)
        if not hyps:
            out[label] = {"skipped": "no runs"}
            continue
        n = frames(max(a for _, a in hyps.values()))
        out[label] = {"candidate_pairs": {}, "speakers": {}}
        for c, (t, _) in hyps.items():
            mins = {}
            for s_, e_, k in t:
                mins[k] = mins.get(k, 0) + e_ - s_
            out[label]["speakers"][c] = {"n_hyp": len(mins), "n_hyp_30s": sum(1 for v in mins.values() if v >= 30)}
        if ref:
            refp = people.ref_persons(label, ref)
            out[label]["vs_reference"] = {c: compare(ref, t, n) for c, (t, _) in hyps.items()}
            out[label]["vs_persons"] = {c: compare(refp, t, n) for c, (t, _) in hyps.items()}
        names = sorted(hyps)
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                out[label]["candidate_pairs"][f"{a} vs {b}"] = compare(hyps[a][0], hyps[b][0], n)
    return out


# ------------------------------------------------------------------ measure 2

def measure2(res):
    out = {"diarize_info": None, "meeting-1": {}, "synth-1": {}}
    p = raw_path(res, "S-sort", "pilot")
    if os.path.exists(p):
        out["diarize_info"] = jload(p).get("diarize_info")
    for c, (t, _) in hyps_for(res, "meeting-1").items():
        mins = {}
        for s, e, k in t:
            mins[k] = mins.get(k, 0) + (e - s) / 60
        out["meeting-1"][c] = {"n_hyp": len(mins), "n_hyp_30s": sum(1 for v in mins.values() if v >= 0.5),
                               "minutes_sorted": sorted((round(v, 2) for v in mins.values()), reverse=True)}
    truth = load_reference("synth-1")
    if truth:
        meta = jload(os.path.join(res, "synth", "synth-1.json"))
        out["synth-1"]["build"] = {k: meta[k] for k in ("people", "n_people", "audio_s", "seed")}
        n = frames(meta["audio_s"] + 1)
        for c, (t, _) in hyps_for(res, "synth-1").items():
            out["synth-1"][c] = compare(truth, t, n)
    return out


# ------------------------------------------------------------------ measure 3

def person_stretches(refp):
    by = {}
    for s, e, k in refp:
        by.setdefault(k, []).append([s, e])
    merged = [[s, e, k] for k, v in by.items() for s, e in merge_spans(v, 1.0)]
    return solo_spans(merged, 1.0)


def stability(refp, hyp, n, dur_s):
    H = to_grid(hyp, n)
    keys = sorted(H)
    out = {}
    for person, spans in person_stretches(refp).items():
        if person.startswith(("other:", "unresolved:")):
            continue
        labels, times = [], []
        for s, e in spans:
            a, b = int(round(s / GRID_S)), int(round(e / GRID_S))
            counts = [int(H[k][a:b].sum()) for k in keys]
            if not counts or max(counts) == 0:
                continue
            labels.append(keys[int(np.argmax(counts))])
            times.append(s)
        switches = [times[i] for i in range(1, len(labels)) if labels[i] != labels[i - 1]]
        bins = np.zeros(int(np.ceil(dur_s / 600)), int)
        for t in switches:
            bins[min(int(t // 600), len(bins) - 1)] += 1
        top = max(set(labels), key=labels.count) if labels else None
        out[person] = {"stretches": len(labels), "switches": len(switches),
                       "switches_per_hour": round(len(switches) / (dur_s / 3600), 1),
                       "top_label_share": round(labels.count(top) / len(labels), 3) if labels else None,
                       "switches_per_10min": bins.tolist()}
    return out


# ------------------------------------------------------------------ measure 4

def link_pieces(d, threshold):
    """The app's likely design: piece by piece, link each piece speaker to the best earlier
    global speaker by voiceprint (one to one within a piece, greedy by similarity) when
    the similarity reaches the threshold, else start a new global speaker."""
    glob, mapping, decisions = [], {}, []
    for i, p in enumerate(d["pieces"]):
        vps = p.get("voiceprints", {})
        spk_vec = {k: np.array(v["vec"], np.float32) for k, v in vps.items()}
        pairs = []
        for k, v in spk_vec.items():
            for gi, g in enumerate(glob):
                pairs.append((float(v @ (g / np.linalg.norm(g))), k, gi))
        pairs.sort(reverse=True)
        used_k, used_g = set(), set()
        for sim, k, gi in pairs:
            if sim < threshold or k in used_k or gi in used_g:
                continue
            mapping[k] = f"g{gi}"
            used_k.add(k)
            used_g.add(gi)
            decisions.append({"piece": i, "spk": k, "action": "link", "to": f"g{gi}", "sim": round(sim, 3)})
        for k in p["speakers"]:
            if k in used_k:
                continue
            if k in spk_vec:
                best = max((s for s, kk, _ in pairs if kk == k), default=None)
                glob.append(spk_vec[k].copy())
                mapping[k] = f"g{len(glob) - 1}"
                decisions.append({"piece": i, "spk": k, "action": "new", "to": mapping[k],
                                  "best_sim": None if best is None else round(best, 3)})
            else:
                mapping[k] = f"u{k}"  # too little solo speech for a voiceprint: left unlinked
                decisions.append({"piece": i, "spk": k, "action": "unlinked", "to": mapping[k]})
        for k, gi in [(k, int(mapping[k][1:])) for k in used_k]:
            glob[gi] = glob[gi] + spk_vec[k]
    return mapping, decisions


def majority(H_truth, keys, frames_mask):
    counts = [int((H_truth[k] & frames_mask).sum()) for k in keys]
    return keys[int(np.argmax(counts))] if counts and max(counts) > 0 else None


def link_accuracy(turns, mapping, decisions, truth, n):
    """Judge each decision after the first piece against a truth labelling (the reference
    persons, or the whole-file run): a link is right when the piece speaker's majority
    truth label equals the majority truth label of what the global speaker held so far;
    a new speaker is right when no earlier global speaker held that truth label."""
    HT = to_grid(truth, n)
    tk = sorted(HT)
    HP = to_grid(turns, n)
    piece_truth = {k: majority(HT, tk, HP[k]) for k in HP}
    piece_min = {k: float(HP[k].sum()) * GRID_S / 60 for k in HP}
    held = {}  # global -> list of piece speakers so far
    tally = {"link_right": 0, "link_wrong": 0, "new_right": 0, "new_wrong": 0, "unlinked": 0}
    minutes = {"right": 0.0, "wrong": 0.0}
    for dcs in decisions:
        k, g = dcs["spk"], dcs["to"]
        pt = piece_truth.get(k)
        if dcs["piece"] > 0 and pt is not None:
            if dcs["action"] == "unlinked":
                tally["unlinked"] += 1
            else:
                prev = [piece_truth.get(x) for x in held.get(g, [])]
                if dcs["action"] == "link":
                    gmask = np.zeros(n, bool)
                    for x in held.get(g, []):
                        gmask |= HP[x]
                    ok = majority(HT, tk, gmask) == pt
                    tally["link_right" if ok else "link_wrong"] += 1
                else:
                    earlier = set()
                    for gg, xs in held.items():
                        m = np.zeros(n, bool)
                        for x in xs:
                            m |= HP[x]
                        earlier.add(majority(HT, tk, m))
                    ok = pt not in earlier
                    tally["new_right" if ok else "new_wrong"] += 1
                minutes["right" if ok else "wrong"] += piece_min.get(k, 0)
                del prev
        held.setdefault(g, []).append(k)
    judged = tally["link_right"] + tally["link_wrong"] + tally["new_right"] + tally["new_wrong"]
    right = tally["link_right"] + tally["new_right"]
    tally.update({"judged": judged, "right_share": round(right / judged, 3) if judged else None,
                  "right_share_by_minutes": round(minutes["right"] / max(minutes["right"] + minutes["wrong"], 1e-9), 3)})
    return tally


def piece_scores(ref, d):
    """Each piece scored on its own against the reference cut to that piece (no linking):
    the labelling quality inside a bounded piece."""
    conf = lab = miss = refs = extra = 0.0
    for p in d["pieces"]:
        a, b = p["offset_s"], p["offset_s"] + p["audio_s"]
        r = [[max(s, a) - a, min(e, b) - a, k] for s, e, k in ref if e > a and s < b]
        h = [[s - a, e - a, k] for s, e, k, _ in d["turns"] if k in p["speakers"]]
        if not r:
            continue
        c = compare(r, h, frames(p["audio_s"]))
        lab_min = c["ref_speech_min"] - c["missed_min"]
        conf += c["confusion"] * lab_min
        lab += lab_min
        miss += c["missed_min"]
        refs += c["ref_speech_min"]
        extra += c["extra_min"]
    return {"confusion": round(conf / lab, 4) if lab else None, "missed": round(miss / refs, 4) if refs else None,
            "extra_min": round(extra, 2), "n_pieces": len(d["pieces"])}


def measure4(res, people, thresholds):
    out = {}
    for label in ("field-A", "field-B", "memo-1", "meeting-1", "field-B-kept"):
        out.update(measure4_label(res, people, thresholds, label))
    return out


def measure4_label(res, people, thresholds, label):
    out = {}
    ref = load_reference(label)
    refp = people.ref_persons(label, ref) if ref else None
    for cand in sorted(os.listdir(os.path.join(res, "raw"))):
        whole_t, whole_d = hyp_turns(res, cand, label)
        for mode in ("p30", "p10"):
            t, d = hyp_turns(res, cand, f"{label}.{mode}")
            if t is None:
                continue
            n = frames(d["audio_s"])
            key = link_key(d)
            th = thresholds.get(key)
            entry = {"link_model": key, "threshold": th, "pieces": len(d["pieces"]),
                     "piece_speakers": sum(len(p["speakers"]) for p in d["pieces"]),
                     "with_voiceprint": sum(len(p.get("voiceprints", {})) for p in d["pieces"]), "sweep": {}}
            for th2 in sorted({x for x in [th, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7] if x is not None}):
                if th2 is None:
                    continue
                mapping, decisions = link_pieces(d, th2)
                linked = [[s, e, mapping[k]] for s, e, k in t]
                row = {"global_speakers": len(set(mapping.values()))}
                if refp:
                    row["vs_reference_persons"] = link_accuracy(t, mapping, decisions, refp, n)
                    sc = compare(refp, linked, n)
                    row["labelling_vs_persons"] = {k: sc[k] for k in ("confusion", "missed", "extra_min", "n_hyp", "n_hyp_30s")}
                    sc = compare(ref, linked, n)
                    row["labelling_vs_reference"] = {k: sc[k] for k in ("confusion", "missed", "extra_min", "n_hyp", "n_hyp_30s")}
                    row["stability"] = stability(refp, linked, n, d["audio_s"])
                if whole_t is not None and whole_d.get("mode") == "whole":
                    row["vs_whole_run"] = link_accuracy(t, mapping, decisions, whole_t, n)
                    sc = compare(whole_t, linked, n)
                    row["labelling_vs_whole"] = {k: sc[k] for k in ("confusion", "missed", "extra_min")}
                if th2 == th:
                    entry["at_threshold"] = row
                    entry["decisions"] = decisions
                entry["sweep"][str(th2)] = {k: row[k] for k in row if k != "stability"}
            if ref:
                entry["pieces_unlinked_vs_reference"] = piece_scores(ref, d)
                entry["pieces_unlinked_vs_persons"] = piece_scores(refp, d)
            out[f"{label}.{cand}.{mode}"] = entry
    return out


# ------------------------------------------------------------------ measure 5

def eer(same, diff):
    same, diff = np.sort(same), np.sort(diff)
    if not len(same) or not len(diff):
        return None, None
    ts = np.unique(np.concatenate([same, diff]))
    frr = np.searchsorted(same, ts, side="left") / len(same)
    far = 1 - np.searchsorted(diff, ts, side="left") / len(diff)
    i = int(np.argmin(np.abs(far - frr)))
    return round(float((far[i] + frr[i]) / 2), 4), round(float(ts[i]), 4)


def far_at_frr(same, diff, frr=0.10):
    if not len(same) or not len(diff):
        return None, None
    t = float(np.quantile(same, frr))
    return round(float(np.mean(np.asarray(diff) >= t)), 4), round(t, 4)


def threshold_at_far(diff, far=0.01):
    return round(float(np.quantile(diff, 1 - far)), 4) if len(diff) else None


def pct(x):
    if not len(x):
        return None
    p = np.percentile(x, [5, 50, 95])
    return {"p5": round(float(p[0]), 3), "median": round(float(p[1]), 3), "p95": round(float(p[2]), 3), "n": int(len(x))}


def load_samples(res, people):
    vdir = os.path.join(res, "voiceprints")
    samples = []
    if not os.path.isdir(vdir):
        return samples, []
    models = []
    for f in sorted(os.listdir(vdir)):
        d = jload(os.path.join(vdir, f))
        models = d["models"]
        for spk, e in d["speakers"].items():
            person = people.person(d["label"], spk)
            if person.startswith("unresolved:"):
                continue
            for s in e["samples"]:
                samples.append({"rec": d["label"], "device": d["device"], "person": person, "spk": spk,
                                "len": s["len"], "vec": {m: np.array(s["vec"][m], np.float32) for m in models}})
    return samples, models


def measure5(res, people):
    samples, models = load_samples(res, people)
    out = {"per_model": {}, "people": {}}
    for s in samples:
        out["people"].setdefault(s["person"], set()).add(s["rec"])
    out["people"] = {k: sorted(v) for k, v in out["people"].items()}
    for m in models:
        mo = {"by_length": {}}
        for L in (5, 15, 30, 60):
            S = [s for s in samples if s["len"] == L]
            if len(S) < 2:
                continue
            V = np.stack([s["vec"][m] for s in S])
            sim = V @ V.T
            iu = np.triu_indices(len(S), 1)
            sc = sim[iu]
            pa = np.array([S[i]["person"] for i in range(len(S))])
            rc = np.array([S[i]["rec"] for i in range(len(S))])
            dv = np.array([S[i]["device"] for i in range(len(S))])
            same = pa[iu[0]] == pa[iu[1]]
            inside = rc[iu[0]] == rc[iu[1]]
            samedev = (dv[iu[0]] == dv[iu[1]]) & ~inside
            crossdev = dv[iu[0]] != dv[iu[1]]
            cats = {"inside": inside, "cross_recording_same_device": samedev, "cross_device": crossdev}
            row = {"spread": {}}
            for cname, cm in cats.items():
                row["spread"][cname] = {"same_person": pct(sc[cm & same]), "different_person": pct(sc[cm & ~same])}
            cross = ~inside
            for scope, mask in (("all_pairs", np.ones_like(same)), ("cross_recording", cross), ("inside", inside)):
                e, t = eer(sc[mask & same], sc[mask & ~same])
                f, t10 = far_at_frr(sc[mask & same], sc[mask & ~same])
                row[scope] = {"eer": e, "eer_threshold": t, "far_at_frr10": f, "threshold_frr10": t10,
                              "threshold_far1": threshold_at_far(sc[mask & ~same]),
                              "n_same": int((mask & same).sum()), "n_diff": int((mask & ~same).sum())}
            mo["by_length"][str(L)] = row
        mo["suggestion"] = suggestion_trial(samples, m, mo)
        out["per_model"][m] = mo
    return out


def suggestion_trial(samples, model, mo):
    """Enrol each named person from one 60 s sample of their first recording (order
    field-A, field-B, memo-1, meeting-1) that is not the test recording; then for every
    speaker of the test recording take the best match and its margin over the second."""
    first60 = {}
    for s in samples:
        if s["len"] == 60:
            first60.setdefault((s["rec"], s["person"]), s)
    best_len = {}
    for s in samples:
        k = (s["rec"], s["person"])
        if k not in best_len or s["len"] > best_len[k]["len"]:
            best_len[k] = s
    named = sorted({p for _, p in first60 if not p.startswith("other:")})
    recs = [r for r in ORDER if any(k[0] == r for k in best_len)]
    t60 = mo["by_length"].get("60", {}).get("cross_recording", {})
    thresholds = {"proposed (cross-recording 60 s, 1% false accepts)": t60.get("threshold_far1"),
                  "cross-recording 60 s equal-error": t60.get("eer_threshold")}
    trials = []
    for test in recs:
        library = {}
        for p in named:
            for r in ORDER:
                if r != test and (r, p) in first60:
                    library[p] = first60[(r, p)]["vec"][model]
                    break
        for (r, p), s in best_len.items():
            if r != test:
                continue
            v = first60.get((r, p), s)["vec"][model]
            scores = sorted(((float(v @ e), q) for q, e in library.items()), reverse=True)
            best = scores[0] if scores else (None, None)
            second = scores[1][0] if len(scores) > 1 else None
            trials.append({"test_rec": test, "person": p, "enrolled": p in library,
                           "test_len": first60.get((r, p), s)["len"],
                           "best": best[1], "score": None if best[0] is None else round(best[0], 3),
                           "margin": None if second is None or best[0] is None else round(best[0] - second, 3)})
    res = {"named": named, "trials": trials, "outcomes": {}}
    for tname, th in thresholds.items():
        if th is None:
            continue
        o = {"threshold": th, "right": 0, "wrong": 0, "correctly_absent": 0, "missed": 0,
             "wrong_margins": [], "right_margins": []}
        for t in trials:
            suggest = t["score"] is not None and t["score"] >= th
            if suggest and t["best"] == t["person"]:
                o["right"] += 1
                o["right_margins"].append(t["margin"])
            elif suggest:
                o["wrong"] += 1
                o["wrong_margins"].append(t["margin"])
            elif not t["enrolled"]:
                o["correctly_absent"] += 1
            else:
                o["missed"] += 1
        res["outcomes"][tname] = o
    return res


# ------------------------------------------------------------------ measure 6

def word_pairing(words, hyp, ref, mapping):
    starts = np.array([t[0] for t in hyp])
    ends = np.array([t[1] for t in hyp])
    spk = [t[2] for t in hyp]
    ref_mid = np.array([(s + e) / 2 for s, e, _ in ref]) if ref else None
    ref_order = np.argsort(ref_mid) if ref else None
    assigned, none, match, judged = [], 0, 0, 0
    for s, e, txt in words:
        mid = (s + e) / 2
        idx = np.nonzero((starts <= mid) & (ends > mid))[0]
        if not len(idx):
            none += 1
            assigned.append(None)
            continue
        best = max(idx, key=lambda i: ends[i] - starts[i])
        who = spk[best]
        assigned.append(who)
        if ref:
            j = np.searchsorted(ref_mid[ref_order], mid)
            cand = [ref_order[x] for x in (j - 1, j) if 0 <= x < len(ref_order)]
            near = min(cand, key=lambda c: abs(ref_mid[c] - mid)) if cand else None
            if near is not None and abs(ref_mid[near] - mid) <= 0.5:
                judged += 1
                match += mapping.get(who) == ref[near][2]
    changes, mid_sentence, prev, prev_txt = 0, 0, None, ""
    for who, (s, e, txt) in zip(assigned, words):
        if who is None:
            continue
        if prev is not None and who != prev:
            changes += 1
            if not SENT_END.search(prev_txt.strip()):
                mid_sentence += 1
        prev, prev_txt = who, txt
    return {"words": len(words), "no_turn": round(none / max(len(words), 1), 4),
            "judged": judged, "match_ref": round(match / judged, 4) if judged else None,
            "speaker_changes": changes, "mid_sentence_changes": mid_sentence,
            "mid_sentence_share": round(mid_sentence / changes, 3) if changes else None}


def segment_pairing(segments, hyp):
    starts = np.array([t[0] for t in hyp])
    ends = np.array([t[1] for t in hyp])
    spk = np.array([str(t[2]) for t in hyp])
    split, covered = 0, 0
    for s, e, _ in segments:
        if e <= s:
            continue
        ov = np.clip(np.minimum(ends, e) - np.maximum(starts, s), 0, None)
        if ov.sum() <= 0:
            continue
        covered += 1
        per = {}
        for k, v in zip(spk, ov):
            per[k] = per.get(k, 0) + v
        vals = sorted(per.values(), reverse=True)
        if len(vals) > 1 and vals[1] > 0.2 * (e - s):
            split += 1
    return {"segments": len(segments), "with_a_speaker": covered,
            "second_speaker_over_20pct": round(split / covered, 4) if covered else None}


def measure6(res, m1, people):
    """Word pairing, judged at person level (reference labels merged into people), so a
    person the reference split into two labels is not counted against the candidate."""
    out = {}
    for label in ALL_LABELS:
        pw = os.path.join(ENGINE_RAW, "P-auto", f"{label}.json")
        ww = os.path.join(ENGINE_RAW, "W-gguf", f"{label}.json")
        if not os.path.exists(pw):
            continue
        words = jload(pw)["words"]
        segs = jload(ww)["segments"] if os.path.exists(ww) else []
        ref = load_reference(label)
        ref = people.ref_persons(label, ref) if ref else ref
        out[label] = {}
        for c, (t, audio_s) in hyps_for(res, label).items():
            mapping = m1.get(label, {}).get("vs_persons", {}).get(c, {}).get("mapping", {})
            row = word_pairing(words, t, ref, mapping)
            row["whisper_segments"] = segment_pairing(segs, t)
            row["mid_sentence_per_hour"] = round(row["mid_sentence_changes"] / (audio_s / 3600), 1)
            out[label][c] = row
    return out


# ------------------------------------------------------------------ measure 7

def naming_clips(hyp, ref, dur):
    R = {}
    for s, e, k in ref:
        R.setdefault(k, []).append([s, e])
    R = {k: merge_spans(v) for k, v in R.items()}
    allref = merge_spans([x for v in R.values() for x in v])
    bridged = merge_spans(allref, 0.3)  # pauses of 0.3 s or less between words count as speech
    rows = []
    turns_by = {}
    for s, e, k in hyp:
        turns_by.setdefault(k, 0.0)
        turns_by[k] += e - s
    for k, spans in solo_spans(hyp).items():
        s, e = max(spans, key=lambda x: x[1] - x[0])
        mid = (s + e) / 2
        a, b = max(0.0, mid - 2.5), min(dur, mid + 2.5)

        def inside(sp):
            return sum(max(0.0, min(b, y) - max(a, x)) for x, y in sp)
        speakers = [rk for rk, sp in R.items() if inside(sp) >= 0.3]
        rows.append({"spk": k, "spk_min": round(turns_by[k] / 60, 2), "solo_turn_s": round(e - s, 2),
                     "ref_speakers": len(speakers), "ref_speech_s": round(inside(allref), 2),
                     "ref_speech_bridged_s": round(inside(bridged), 2)})
    return rows


def measure7(res, people):
    out = {}
    for label in ["field-B", "field-A", "meeting-1", "pilot"]:
        ref = load_reference(label)
        if not ref:
            continue
        refp = people.ref_persons(label, ref)
        out[label] = {}
        for c, (t, audio_s) in hyps_for(res, label).items():
            row = {}
            for level, r in (("labels", ref), ("persons", refp)):
                rows = naming_clips(t, r, audio_s)
                for scope, rr in (("all", rows), ("speakers_30s", [x for x in rows if x["spk_min"] >= 0.5])):
                    nn = len(rr)
                    row[f"{level}.{scope}"] = {
                        "clips": nn,
                        "one_ref_speaker": round(sum(x["ref_speakers"] == 1 for x in rr) / nn, 3) if nn else None,
                        "two_or_more": round(sum(x["ref_speakers"] >= 2 for x in rr) / nn, 3) if nn else None,
                        "under_3s_speech": round(sum(x["ref_speech_s"] < 3 for x in rr) / nn, 3) if nn else None,
                        "under_3s_bridged": round(sum(x["ref_speech_bridged_s"] < 3 for x in rr) / nn, 3) if nn else None}
            row["clips"] = naming_clips(t, refp, audio_s)
            out[label][c] = row
    return out


# ------------------------------------------------------------------ measure 8

def measure8(res):
    rows = {}
    mdir = os.path.join(res, "meta")
    for f in sorted(os.listdir(mdir)):
        if not f.endswith(".json") or f.startswith(("sweep", "synth")):
            continue
        m = jload(os.path.join(mdir, f))
        job = f[:-5]
        cand, _, label = job.partition(".")
        if cand == "S-sort-default":  # the default-preset pilot is stored beside the main one
            cand, label = "S-sort", f"{label}.default"
        p = raw_path(res, cand, label)
        d = jload(p) if os.path.exists(p) else {}
        audio_s = d.get("audio_s")
        rows[job] = {"wall_s": m["wall_s"], "peak_mb": m["peak_footprint_mb"],
                     "x_realtime": round(audio_s / m["wall_s"], 1) if audio_s and m["returncode"] == 0 else None,
                     "load_s": d.get("load_s"), "run_s": d.get("run_s"), "threads": d.get("threads"),
                     "max_rss_mb": d.get("max_rss_mb"),
                     "mode": d.get("mode"), "load_avg_start": m["load_avg_start"][0],
                     "load_avg_end": m.get("load_avg_end", [None])[0],
                     "returncode": m["returncode"], "killed_above_mb": m.get("killed_above_mb")}
    return rows


# ------------------------------------------------------------------ main

def main():
    res = sys.argv[1]
    people = People(res)
    scores = {}
    scores["m5_voiceprints"] = m5 = measure5(res, people)
    th = {}
    for m, mo in m5.get("per_model", {}).items():
        th[m] = mo["by_length"].get("60", {}).get("inside", {}).get("eer_threshold")
    scores["m4_pieces_link_thresholds"] = th
    build_linked(res, th)
    scores["m1_labelling"] = m1 = measure1(res, people)
    scores["m2_above_four"] = measure2(res)
    st = {}
    ref = load_reference("field-A")
    if ref:
        refp = people.ref_persons("field-A", ref)
        for c, (t, audio_s) in hyps_for(res, "field-A").items():
            st[c] = stability(refp, t, frames(audio_s), audio_s)
    scores["m3_stability"] = st
    scores["m4_pieces"] = measure4(res, people, th)
    scores["m6_pairing"] = measure6(res, m1, people)
    scores["m7_naming_clip"] = measure7(res, people)
    scores["m8_speed"] = measure8(res)
    with open(os.path.join(res, "scores.json"), "w") as f:
        json.dump(clean(scores), f, indent=1)
    print("wrote", os.path.join(res, "scores.json"))


if __name__ == "__main__":
    main()
