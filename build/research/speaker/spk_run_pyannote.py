#!/usr/bin/env python3
"""Label speakers in one WAV with the sherpa-onnx pyannote-style pipeline; save turns as JSON.

Usage: spk_run_pyannote.py AUDIO.wav OUT.json --emb wes|tit|3ds [--threshold 0.5]
                           [--num-speakers N] [--piece-min N] [--threads 4] [--seg PATH]

- Segmentation: pyannote segmentation-3.0 (sherpa-onnx export, model.onnx).
- --emb: the voiceprint model used for clustering (and for piece linking).
- --threshold: FastClustering threshold, used when --num-speakers is not given.
- --num-speakers: give the true head count to the clustering instead of a threshold.
- --piece-min: run each N-minute piece on its own (speakers labelled "<piece>:<id>") and
  store one voiceprint per piece speaker from the same voiceprint model.
- Output turns: [start_s, end_s, speaker, null] in file time.

Run it under measure.py, which adds nice, wall time and peak memory.
"""
import argparse
import os
import sys
import time

START_EPOCH = time.time()  # before the heavy imports, for cold start
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sherpa_onnx  # noqa: E402

from spk_common import EMBEDDERS, SEGMENTATION  # noqa: E402
from spk_pieces import run_pieces, save  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("out")
    ap.add_argument("--emb", choices=sorted(EMBEDDERS), required=True)
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--num-speakers", type=int, default=-1)
    ap.add_argument("--piece-min", type=float, default=0)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--seg", default=SEGMENTATION)
    a = ap.parse_args()

    t0 = time.monotonic()
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=a.seg),
            num_threads=a.threads),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=EMBEDDERS[a.emb], num_threads=a.threads),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=a.num_speakers,
                                                    threshold=a.threshold),
        min_duration_on=0.3, min_duration_off=0.5)
    if not config.validate():
        raise SystemExit("invalid sherpa-onnx diarisation config")
    sd = sherpa_onnx.OfflineSpeakerDiarization(config)
    load_s = time.monotonic() - t0

    def progress(done, total):
        if total and (done == total or done % max(total // 10, 1) == 0):
            print(f"  chunks {done}/{total}", flush=True)
        return 0

    def diarise(pcm):
        result = sd.process(pcm, callback=progress).sort_by_start_time()
        return [[r.start, r.end, r.speaker, None] for r in result]

    out = {"candidate": f"S-pya-{a.emb}", "segmentation": os.path.basename(a.seg),
           "embedding": os.path.basename(EMBEDDERS[a.emb]), "threshold": a.threshold,
           "num_speakers": a.num_speakers, "threads": a.threads,
           "min_duration_on": 0.3, "min_duration_off": 0.5,
           "start_epoch": START_EPOCH, "load_s": round(load_s, 3)}
    run_pieces(a.audio, a.piece_min, diarise, out, link_model=EMBEDDERS[a.emb], link_threads=a.threads)
    save(out, a.out)


if __name__ == "__main__":
    main()
