"""Bounded, local audio decoding for file ingest.

The ingest pipeline owns hashing and deduplication.  This module only supplies a
``FolderSource`` adapter whose private snapshot is always a canonical WAV, leaving
the watched original untouched.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .ingest import FsFolderSource


def find_ffmpeg() -> str:
    """Find ffmpeg bundled with the app first, then an operator-installed binary."""
    candidates = []
    env = os.environ.get("ESCUCHITO_FFMPEG")
    if env:
        candidates.append(Path(env))
    here = Path(__file__).resolve()
    bundle_root = Path(getattr(sys, "_MEIPASS", ""))
    candidates.extend((
        bundle_root / "bin" / "ffmpeg",
        Path(sys.executable).resolve().parent / "bin" / "ffmpeg",
        here.parents[2] / "bin" / "ffmpeg",
        here.parents[3] / "bin" / "ffmpeg",
    ))
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    if getattr(sys, "frozen", False):
        raise FileNotFoundError("The bundled audio decoder is missing. Reinstall Escuchito.")
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise FileNotFoundError("ffmpeg is required to ingest audio files")


def decode_to_wav(source: Path, destination: Path, *, ffmpeg: str | None = None) -> None:
    """Decode ``source`` into 16 kHz mono PCM16 WAV, with bounded subprocess IO."""
    executable = ffmpeg or find_ffmpeg()
    destination.parent.mkdir(parents=True, exist_ok=True)
    cmd = [executable, "-nostdin", "-v", "error", "-y", "-i", str(source),
           "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(destination)]
    try:
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                       timeout=300, text=True)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()[-1000:]
        raise RuntimeError(f"ffmpeg could not decode {source.name}: {detail}") from exc
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"ffmpeg timed out decoding {source.name}") from exc


class DecodingFolderSource(FsFolderSource):
    """Folder source preserving original bytes; decode happens at ASR claim time."""

    def __init__(self, watch_dir, staging_dir, *, ffmpeg: str | None = None):
        super().__init__(watch_dir, staging_dir)
        self.ffmpeg = ffmpeg

    # Inherit copy_to_temp: the ingest hash and staged bytes must identify the original.


class PreparedDecodedAudio:
    def __init__(self, path: Path):
        self.wav_path = path

    def delete(self) -> None:
        try:
            self.wav_path.unlink()
        except FileNotFoundError:
            pass


def prepare_decoded_audio(source: str | Path, staging_dir: str | Path,
                          *, ffmpeg: str | None = None) -> PreparedDecodedAudio:
    fd, raw = tempfile.mkstemp(prefix=".asr-decode-", suffix=".wav", dir=staging_dir)
    os.close(fd)
    destination = Path(raw)
    try:
        decode_to_wav(Path(source), destination, ffmpeg=ffmpeg)
    except Exception:
        try:
            destination.unlink()
        except FileNotFoundError:
            pass
        raise
    return PreparedDecodedAudio(destination)
