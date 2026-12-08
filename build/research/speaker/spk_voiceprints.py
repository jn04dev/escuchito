#!/usr/bin/env python3
"""Voiceprints of each speaker's solo speech, in samples of 5, 15, 30 and 60 seconds.

Usage: spk_voiceprints.py LABEL OUT.json [--turns RAW.json] [--models wes,tit,3ds]
                          [--threads 4]

Speakers come from the recording's reference (word spans, merged across pauses of
0.5 s or less) or, with --turns, from a candidate's output. A speaker's solo speech is
the part of its stretches no other speaker overlaps, in stretches of 1 s or more. The
stretches are joined in time order and cut into consecutive non-overlapping samples of
each length; at most CAP[length] samples per speaker are kept, spread evenly over the
recording. Each sample gets one unit-length voiceprint per model. Output holds sample
times and vectors only.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np  # noqa: E402

from spk_common import (EMBEDDERS, RECORDINGS, SAMPLE_RATE, Embedder, load_reference,  # noqa: E402
                        merge_spans, read_wav, solo_spans)

LENGTHS = (5, 15, 30, 60)
CAP = {5: 40, 15: 20, 30: 10, 60: 6}
MIN_STRETCH_S = 1.0
MERGE_GAP_S = 0.5


def speaker_stretches(turns):
    by = {}
    for s, e, k in turns:
        by.setdefault(k, []).append([s, e])
    merged = [[s, e, k] for k, v in by.items() for s, e in merge_spans(v, MERGE_GAP_S)]
    return solo_spans(merged, MIN_STRETCH_S)


def cut(spans, length):
    """Consecutive samples of `length` s from the joined spans: list of [[s, e], ...] pieces."""
    samples, cur, have = [], [], 0.0
    for s, e in spans:
        while s < e:
            take = min(e - s, length - have)
            cur.append([s, s + take])
            have += take
            s += take
            if have >= length - 1e-6:
                samples.append(cur)
                cur, have = [], 0.0
    return samples


def spread(items, k):
    if len(items) <= k:
        return items
    idx = np.linspace(0, len(items) - 1, k).round().astype(int)
    return [items[i] for i in idx]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("label")
    ap.add_argument("out")
    ap.add_argument("--turns", default=None)
    ap.add_argument("--models", default="wes,tit,3ds")
    ap.add_argument("--threads", type=int, default=4)
    a = ap.parse_args()

    if a.turns:
        with open(a.turns) as f:
            turns = [t[:3] for t in json.load(f)["turns"]]
        source = os.path.relpath(a.turns, os.path.dirname(a.out))
    else:
        turns = load_reference(a.label)
        source = "reference"
    if not turns:
        raise SystemExit(f"{a.label}: no speaker turns")
    pcm = read_wav(RECORDINGS[a.label]["audio"])
    stretches = speaker_stretches(turns)
    models = a.models.split(",")
    embedders = {m: Embedder(EMBEDDERS[m], a.threads) for m in models}
    out = {"label": a.label, "source": source, "device": RECORDINGS[a.label]["device"],
           "models": models, "speakers": {}}
    t0 = time.monotonic()
    for spk, spans in sorted(stretches.items()):
        solo = sum(e - s for s, e in spans)
        entry = {"solo_s": round(solo, 1), "samples": []}
        for length in LENGTHS:
            for pieces in spread(cut(spans, length), CAP[length]):
                audio = np.concatenate([pcm[int(s * SAMPLE_RATE):int(e * SAMPLE_RATE)] for s, e in pieces])
                entry["samples"].append({
                    "len": length, "start": round(pieces[0][0], 2), "end": round(pieces[-1][1], 2),
                    "vec": {m: [round(float(x), 5) for x in emb.vec(audio)] for m, emb in embedders.items()}})
        out["speakers"][str(spk)] = entry
        print(f"{a.label} {spk}: solo {solo / 60:.1f} min, {len(entry['samples'])} samples, "
              f"{time.monotonic() - t0:.0f}s", flush=True)
    out["run_s"] = round(time.monotonic() - t0, 1)
    with open(a.out, "w") as f:
        json.dump(out, f)


if __name__ == "__main__":
    main()
