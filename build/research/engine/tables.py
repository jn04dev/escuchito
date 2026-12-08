#!/usr/bin/env python3
"""Turn scores.json into markdown tables (one per measure) for RESULT.md.

Usage: tables.py RESULTS_DIR   -> writes RESULTS_DIR/tables.md
Numbers only, except the quiet-stretch phrase list, which quotes short fragments.
"""
import json
import sys
from pathlib import Path

R = Path(sys.argv[1])
S = json.load(open(R / "scores.json"))
ENGINES = ["P-auto", "P-en", "W-gguf", "W-mlx"]
LABELS = ["pilot", "field-A", "field-B", "meeting-1", "memo-1"]
out = []


def pct(x):
    return "-" if x is None else f"{100 * x:.1f}%"


def table(head, rows):
    out.append("| " + " | ".join(head) + " |")
    out.append("|" + "---|" * len(head))
    out.extend("| " + " | ".join(str(c) for c in r) + " |" for r in rows)
    out.append("")


out.append("## 1. Speed and memory\n")
rows = []
for k, v in S["speed"].items():
    if k.startswith("langid"):
        rows.append([k, "-", v["wall_s"], "-", "-", "-", v["peak_mb"], v["load_avg_start_1m"], v["rc"]])
        continue
    rows.append([k, v.get("mode", "-"), v["wall_s"], f"{v.get('x_realtime_wall', 0):.1f}x",
                 v.get("load_s") if v.get("load_s") is not None else "n/a",
                 f"{v['first_result_s']:.1f}" if v.get("first_result_s") else "-",
                 v["peak_mb"], v["load_avg_start_1m"],
                 f"{v['rc']}" + (" killed>2GB" if v.get("killed") else "")])
table(["job", "mode", "wall s", "audio s / wall s", "model load s", "spawn to first result s",
       "peak footprint MB", "load avg (1 min) at start", "exit"], rows)

out.append("## 3. Word agreement with the reference (machine transcript, not ground truth)\n")
rows = []
for label, d in S["agreement"].items():
    for e in ENGINES:
        if e in d:
            v = d[e]
            rows.append([label, e, pct(v["ref_found"]), pct(v["eng_in_ref"]), v["ref_words"], v["eng_words"]])
table(["recording", "engine", "ref words found in engine", "engine words found in ref",
       "ref words", "engine words"], rows)

out.append("Pairwise agreement between engines (first engine's words found in the second, and back):\n")
rows = []
for label, d in S["pairwise"].items():
    for k, v in d.items():
        rows.append([label, k, pct(v["eng_in_ref"]), pct(v["ref_found"]), v["eng_words"], v["ref_words"]])
table(["recording", "pair A vs B", "A words found in B", "B words found in A", "A words", "B words"], rows)

out.append("P-en vs P-auto:\n")
table(["recording", "identical word sequence", "agreement"],
      [[l, v["identical_words"], pct(v["agreement"]["ref_found"]) if v["agreement"] else "-"]
       for l, v in S["p_en_vs_auto"].items()])

out.append("## 4. Three-way vote (P-auto, W-gguf, W-mlx and the reference; 30 s windows)\n")
rows = []
for label, d in S["vote"].items():
    wl = d.get("windows_by_language", {})
    for e in ["P-auto", "W-gguf", "W-mlx"]:
        if e not in d:
            continue
        for lg in ("all", "en", "es"):
            v = d[e].get(lg, {})
            if not v.get("words") and not v.get("consensus"):
                continue
            words, inv, fill = v.get("words", 0), v.get("invented", 0), v.get("invented_fillers", 0)
            nf = (inv - fill) / (words - v.get("filler_words", 0)) if words - v.get("filler_words", 0) else None
            rows.append([label, e, f"{lg} ({wl.get(lg, sum(wl.values())) if lg != 'all' else sum(wl.values())} win)",
                         words, inv, pct(v.get("invented_share")), pct(nf),
                         v.get("consensus", 0), v.get("missed", 0), pct(v.get("missed_share"))])
table(["recording", "engine", "stretch", "engine words", "likely invented", "share",
       "share without fillers (um, uh...)", "consensus words", "likely missed", "share"], rows)

out.append("## 5. Mixed language (30 s windows where engines disagree on language)\n")
rows = []
for label, d in S["mixed"].items():
    pe = "; ".join(f"{e}: " + ", ".join(f"{k} x{c}" for k, c in sorted(v.items()))
                   for e, v in d["per_engine"].items())
    rows.append([label, d["windows"], f"{d['minutes']:.1f}", d["windows_es_any"], pe or "-"])
table(["recording", "disagreement windows", "minutes", "windows any engine wrote Spanish",
       "per engine: spoken language -> language written"], rows)
rows = []
for label, d in S["mixed"].items():
    if "langid_in_disagree" in d:
        f = lambda c: ", ".join(f"{k} x{v}" for k, v in sorted(c.items())) or "-"
        rows.append([label, f(d["langid_in_disagree"]), f(d["langid_in_all_es"]), f(d["langid_in_all_en"])])
table(["recording", "lang-id label in disagreement windows", "in windows all engines wrote Spanish",
       "in windows all engines wrote English"], rows)

out.append("## 6. Quiet stretches (reference has no text for 10 s or more; 1 s trimmed each side)\n")
rows = []
for label, d in S["quiet"].items():
    for e in ENGINES:
        if e in d:
            v = d[e]
            # at most 3 words, so no name or longer private fragment is quoted
            shown = [(p, c) for p, c in v["top_short_phrases"] if len(p.split()) <= 3][:5]
            top = "; ".join(f"\"{p}\" x{c}" for p, c in shown)
            rows.append([label, f"{d['spans']} spans, {d['minutes']:.1f} min", e, v["words"], v["unique_words"],
                         f"{v['words_per_quiet_min']:.1f}", v["short_phrase_total"], top or "-"])
table(["recording", "quiet stretches", "engine", "words emitted", "of those, no other engine wrote them", "words per quiet minute",
       "short phrases (<=6 words)", "most repeated short phrases (3 words or fewer shown)"], rows)

out.append("## 7. Repetition loops (phrase repeated 5+ times in a row) and gaps (>60 s silent "
           "while two other sources have speech)\n")
rows = []
for e in ENGINES:
    for label in LABELS:
        lp = S["loops"].get(e, {}).get(label)
        if lp is None:
            continue
        g = S["gaps"].get(e, {}).get(label)
        rows.append([e, label, lp["count"], lp["max_repeats"], lp["words_in_loops"],
                     g["count"] if g else "-", f"{g['minutes']:.1f}" if g else "-"])
table(["engine", "recording", "loops", "max repeats", "words in loops", "gaps", "gap minutes"], rows)

out.append("## 8. Timestamps\n")
rows = []
for e in ENGINES:
    for label in LABELS:
        v = S["timestamps"].get(e, {}).get(label)
        if v:
            rows.append([e, label, v["kind"], v["n"], v["backwards_gt_1s"], v["outside_file"],
                         v["end_before_start"], v["long_units"], v["median_unit_s"],
                         v["max_end_minus_audio_s"]])
table(["engine", "recording", "finest times", "units", "backwards >1 s", "outside file",
       "end before start", "long units (word >3 s / segment >30 s)", "median unit s",
       "last end minus audio length s"], rows)

(R / "tables.md").write_text("\n".join(out))
print("wrote tables.md")
