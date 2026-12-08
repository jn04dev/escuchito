#!/usr/bin/env python3
"""Print every source's words for chosen 30 s windows, for reading by eye.

Usage: show_windows.py RESULTS_DIR LABEL [mixed | quiet | gaps | IDX ...]
  mixed  -> the language-disagreement windows from scores.json
  quiet  -> windows containing reference quiet stretches where an engine wrote words
  gaps   -> the >60 s gaps found by the scorer
Prints transcript text to the terminal only; it writes nothing.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import score  # noqa: E402

R, label = Path(sys.argv[1]), sys.argv[2]
src = score.load_sources(R, label)
S = json.load(open(R / "scores.json"))
what = sys.argv[3:]
if what == ["mixed"]:
    idx = S["mixed"][label]["disagree_idx"]
elif what == ["gaps"]:
    idx = sorted({int(g["from_s"] // 30) + 1 for e in S["gaps"] for g in S["gaps"][e].get(label, {}).get("items", [])})
else:
    idx = [int(x) for x in what]
for k in idx:
    print(f"=== window {k} ({k * 30 // 60}:{k * 30 % 60:02d})")
    for name in ["P-auto", "W-gguf", "W-mlx", "ref"]:
        if name in src:
            ws = [w for t, w in src[name]["tw"] if k * 30 <= t < (k + 1) * 30]
            print(f"  {name:6s} [{score.lang_of(ws)}] {' '.join(ws)}")
