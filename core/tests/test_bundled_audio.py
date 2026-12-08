from __future__ import annotations

import os
import platform
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

from escuchito_core.pipeline.decode import decode_to_wav


ROOT = Path(__file__).resolve().parents[2]
FFMPEG = ROOT / "build" / "vendor" / "ffmpeg" / "bin" / "ffmpeg"


@unittest.skipUnless(FFMPEG.is_file(), "bundled ffmpeg is not built")
class BundledAudioTests(unittest.TestCase):
    def test_is_arm64_and_file_protocol_only(self):
        self.assertIn("arm64", subprocess.check_output(["file", str(FFMPEG)], text=True))
        protocols = subprocess.check_output([str(FFMPEG), "-protocols"], text=True)
        self.assertIn("file", protocols)
        self.assertNotIn("http", protocols)
        self.assertNotIn("tcp", protocols)
        decoders = subprocess.check_output([str(FFMPEG), "-decoders"], text=True)
        for decoder in ("aac", "mp3", "flac", "opus", "pcm_s16le", "pcm_s16be"):
            self.assertIn(decoder, decoders)

    def test_wav_roundtrip_is_16khz_mono_pcm(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "input.wav"
            output = Path(raw) / "decoded.wav"
            with wave.open(str(source), "wb") as wav:
                wav.setnchannels(2)
                wav.setsampwidth(2)
                wav.setframerate(44100)
                wav.writeframes(b"\x00\x00\x00\x00" * 4410)
            decode_to_wav(source, output, ffmpeg=str(FFMPEG))
            with wave.open(str(output), "rb") as wav:
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getframerate(), 16000)
                self.assertEqual(wav.getsampwidth(), 2)
                self.assertGreater(wav.getnframes(), 0)


if __name__ == "__main__":
    unittest.main()
