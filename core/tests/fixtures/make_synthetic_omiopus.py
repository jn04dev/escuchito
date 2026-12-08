"""Generate the SYNTHETIC L1 acceptance fixture `synthetic-fs320.omiopus`.

Why synthetic: the L1 test proves the ported V2 opus DECODER stays byte-identical to
V1. libopus decode is deterministic C (not ML), so any valid Opus frames exercise the
port; no real speech is needed. This replaces a real ~3.2 s Omi recording (privacy) with
a deterministic tone + fixed-seed noise signal that gives the SAME committed byte-identity
guarantee and contains zero real audio.

Signal: 16 kHz mono PCM16, non-speech. A low-amplitude 220 Hz sine plus fixed-seed
(PCG64, seed 20260720) low-amplitude noise, 125 frames x 320 samples = 2.5 s.

Encode: system libopus (/opt/homebrew/opt/opus/lib/libopus.dylib) over ctypes, one
`opus_encode` per 320-sample (20 ms) frame at 16 kHz mono, OPUS_APPLICATION_AUDIO.
Frames are written verbatim into the omi-scribe container with a header matching the
real fixture: codec_id 21 (opus-fs320), version 1, frame_ms 20, sample_rate 16000.

The generator is committed for reproducibility, but the COMMITTED fixture bytes are what
the L1 test consumes: it is decode-determinism (libopus C), not encode-determinism, that
the guarantee rests on. Run:  python core/tests/fixtures/make_synthetic_omiopus.py
"""

import ctypes
from pathlib import Path

import numpy as np

# Import the V2 container writer / protocol constants from the core package.
_CORE = Path(__file__).resolve().parents[2]
import sys

if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

from escuchito_core.capture import protocol  # noqa: E402
from escuchito_core.capture.opus_container import OpusContainerWriter  # noqa: E402

LIBOPUS_PATH = "/opt/homebrew/opt/opus/lib/libopus.dylib"
OPUS_APPLICATION_AUDIO = 2049
CODEC_ID_OPUS_FS320 = 21  # matches protocol.CODEC_MAP and the real fixture header

SEED = 20260720
N_FRAMES = 125            # 125 * 20 ms = 2.5 s
SINE_HZ = 220.0
SINE_AMP = 3000          # well within int16, low amplitude
NOISE_AMP = 300          # fixed-seed dither, non-speech texture

OUT = Path(__file__).parent / "synthetic-fs320.omiopus"


def synth_pcm16() -> np.ndarray:
    """Deterministic non-speech PCM16 mono at 16 kHz."""
    n = N_FRAMES * protocol.SAMPLES_PER_FRAME
    t = np.arange(n, dtype=np.float64) / protocol.SAMPLE_RATE
    sine = SINE_AMP * np.sin(2.0 * np.pi * SINE_HZ * t)
    rng = np.random.default_rng(SEED)
    noise = rng.integers(-NOISE_AMP, NOISE_AMP + 1, size=n).astype(np.float64)
    pcm = np.clip(np.round(sine + noise), -32768, 32767).astype(np.int16)
    return pcm


def _load_encoder_lib() -> ctypes.CDLL:
    lib = ctypes.CDLL(LIBOPUS_PATH)
    lib.opus_encoder_create.restype = ctypes.c_void_p
    lib.opus_encoder_create.argtypes = [
        ctypes.c_int32, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
    ]
    lib.opus_encode.restype = ctypes.c_int32
    lib.opus_encode.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16), ctypes.c_int,
        ctypes.c_char_p, ctypes.c_int32,
    ]
    lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
    return lib


def encode_frames(pcm: np.ndarray) -> list[bytes]:
    lib = _load_encoder_lib()
    err = ctypes.c_int(0)
    enc = lib.opus_encoder_create(
        protocol.SAMPLE_RATE, protocol.CHANNELS, OPUS_APPLICATION_AUDIO, ctypes.byref(err)
    )
    if not enc or err.value != 0:
        raise RuntimeError(f"opus_encoder_create failed (err={err.value})")
    out_buf = (ctypes.c_char * 4000)()
    frames: list[bytes] = []
    try:
        fs = protocol.SAMPLES_PER_FRAME
        for i in range(N_FRAMES):
            chunk = np.ascontiguousarray(pcm[i * fs : (i + 1) * fs])
            ptr = chunk.ctypes.data_as(ctypes.POINTER(ctypes.c_int16))
            n = lib.opus_encode(enc, ptr, fs, out_buf, len(out_buf))
            if n <= 0:
                raise RuntimeError(f"opus_encode failed at frame {i} (n={n})")
            frames.append(bytes(out_buf[:n]))
    finally:
        lib.opus_encoder_destroy(enc)
    return frames


def main() -> None:
    pcm = synth_pcm16()
    frames = encode_frames(pcm)
    w = OpusContainerWriter(
        OUT,
        codec_id=CODEC_ID_OPUS_FS320,
        frame_ms=protocol.FRAME_MS,
        sample_rate=protocol.SAMPLE_RATE,
    )
    try:
        for f in frames:
            w.add_frame(f)
    finally:
        w.close()
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes, {len(frames)} frames)")


if __name__ == "__main__":
    main()
