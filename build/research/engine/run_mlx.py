#!/usr/bin/env python3
"""Transcribe one WAV with the 0.2.x engine (`mlx_whisper`), exactly as 0.2.x calls it.

Usage (with the 0.2.x app's own environment, $RESEARCH_APP_PYTHON in README.md):
    run_mlx.py SRC_CORE_DIR AUDIO.wav OUT.json

SRC_CORE_DIR is the `core` folder of a read-only export of 0.2.x's source
($RESEARCH_APP_SRC; `5a743e6` or earlier): the 1.0.0 core has no MLX backend (ENG-1),
so this script refuses any other core, exit 2. Its MlxWhisperBackend is imported from
it and used unchanged: the same 25-45 s
quiet-point chunks, per-chunk language detection, condition_on_previous_text=False,
and the same drops of degenerate and repeated segments. The model loads inside the
first transcribe() call, so load time is not separable here (see cold start).
Output uses the same JSON shape as run_tcpp.py (segment times only).
"""
import json
import sys
import time
import wave

START_EPOCH = time.time()


def main():
    src_core, audio, out_path = sys.argv[1:4]
    sys.path.insert(0, src_core)
    try:
        from escuchito_core.asr.mlx_backend import MlxWhisperBackend
    except ModuleNotFoundError as exc:
        if exc.name != "escuchito_core.asr.mlx_backend":
            raise  # the backend is there; something it imports is not
        print(f"run_mlx.py: {src_core} has no MLX backend; give the core folder of an export of "
              f"0.2.x's source (5a743e6 or earlier)", file=sys.stderr)
        sys.exit(2)

    with wave.open(audio, "rb") as w:
        audio_s = w.getnframes() / w.getframerate()
    backend = MlxWhisperBackend()
    backend.load()
    t1 = time.monotonic()
    result = backend.transcribe(audio)
    run_s = time.monotonic() - t1
    out = {"model": backend.name, "audio": audio, "audio_s": audio_s, "language_arg": None,
           "mode": "app chunks 25-45 s", "timestamps": "segment", "start_epoch": START_EPOCH,
           "first_result_epoch": time.time(), "load_s": None, "run_s": round(run_s, 3),
           "languages": [result.language], "errors": [],
           "segments": [[s.start, s.end, s.text] for s in result.segments], "words": [],
           "text": result.text}
    with open(out_path, "w") as f:
        json.dump(out, f, ensure_ascii=False)
    print(f"{audio_s:.1f}s audio in {run_s:.1f}s, language={result.language}", flush=True)


if __name__ == "__main__":
    main()
