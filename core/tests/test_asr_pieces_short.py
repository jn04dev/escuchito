"""A WAV whose header claims more audio than it holds is cut on what it holds (lane L33,
L05 row 27). A capture killed before it rewrote its header can leave one, and a retry
must not fail on it the same way each time."""
import struct
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from escuchito_core.asr import pieces
from escuchito_core.asr.backend import SAMPLE_RATE


def over_claiming_wav(path: Path, held_s: float, claimed_s: float) -> None:
    """A 16 kHz mono PCM16 WAV of ``held_s`` seconds of a quiet tone whose header says
    ``claimed_s``."""
    t = np.arange(int(held_s * SAMPLE_RATE)) / SAMPLE_RATE
    pcm = (np.sin(2 * np.pi * 220 * t) * 3000).astype("<i2").tobytes()
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        out.writeframes(pcm)
    data = bytearray(path.read_bytes())
    claimed = int(claimed_s * SAMPLE_RATE) * 2
    at = data.index(b"data") + 4
    data[at:at + 4] = struct.pack("<I", claimed)
    data[4:8] = struct.pack("<I", 36 + claimed)
    path.write_bytes(bytes(data))


class OverClaimingHeaderTest(unittest.TestCase):
    def test_the_pieces_cover_the_audio_the_file_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "killed.wav"
            over_claiming_wav(path, held_s=90.0, claimed_s=700.0)
            with wave.open(str(path), "rb") as w:
                self.assertEqual(w.getnframes(), 700 * SAMPLE_RATE)  # the header over-claims
            self.assertEqual(pieces.cuts(path), [(0, 90 * SAMPLE_RATE)])
            read = list(pieces.read(path))
            self.assertEqual([(p.offset_s, len(p.samples)) for p in read], [(0.0, 90 * SAMPLE_RATE)])


if __name__ == "__main__":
    unittest.main()
