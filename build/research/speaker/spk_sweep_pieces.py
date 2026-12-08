#!/usr/bin/env python3
"""Sweep the sherpa-onnx clustering threshold in the app's shape: N-minute pieces, one
voiceprint per piece speaker (for linking), one process and one model load.

Usage: spk_sweep_pieces.py AUDIO.wav LABEL OUTDIR --thresholds 0.7,0.8,...
                           [--emb 3ds] [--piece-min 10] [--max-min 30] [--threads 4]

sherpa-onnx's OfflineSpeakerDiarization does not expose its segmentation or embeddings, so
each threshold reruns the whole pipeline (set_config only swaps the clustering setting).
Writes OUTDIR/S-pya-<emb>-t<threshold>/<LABEL>.p<piece-min>.json, the same format as
spk_run_pyannote.py piece runs.
"""
import argparse
import os
import sys
import time

START_EPOCH = time.time()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sherpa_onnx  # noqa: E402

from spk_common import EMBEDDERS, SEGMENTATION, Embedder  # noqa: E402
from spk_pieces import run_pieces, save  # noqa: E402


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
    ap.add_argument("outdir")
    ap.add_argument("--thresholds", required=True)
    ap.add_argument("--emb", default="3ds")
    ap.add_argument("--piece-min", type=float, default=10)
    ap.add_argument("--max-min", type=float, default=None)
    ap.add_argument("--threads", type=int, default=4)
    a = ap.parse_args()
    ths = [float(x) for x in a.thresholds.split(",")]
    t0 = time.monotonic()
    sd = sherpa_onnx.OfflineSpeakerDiarization(config(a.emb, ths[0], a.threads))
    embedder = Embedder(EMBEDDERS[a.emb], a.threads)
    load_s = time.monotonic() - t0
    for th in ths:
        sd.set_config(config(a.emb, th, a.threads))

        def diarise(pcm):
            return [[r.start, r.end, r.speaker, None] for r in sd.process(pcm).sort_by_start_time()]

        out = {"candidate": f"S-pya-{a.emb}", "embedding": os.path.basename(EMBEDDERS[a.emb]),
               "threshold": th, "num_speakers": -1, "threads": a.threads, "start_epoch": START_EPOCH,
               "load_s": round(load_s, 3)}
        run_pieces(a.audio, a.piece_min, diarise, out, link_model=EMBEDDERS[a.emb], max_min=a.max_min,
                   embedder=embedder)
        d = os.path.join(a.outdir, f"S-pya-{a.emb}-t{th:g}")
        os.makedirs(d, exist_ok=True)
        save(out, os.path.join(d, f"{a.label}.p{a.piece_min:g}.json"))
        print(f"threshold {th}: {sum(len(p['speakers']) for p in out['pieces'])} piece speakers, "
              f"{out['run_s']:.0f}s", flush=True)


if __name__ == "__main__":
    main()
