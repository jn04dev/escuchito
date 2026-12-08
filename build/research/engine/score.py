#!/usr/bin/env python3
"""Score the engine outputs against the references and against each other.

Usage: score.py RESULTS_DIR            (RESULTS_DIR = results/engine)
Writes RESULTS_DIR/scores.json and RESULTS_DIR/tables.md.

Inputs: raw/<engine>/<label>.json (from run_tcpp.py / run_mlx.py), meta/*.json (from
measure.py), raw/langid/<label>.json (from run_langid.py) and the references.
Every reference is itself a machine transcript, not ground truth.

Methods, in brief:
- Normalise: lower case, accents and punctuation stripped, split on spaces.
- Word times: Parakeet gives word times; Whisper outputs give segment times only, so
  their words are spread evenly over each segment.
- Agreement: difflib word alignment; matched words / reference words ("ref found") and
  matched words / engine words ("engine found in ref").
- Vote: 30-second windows, bag of words per source, with a +-1 window tolerance for
  timing drift. Likely invented = engine words no other source has nearby. Likely
  missed = words at least two other sources have that the engine lacks nearby.
- Language per window: a function-word test (Spanish vs English function words).
"""
import collections
import difflib
import html
import json
import os
import re
import statistics
import sys
import unicodedata
from pathlib import Path

ENGINES = ["P-auto", "P-en", "W-gguf", "W-mlx"]
VOTERS = ["P-auto", "W-gguf", "W-mlx"]
LABELS = ["pilot", "field-A", "field-B", "meeting-1", "memo-1"]
# Local inputs come from the environment (README.md); neither is committed. The field folder
# is needed only where a field recording is opened: unset, its paths name the variable.
FIELD = Path(os.environ.get("RESEARCH_FIELD_DIR") or "$RESEARCH_FIELD_DIR")  # field recordings, references
VTT_ENV = "RESEARCH_MEETING_VTT"  # meeting-1's platform transcript, read only for meeting-1
PILOT_START, PILOT_END = 580.0, 880.0
WIN = 30.0

ES_FW = set("""de la que el en y los se del las un por con una su para es al lo como mas pero
sus le ya este porque esta entre cuando muy sobre tambien hasta hay donde quien desde todo
nos todos les ni ese eso ellos esto estos esa estas mucho nada ella estar algo nosotros mis
tu te ti tus ellas esta estan estoy pues bueno entonces aqui vamos tengo tiene hace hacer
puede ahora asi eres soy son""".split())
# Parakeet writes the spoken forms; Whisper writes the full forms. Same words.
SPOKEN_FORMS = {"gonna": ["going", "to"], "wanna": ["want", "to"], "gotta": ["got", "to"],
                "ok": ["okay"]}
FILLERS = set("um uh mm mmm hmm uhm umm ah eh oh mhm aja ajá huh".split())
EN_FW = set("""the and of to is it that you in this was for with what have are they but not
be we i my just so like right okay going gonna do dont know can there about if would think
yeah its im your she them at on all from will get how why because really were been has had
did when where which who out up""".split())


# --- text and time helpers -------------------------------------------------

def norm_words(text):
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^\w\s]", " ", text.replace("'", "").replace("’", ""))
    out = []
    for w in text.split():
        out += SPOKEN_FORMS.get(w, [w])
    return out


def timed_words(segments, words=None):
    """[(time_s, word)] using word times when given, else spread over segments."""
    out = []
    if words:
        for t0, t1, w in words:
            out += [((t0 + t1) / 2, x) for x in norm_words(w)]
        return out
    for t0, t1, text in segments:
        ws = norm_words(text)
        for i, w in enumerate(ws):
            out.append((t0 + (t1 - t0) * (i + 0.5) / len(ws), w))
    return out


def lang_of(words):
    es = sum(w in ES_FW for w in words)
    en = sum(w in EN_FW for w in words)
    if es >= 2 and es >= en:
        return "es"
    if en >= 2:
        return "en"
    return "none"


# --- loading ---------------------------------------------------------------

def load_reference(label):
    if label in ("pilot", "field-A", "field-B"):
        key = "B" if label != "field-A" else "A"
        segs = json.load(open(FIELD / f"wx2-{key}/session-{key}.json"))["segments"]
        segs = [[s["start"], s["end"], s["text"]] for s in segs]
        if label == "pilot":
            segs = [[a - PILOT_START, b - PILOT_START, t] for a, b, t in segs
                    if PILOT_START <= (a + b) / 2 < PILOT_END]
        return segs
    if label == "meeting-1":
        segs, cue = [], None
        for line in open(os.environ[VTT_ENV], encoding="utf-8"):
            line = line.strip()
            m = re.match(r"(\d+):(\d+):([\d.]+) --> (\d+):(\d+):([\d.]+)", line)
            if m:
                h1, m1, s1, h2, m2, s2 = m.groups()
                cue = [int(h1) * 3600 + int(m1) * 60 + float(s1),
                       int(h2) * 3600 + int(m2) * 60 + float(s2)]
            elif cue and line:
                segs.append(cue + [html.unescape(re.sub(r"<[^>]+>", "", line))])
                cue = None
        return segs
    return None


def load_sources(R, label):
    src = {}
    for e in ENGINES:
        p = R / "raw" / e / f"{label}.json"
        if p.exists():
            d = json.load(open(p))
            d["tw"] = timed_words(d["segments"], d.get("words"))
            src[e] = d
    ref = load_reference(label)
    if ref is not None:
        src["ref"] = {"segments": ref, "tw": timed_words(ref)}
    return src


# --- measure 3: agreement --------------------------------------------------

def matched(a, b):
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    return sum(m.size for m in sm.get_matching_blocks())


def agreement(ref_words, eng_words):
    if not ref_words or not eng_words:
        return None
    m = matched(ref_words, eng_words)
    return {"ref_found": m / len(ref_words), "eng_in_ref": m / len(eng_words),
            "ref_words": len(ref_words), "eng_words": len(eng_words)}


def chunked_agreement(ref_tw, eng_tw, span):
    """Word alignment in 10-minute blocks (by time) to keep difflib fast on long files.
    Each direction counts its own side strictly inside the block and lets the other
    side reach 15 s past the block edges, so timing drift does not lose matches and
    no word is counted twice."""
    block, slack = 600.0, 15.0

    def found(a_tw, b_tw):
        total = 0
        for k in range(int(span // block) + 1):
            lo, hi = k * block, (k + 1) * block
            a = [w for t, w in a_tw if lo <= t < hi]
            b = [w for t, w in b_tw if lo - slack <= t < hi + slack]
            total += matched(a, b) if a and b else 0
        return total / len(a_tw) if a_tw else None

    return {"ref_found": found(ref_tw, eng_tw), "eng_in_ref": found(eng_tw, ref_tw),
            "ref_words": len(ref_tw), "eng_words": len(eng_tw)}


# --- windows ---------------------------------------------------------------

def window_bags(tw, n):
    bags = [collections.Counter() for _ in range(n)]
    for t, w in tw:
        k = int(t // WIN)
        if 0 <= k < n:
            bags[k][w] += 1
    return bags


def near(bags, k):
    c = collections.Counter()
    for j in (k - 1, k, k + 1):
        if 0 <= j < len(bags):
            c |= bags[j]
    return c


def window_langs(bags):
    return [lang_of(list(b.elements())) for b in bags]


# --- measure 4: vote -------------------------------------------------------

def vote(src, n):
    names = [s for s in VOTERS + ["ref"] if s in src]
    bags = {s: window_bags(src[s]["tw"], n) for s in names}
    langs = {s: window_langs(bags[s]) for s in names}
    combined = []
    for k in range(n):
        votes = [langs[s][k] for s in names]
        combined.append("es" if votes.count("es") >= 2 else
                        "en" if "en" in votes else "none")
    out = {}
    for e in VOTERS:
        if e not in src:
            continue
        others = [s for s in names if s != e]
        acc = {lg: collections.Counter() for lg in ("all", "en", "es")}
        top_inv, top_miss = collections.Counter(), collections.Counter()
        for k in range(n):
            mine = bags[e][k]
            other_near = [near(bags[o], k) for o in others]
            mine_near = near(bags[e], k)
            inv_words = {w: c - max((on[w] for on in other_near), default=0)
                         for w, c in mine.items()}
            inv_words = {w: x for w, x in inv_words.items() if x > 0}
            inv = sum(inv_words.values())
            inv_fill = sum(x for w, x in inv_words.items() if w in FILLERS)
            top_inv.update(inv_words)
            # consensus: words at least two other sources have in this window
            consensus = collections.Counter()
            here = [bags[o][k] for o in others]
            for w in set().union(*here) if here else ():
                counts = sorted((h[w] for h in here), reverse=True)
                if len(counts) >= 2 and counts[1] > 0:
                    consensus[w] = counts[1]
            miss_words = {w: c - mine_near[w] for w, c in consensus.items() if c > mine_near[w]}
            miss = sum(miss_words.values())
            miss_fill = sum(x for w, x in miss_words.items() if w in FILLERS)
            top_miss.update(miss_words)
            for lg in ("all", combined[k]):
                if lg in acc:
                    acc[lg].update(words=sum(mine.values()), invented=inv,
                                   consensus=sum(consensus.values()), missed=miss,
                                   invented_fillers=inv_fill, missed_fillers=miss_fill,
                                   filler_words=sum(c for w, c in mine.items() if w in FILLERS))
        out[e] = {lg: dict(c, invented_share=c["invented"] / c["words"] if c["words"] else None,
                           missed_share=c["missed"] / c["consensus"] if c["consensus"] else None)
                  for lg, c in acc.items()}
        out[e]["top_invented"] = top_inv.most_common(15)
        out[e]["top_missed"] = top_miss.most_common(15)
    out["windows_by_language"] = collections.Counter(combined)
    return out


# --- measure 5: mixed language ---------------------------------------------

def langid_30s(R, label, n):
    p = R / "raw/langid" / f"{label}.json"
    if not p.exists():
        return None
    ws = json.load(open(p))["windows"]
    out = []
    for k in range(n):
        inside = [w for w in ws if k * WIN <= w["t0"] < (k + 1) * WIN and w.get("code")]
        es = [w for w in inside if w["code"] == "es" and w["p"] >= 0.7]
        out.append("es" if es else "en" if inside else "none")
    return out


def mixed(src, R, label, n):
    names = [s for s in VOTERS if s in src]
    bags = {s: window_bags(src[s]["tw"], n) for s in names}
    langs = {s: window_langs(bags[s]) for s in names}
    lid = langid_30s(R, label, n)
    rows = []
    for k in range(n):
        ls = {s: langs[s][k] for s in names}
        vals = set(ls.values())
        if "es" in vals and "en" in vals:
            rows.append((k, ls))
    # The meeting reference is a platform transcript that writes Spanish as Spanish, so
    # it joins the spoken-language vote there; the field references are English-forced.
    ref_langs = window_langs(window_bags(src["ref"]["tw"], n)) \
        if label == "meeting-1" and "ref" in src else None

    def truth(k, ls):  # spoken language: lang-id when run, else 2 votes of the sources
        if lid and lid[k] != "none":
            return lid[k]
        vals = list(ls.values()) + ([ref_langs[k]] if ref_langs else [])
        return "es" if vals.count("es") >= 2 else "en" if vals.count("en") >= 2 else "unclear"

    res = {"windows": len(rows), "minutes": len(rows) * WIN / 60,
           "windows_es_any": sum(1 for k in range(n) if any(langs[s][k] == "es" for s in names)),
           "per_engine": {}, "disagree_idx": [k for k, _ in rows]}
    for s in names:
        # (spoken language, language the engine wrote) in the disagreement windows
        res["per_engine"][s] = collections.Counter(
            f"spoken {truth(k, ls)} -> wrote {ls[s]}" for k, ls in rows)
    if lid:
        res["langid_in_disagree"] = collections.Counter(lid[k] for k, _ in rows)
        agree_es = [k for k in range(n) if all(langs[s][k] == "es" for s in names)]
        agree_en = [k for k in range(n) if all(langs[s][k] == "en" for s in names)]
        res["langid_in_all_es"] = collections.Counter(lid[k] for k in agree_es)
        res["langid_in_all_en"] = collections.Counter(lid[k] for k in agree_en)
        # majority language per disagreement window when langid joins the vote
        res["langid_es_disagree_engine_lang"] = {
            s: collections.Counter(ls[s] for k, ls in rows if lid[k] == "es") for s in names}
    return res


# --- measure 6: quiet stretches --------------------------------------------

def quiet_spans(ref_segments, duration, min_gap=10.0, pad=1.0):
    spans, last = [], 0.0
    for t0, t1, _ in sorted(ref_segments):
        if t0 - last >= min_gap:
            spans.append((last + pad, t0 - pad))
        last = max(last, t1)
    if duration - last >= min_gap:
        spans.append((last + pad, duration - pad))
    return spans


def quiet(src, spans):
    out = {"spans": len(spans), "minutes": sum(b - a for a, b in spans) / 60}
    for e in ENGINES:
        if e not in src:
            continue
        d = src[e]
        n_words = 0
        phrases = collections.Counter()
        for a, b in spans:
            if d.get("words"):
                inside = [w for w in d["words"] if a <= (w[0] + w[1]) / 2 < b]
                n_words += sum(len(norm_words(w[2])) for w in inside)
                # a phrase = a run of words inside the span with no gap > 2 s
                run, last_t = [], None
                for w in inside:
                    if last_t is not None and w[0] - last_t > 2.0:
                        phrases[" ".join(run)] += 1
                        run = []
                    run += norm_words(w[2])
                    last_t = w[1]
                if run:
                    phrases[" ".join(run)] += 1
            else:
                for s in d["segments"]:
                    ws = norm_words(s[2])
                    k = sum(1 for i in range(len(ws))
                            if a <= s[0] + (s[1] - s[0]) * (i + .5) / len(ws) < b)
                    n_words += k
                    if k:
                        phrases[" ".join(ws)] += 1
        # words in the quiet stretches that no other engine wrote there (+-2 s)
        unique = 0
        for a, b in spans:
            mine = collections.Counter(w for t, w in d["tw"] if a <= t < b)
            others = [collections.Counter(w for t, w in src[o]["tw"] if a - 2 <= t < b + 2)
                      for o in VOTERS if o in src and o != e and o != "P-en"]
            if e == "P-en":
                others = [collections.Counter(w for t, w in src[o]["tw"] if a - 2 <= t < b + 2)
                          for o in ("W-gguf", "W-mlx") if o in src]
            unique += sum(max(0, c - max((x[w] for x in others), default=0))
                          for w, c in mine.items())
        short = collections.Counter({p: c for p, c in phrases.items()
                                     if 0 < len(p.split()) <= 6})
        out[e] = {"words": n_words, "unique_words": unique, "words_per_quiet_min": n_words / out["minutes"]
                  if out["minutes"] else None, "top_short_phrases": short.most_common(6),
                  "short_phrase_total": sum(short.values())}
    return out


# --- measure 7: loops and gaps ---------------------------------------------

def loops(words, min_repeats=5, max_n=8):
    found, i = [], 0
    while i < len(words):
        best = None
        for n in range(1, max_n + 1):
            reps = 1
            while words[i + reps * n:i + (reps + 1) * n] == words[i:i + n] and \
                    i + (reps + 1) * n <= len(words):
                reps += 1
            if reps >= min_repeats and (best is None or reps * n > best[0] * best[1]):
                best = (n, reps)
        if best:
            found.append({"at_word": i, "n": best[0], "repeats": best[1],
                          "phrase": " ".join(words[i:i + best[0]])})
            i += best[0] * best[1]
        else:
            i += 1
    return found


def gaps(src, e, duration, min_gap=60.0, min_other_words=10):
    occ = {s: [t for t, _ in d["tw"]] for s, d in src.items() if s in VOTERS + ["ref"]}
    mine = sorted(occ.get(e, []))
    edges = [0.0] + mine + [duration]
    out = []
    for a, b in zip(edges, edges[1:]):
        if b - a > min_gap:
            speaking = [s for s, ts in occ.items() if s != e and
                        sum(1 for t in ts if a < t < b) >= min_other_words]
            if len(speaking) >= 2:
                out.append({"from_s": round(a), "to_s": round(b), "others": speaking})
    return out


# --- measure 8: timestamps -------------------------------------------------

def timestamp_check(d):
    rows = d.get("words") or d["segments"]
    kind = "word/token" if d.get("words") else "segment"
    starts = [r[0] for r in rows]
    back = sum(1 for x, y in zip(starts, starts[1:]) if y < x - 1.0)
    outside = sum(1 for r in rows if r[0] < -0.5 or r[1] > d["audio_s"] + 0.5)
    inverted = sum(1 for r in rows if r[1] < r[0])
    durs = [r[1] - r[0] for r in rows]
    long_ = sum(1 for x in durs if x > (3.0 if kind != "segment" else 30.0))
    return {"kind": kind, "n": len(rows), "backwards_gt_1s": back, "outside_file": outside,
            "end_before_start": inverted, "long_units": long_,
            "median_unit_s": round(statistics.median(durs), 2) if durs else None,
            "max_end_minus_audio_s": round(max(r[1] for r in rows) - d["audio_s"], 2)
            if rows else None}


# --- measure 1: speed and memory -------------------------------------------

def speed(R):
    out = {}
    for p in sorted((R / "meta").glob("*.json")):
        m = json.load(open(p))
        engine, rest = p.stem.split(".", 1)
        raw = R / "raw" / engine / (rest.removesuffix(".pieces") + ".json")
        row = {"wall_s": m["wall_s"], "peak_mb": m["peak_footprint_mb"],
               "load_avg_start_1m": m["load_avg_start"][0], "rc": m["returncode"],
               "killed": m.get("killed_above_mb")}
        if raw.exists() and engine != "langid":
            d = json.load(open(raw))
            row.update(audio_s=d.get("audio_s"), load_s=d.get("load_s"), run_s=d.get("run_s"),
                       x_realtime_wall=d["audio_s"] / m["wall_s"],
                       first_result_s=(d["first_result_epoch"] - m["spawn_epoch"])
                       if d.get("first_result_epoch") else None,
                       mode=d.get("mode"), errors=d.get("errors"))
        out[p.stem] = row
    return out


# --- main ------------------------------------------------------------------

def main():
    R = Path(sys.argv[1])
    scores = {"speed": speed(R), "agreement": {}, "pairwise": {}, "vote": {}, "mixed": {},
              "quiet": {}, "loops": {}, "gaps": {}, "timestamps": {}, "p_en_vs_auto": {}}
    for label in LABELS:
        src = load_sources(R, label)
        if not any(e in src for e in ENGINES):
            continue
        dur = max(d["audio_s"] for e, d in src.items() if e in ENGINES)
        n = int(dur // WIN) + 1
        if "ref" in src:
            scores["agreement"][label] = {
                e: chunked_agreement(src["ref"]["tw"], src[e]["tw"], dur)
                for e in ENGINES if e in src}
        scores["pairwise"][label] = {
            f"{a} vs {b}": chunked_agreement(src[b]["tw"], src[a]["tw"], dur)
            for a, b in [("P-auto", "W-mlx"), ("W-gguf", "W-mlx"), ("P-auto", "W-gguf")]
            if a in src and b in src}
        if "P-en" in src and "P-auto" in src:
            a = [w for _, w in src["P-auto"]["tw"]]
            b = [w for _, w in src["P-en"]["tw"]]
            scores["p_en_vs_auto"][label] = {"identical_words": a == b,
                                             "agreement": agreement(a, b)}
        if label in ("field-A", "field-B", "meeting-1", "pilot") and "ref" in src:
            scores["vote"][label] = vote(src, n)
        scores["mixed"][label] = mixed(src, R, label, n)
        if label in ("field-A", "field-B", "pilot") and "ref" in src:
            scores["quiet"][label] = quiet(src, quiet_spans(src["ref"]["segments"], dur))
        for e in ENGINES:
            if e not in src:
                continue
            ws = [w for _, w in src[e]["tw"]]
            lp = loops(ws)
            scores["loops"].setdefault(e, {})[label] = {
                "count": len(lp), "max_repeats": max((x["repeats"] for x in lp), default=0),
                "words_in_loops": sum(x["n"] * x["repeats"] for x in lp), "items": lp[:10]}
            if e in VOTERS:
                g = gaps(src, e, dur)
                scores["gaps"].setdefault(e, {})[label] = {
                    "count": len(g), "minutes": sum(x["to_s"] - x["from_s"] for x in g) / 60,
                    "items": g}
            scores["timestamps"].setdefault(e, {})[label] = timestamp_check(src[e])
        print(f"scored {label}", flush=True)
    with open(R / "scores.json", "w") as f:
        json.dump(scores, f, indent=1, ensure_ascii=False, default=dict)


if __name__ == "__main__":
    main()
