#!/usr/bin/env python3
"""Label a WAV English or Spanish in 10-second windows with the language-ID model.

Usage: run_langid.py LANGID.gguf AUDIO.wav OUT.json

Each window gets the model's choice restricted to en/es, the probability of that
choice, and `allowed_mass` (how much of the unrestricted probability fell on en+es;
low values suggest noise or another language). Windows quieter than an RMS floor
are still scored, and the RMS is stored so the scorer can set them aside.
"""
import json
import sys
import time
import wave

import numpy as np
import transcribe_cpp as t

WINDOW_S = 10
SAMPLE_RATE = 16000


def main():
    model_path, audio, out_path = sys.argv[1:4]
    with wave.open(audio, "rb") as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    model = t.Model(model_path)
    session = model.langid_session()
    n = WINDOW_S * SAMPLE_RATE
    windows = []
    t0 = time.monotonic()
    for begin in range(0, len(pcm), n):
        x = pcm[begin:begin + n].astype(np.float32) / 32768.0
        row = {"t0": begin / SAMPLE_RATE, "t1": (begin + len(x)) / SAMPLE_RATE,
               "rms": float(np.sqrt(np.mean(x ** 2)))}
        try:
            r = session.run(x, allowed=["en", "es"])
            row.update(code=r.code, p=round(r.candidates[0].p, 4),
                       allowed_mass=round(r.allowed_mass, 4))
        except t.InputTooShort:
            row.update(code=None)
        windows.append(row)
    out = {"audio": audio, "window_s": WINDOW_S, "run_s": round(time.monotonic() - t0, 2),
           "windows": windows}
    with open(out_path, "w") as f:
        json.dump(out, f)
    print(f"{len(windows)} windows in {out['run_s']}s", flush=True)


if __name__ == "__main__":
    main()
