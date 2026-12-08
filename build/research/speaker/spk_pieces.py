"""Piece loop shared by the two speaker runners.

Runs a diarise function over the whole file or over N-minute pieces, offsets times back
to file time, labels each piece's speakers "<piece>:<speaker>", and (in piece mode, when
an embedding model is given) stores one voiceprint per piece speaker from up to 60 s of
its solo speech in that piece, which the scorer uses to link speakers across pieces.
The voiceprint is the mean of embeddings of 10 s windows (a single 60 s pass through the
larger voiceprint models took over 1 GB of memory on its own).
"""
import json
import resource
import time

import numpy as np

from spk_common import SAMPLE_RATE, Embedder, gather, read_wav, solo_spans, wav_frames

VOICEPRINT_MAX_S = 60.0
VOICEPRINT_MIN_S = 1.0
VOICEPRINT_WINDOW_S = 10.0


def windowed_vec(embedder, samples):
    """Unit-length mean of the embeddings of consecutive 10 s windows (a last window
    under 2 s is dropped unless it is the only one)."""
    w = int(VOICEPRINT_WINDOW_S * SAMPLE_RATE)
    vecs = [embedder.vec(samples[a:a + w]) for a in range(0, len(samples), w)
            if len(samples[a:a + w]) >= 2 * SAMPLE_RATE or a == 0]
    m = np.mean(vecs, axis=0)
    return m / (np.linalg.norm(m) + 1e-12)


def run_pieces(audio, piece_min, diarise, out, link_model=None, link_threads=4, max_min=None,
               embedder=None):
    """diarise(pcm) -> list of [start_s, end_s, speaker, p] in piece time.
    max_min: use only the first N minutes of the file. embedder: reuse a loaded one."""
    total = wav_frames(audio)
    if max_min:
        total = min(total, int(max_min * 60 * SAMPLE_RATE))
    piece = int(piece_min * 60 * SAMPLE_RATE) if piece_min else total
    out.update({"audio": audio, "audio_s": total / SAMPLE_RATE,
                "mode": f"pieces-{piece_min:g}min" if piece_min else "whole",
                "link_model": link_model, "pieces": [], "turns": []})
    if embedder is None:
        embedder = Embedder(link_model, link_threads) if (piece_min and link_model) else None
    out["max_min"] = max_min
    for idx, begin in enumerate(range(0, total, piece)):
        pcm = read_wav(audio, begin, min(piece, total - begin))
        offset = begin / SAMPLE_RATE
        t1 = time.monotonic()
        turns = diarise(pcm)
        run_s = time.monotonic() - t1
        out.setdefault("first_result_epoch", time.time())
        tag = (lambda k: f"{idx}:{k}") if piece_min else (lambda k: str(k))
        turns = [[round(s + offset, 3), round(e + offset, 3), tag(k), p] for s, e, k, p in turns]
        info = {"offset_s": offset, "audio_s": len(pcm) / SAMPLE_RATE, "run_s": round(run_s, 3),
                "speakers": sorted({t[2] for t in turns})}
        if embedder is not None:
            t2 = time.monotonic()
            prints = {}
            for spk, spans in solo_spans([t[:3] for t in turns], min_s=0.5).items():
                samples, used = gather(pcm, spans, offset, VOICEPRINT_MAX_S)
                if used >= VOICEPRINT_MIN_S:
                    prints[spk] = {"solo_s": round(used, 1),
                                   "vec": [round(float(x), 5) for x in windowed_vec(embedder, samples)]}
            info["voiceprints"] = prints
            info["voiceprint_s"] = round(time.monotonic() - t2, 3)
        out["turns"] += turns
        out["pieces"].append(info)
        print(f"piece {idx} at {offset:7.0f}s: {len(turns)} turns, {len(info['speakers'])} speakers, "
              f"{run_s:.1f}s", flush=True)
        del pcm
    out["run_s"] = round(sum(p["run_s"] + p.get("voiceprint_s", 0) for p in out["pieces"]), 3)
    # high-water mark of resident memory, seen by the process itself (catches spikes that
    # fall between measure.py's 2-second footprint samples); macOS reports bytes
    out["max_rss_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2 ** 20, 1)
    return out


def save(out, path):
    with open(path, "w") as f:
        json.dump(out, f)
