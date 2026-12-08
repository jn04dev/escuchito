#!/usr/bin/env python3
"""Transcribe one WAV with a transcribe.cpp model and save the raw result as JSON.

Usage: run_tcpp.py MODEL.gguf AUDIO.wav OUT.json [--language en] [--piece-min 30]

- Audio must be 16 kHz mono PCM16 WAV. It is passed as float32 in [-1, 1].
- --language: forced language code; omitted means the model detects (language=None).
- --piece-min: cut the file into pieces of N minutes, one run() per piece, with times
  offset back to file time. Omitted means the whole file in one run() call.
- Times are asked at the finest kind the model offers (token for Parakeet, segment
  for Whisper). Segments and words are stored as [start_s, end_s, text].

Run it under measure.py, which adds nice, wall time and peak memory.
"""
import argparse
import json
import time
import wave

START_EPOCH = time.time()  # before the heavy imports, for cold start

import numpy as np
import transcribe_cpp as t

SAMPLE_RATE = 16000


def read_wav(path, start=0, count=None):
    with wave.open(path, "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SAMPLE_RATE, 1, 2):
            raise SystemExit(f"{path}: need 16 kHz mono PCM16")
        total = w.getnframes()
        w.setpos(start)
        raw = w.readframes(total - start if count is None else count)
    return total, np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("model")
    ap.add_argument("audio")
    ap.add_argument("out")
    ap.add_argument("--language", default=None)
    ap.add_argument("--piece-min", type=float, default=0)
    a = ap.parse_args()

    t0 = time.monotonic()
    model = t.Model(a.model)
    load_s = time.monotonic() - t0
    caps = model.capabilities
    session = model.session()
    stamps = caps.max_timestamp_kind  # "token" or "segment"

    with wave.open(a.audio, "rb") as w:
        total = w.getnframes()
    piece = int(a.piece_min * 60 * SAMPLE_RATE) if a.piece_min else total
    out = {"model": a.model.rsplit("/", 1)[-1], "audio": a.audio,
           "audio_s": total / SAMPLE_RATE, "language_arg": a.language,
           "mode": f"pieces-{a.piece_min:g}min" if a.piece_min else "whole",
           "timestamps": stamps, "start_epoch": START_EPOCH, "load_s": round(load_s, 3),
           "pieces": [], "segments": [], "words": [], "languages": [], "errors": []}

    for begin in range(0, total, piece):
        _, pcm = read_wav(a.audio, begin, min(piece, total - begin))
        offset = begin / SAMPLE_RATE
        t1 = time.monotonic()
        error = None
        try:
            r = session.run(pcm, language=a.language, timestamps=stamps)
        except (t.OutputTruncated, t.Aborted) as exc:  # OutputRepetition is a subclass
            error, r = f"{type(exc).__name__}: {exc}", exc.partial_result
        except t.TranscribeError as exc:
            error, r = f"{type(exc).__name__}: {exc}", None
        run_s = time.monotonic() - t1
        if "first_result_epoch" not in out:
            out["first_result_epoch"] = time.time()
        info = {"offset_s": offset, "audio_s": len(pcm) / SAMPLE_RATE,
                "run_s": round(run_s, 3), "error": error}
        if r is not None:
            info["timings"] = vars(r.timings) if hasattr(r.timings, "__dict__") else str(r.timings)
            info["language"] = r.language
            out.setdefault("piece_texts", []).append(r.text)
            out["languages"].append(r.language)
            out["segments"] += [[s.t0_ms / 1000 + offset, s.t1_ms / 1000 + offset, s.text]
                                for s in r.segments]
            out["words"] += [[x.t0_ms / 1000 + offset, x.t1_ms / 1000 + offset, x.text]
                             for x in r.words]
        if error:
            out["errors"].append(f"piece at {offset:.0f}s: {error}")
        out["pieces"].append(info)
        print(f"piece {offset:7.0f}s  {len(pcm) / SAMPLE_RATE:7.1f}s audio  {run_s:7.1f}s"
              + (f"  {error}" if error else ""), flush=True)
        del pcm

    out["run_s"] = round(sum(p["run_s"] for p in out["pieces"]), 3)
    out["text"] = " ".join(x.strip() for x in out.get("piece_texts", []))
    with open(a.out, "w") as f:
        json.dump(out, f, ensure_ascii=False)


if __name__ == "__main__":
    main()
