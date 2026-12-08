#!/usr/bin/env python3
"""Label speakers in one WAV with Sortformer through transcribe.cpp; save turns as JSON.

Usage: spk_run_sortformer.py AUDIO.wav OUT.json [--model M.gguf] [--preset very_high_latency]
                             [--piece-min N] [--link-emb wes|tit|3ds] [--threads 0]

- Audio: 16 kHz mono PCM16 WAV, passed as float32 in [-1, 1].
- --preset: a SortformerDiarizeOptions preset ("default", "very_high_latency", ...).
- --piece-min: run each N-minute piece on its own (speakers labelled "<piece>:<id>");
  with --link-emb, store one voiceprint per piece speaker for linking (see spk_pieces).
- Output turns: [start_s, end_s, speaker, p] in file time.

Run it under measure.py, which adds nice, wall time and peak memory.
"""
import argparse
import os
import sys
import time

START_EPOCH = time.time()  # before the heavy imports, for cold start
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import transcribe_cpp as t  # noqa: E402

from spk_common import EMBEDDERS, SORTFORMER  # noqa: E402
from spk_pieces import run_pieces, save  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("out")
    ap.add_argument("--model", default=SORTFORMER)
    ap.add_argument("--preset", default="very_high_latency")
    ap.add_argument("--piece-min", type=float, default=0)
    ap.add_argument("--link-emb", choices=sorted(EMBEDDERS), default=None)
    ap.add_argument("--threads", type=int, default=0)
    a = ap.parse_args()

    t0 = time.monotonic()
    model = t.Model(a.model)
    load_s = time.monotonic() - t0
    info = model.diarize_info
    session = model.diarize_session(n_threads=a.threads) if a.threads else model.diarize_session()
    options = t.SortformerDiarizeOptions(preset=a.preset)

    def diarise(pcm):
        segs = session.run(pcm, family=options)
        return sorted([[s.t0_ms / 1000, s.t1_ms / 1000, s.speaker_id,
                        None if s.p != s.p else round(float(s.p), 3)] for s in segs])

    out = {"candidate": "S-sort", "model": os.path.basename(a.model), "preset": a.preset,
           "threads": a.threads or "auto (0)", "backend": str(getattr(model, "backend", "")),
           "diarize_info": {"sample_rate": info.sample_rate, "max_speakers": info.max_speakers},
           "start_epoch": START_EPOCH, "load_s": round(load_s, 3)}
    run_pieces(a.audio, a.piece_min, diarise, out,
               link_model=EMBEDDERS[a.link_emb] if a.link_emb else None)
    out["timings"] = str(session.timings)
    save(out, a.out)


if __name__ == "__main__":
    main()
