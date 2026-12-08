#!/usr/bin/env python3
"""Sweep the sherpa-onnx clustering threshold on one clip and score each against its reference.

Usage: spk_sweep.py AUDIO.wav LABEL OUT.json --emb wes|tit|3ds --thresholds 0.5,0.6,...
                    [--threads 4]

One process, one model load; only the clustering setting changes between runs
(OfflineSpeakerDiarization.set_config). Writes the scores per threshold, no turns.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sherpa_onnx  # noqa: E402

from spk_common import EMBEDDERS, SEGMENTATION, compare, frames, load_reference, read_wav  # noqa: E402


def config(emb, threshold, threads):
    return sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=SEGMENTATION),
            num_threads=threads),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=EMBEDDERS[emb], num_threads=threads),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=threshold),
        min_duration_on=0.3, min_duration_off=0.5)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("label")
    ap.add_argument("out")
    ap.add_argument("--emb", choices=sorted(EMBEDDERS), required=True)
    ap.add_argument("--thresholds", required=True)
    ap.add_argument("--threads", type=int, default=4)
    a = ap.parse_args()
    pcm = read_wav(a.audio)
    ref = load_reference(a.label)
    n = frames(len(pcm) / 16000)
    ths = [float(x) for x in a.thresholds.split(",")]
    sd = sherpa_onnx.OfflineSpeakerDiarization(config(a.emb, ths[0], a.threads))
    rows = []
    for th in ths:
        sd.set_config(config(a.emb, th, a.threads))
        t0 = time.monotonic()
        turns = [[r.start, r.end, r.speaker] for r in sd.process(pcm).sort_by_start_time()]
        r = compare(ref, turns, n)
        row = {"threshold": th, "run_s": round(time.monotonic() - t0, 1),
               **{k: r[k] for k in ("confusion", "missed", "extra_min", "n_hyp", "n_hyp_30s", "n_ref")}}
        rows.append(row)
        print(json.dumps(row), flush=True)
    with open(a.out, "w") as f:
        json.dump({"emb": a.emb, "label": a.label, "rows": rows}, f, indent=1)


if __name__ == "__main__":
    main()
