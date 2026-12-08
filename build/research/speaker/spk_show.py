#!/usr/bin/env python3
"""Open a speaker-run output and print what a pilot check needs (no text, times only).

Usage: spk_show.py RAW.json LABEL [--turns N]

Prints per speaker: minutes, turns, first and last time; sanity checks (times inside
the file, start before end, per-speaker monotonic); the first N turns; and, when the
recording has a reference, the grid scores against it.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from spk_common import compare, frames, load_reference  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("raw")
    ap.add_argument("label")
    ap.add_argument("--turns", type=int, default=12)
    a = ap.parse_args()
    with open(a.raw) as f:
        d = json.load(f)
    turns, dur = d["turns"], d["audio_s"]
    print(f"{d['candidate']} {a.label} mode={d['mode']} audio={dur:.0f}s run={d['run_s']}s load={d['load_s']}s")
    per = {}
    for s, e, k, p in turns:
        x = per.setdefault(k, [0.0, 0, s, e])
        x[0] += e - s
        x[1] += 1
        x[2], x[3] = min(x[2], s), max(x[3], e)
    for k, (tot, n, first, last) in sorted(per.items(), key=lambda kv: -kv[1][0]):
        print(f"  spk {k:>6}: {tot / 60:6.2f} min  {n:4d} turns  {first:8.1f}-{last:8.1f}s")
    bad_order = sum(1 for k in per for x, y in zip(*[[t for t in turns if t[2] == k]] * 2) if False)
    by_spk = {}
    for t in turns:
        by_spk.setdefault(t[2], []).append(t)
    non_mono = sum(1 for v in by_spk.values() for x, y in zip(v, v[1:]) if y[0] < x[0])
    print(f"  checks: outside file {sum(1 for t in turns if t[0] < 0 or t[1] > dur + 0.05)}, "
          f"end<=start {sum(1 for t in turns if t[1] <= t[0])}, non-monotonic per speaker {non_mono + bad_order}, "
          f"turns {len(turns)}")
    for t in sorted(turns)[:a.turns]:
        print(f"    {t[0]:8.2f} {t[1]:8.2f} {t[2]} p={t[3]}")
    ref = load_reference(a.label)
    if ref:
        r = compare(ref, [x[:3] for x in turns], frames(dur))
        print(f"  vs reference: confusion {r['confusion']:.1%}, missed {r['missed']:.1%} "
              f"({r['missed_min']} min), extra {r['extra_min']} min, speakers {r['n_hyp']} "
              f"(>=30 s: {r['n_hyp_30s']}) vs ref labels {r['n_ref']}")
        for k, v in r["per_hyp"].items():
            print(f"    hyp {k}: {v}")
        for k, v in r["per_ref"].items():
            print(f"    ref {k}: {v}")


if __name__ == "__main__":
    main()
