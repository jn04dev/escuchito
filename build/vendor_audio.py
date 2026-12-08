#!/usr/bin/env python3
"""Build the local, LGPL-only macOS audio decoder bundle.

The build intentionally uses only the system compiler and an official FFmpeg
source archive. It produces an arm64 executable even when invoked from an x86
shell on the Mac mini. Network access is disabled in the resulting binary by
enabling only the ``file`` protocol.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = Path(os.environ.get("ESCUCHITO_AUDIO_BUILD", "/private/tmp/escuchito-audio-build"))
SOURCE_URL = "https://ffmpeg.org/releases/ffmpeg-9.0.1.tar.xz"
SOURCE_SHA256 = "cf38e0e28c7e5605942c4a77755349b0145804a397af37eb1fb4c77cb237f635"
ARCHIVE = BUILD / "ffmpeg-9.0.1.tar.xz"
SOURCE = BUILD / "ffmpeg-9.0.1"
PREFIX = BUILD / "install"
OUT = ROOT / "build" / "vendor" / "ffmpeg" / "bin" / "ffmpeg"
OPUS_SOURCE = Path("/opt/homebrew/opt/opus/lib/libopus.dylib")
OPUS_OUT = ROOT / "build" / "vendor" / "opus" / "libopus.dylib"

CONFIGURE = (
    "./configure --prefix={prefix} --arch=arm64 --target-os=darwin "
    "--cc='clang -target arm64-apple-macos13' --disable-gpl --disable-nonfree "
    "--disable-autodetect --disable-network --disable-doc --disable-debug "
    "--disable-shared --enable-static --disable-everything --enable-protocol=file "
    "--enable-demuxer=mov,mp3,wav,flac,ogg,aiff "
    "--enable-decoder=aac,alac,mp3,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s24be,"
    "pcm_s32le,pcm_s32be,pcm_f32le,pcm_f32be,flac,opus "
    "--enable-parser=aac,mpegaudio,flac,opus --enable-muxer=wav "
    "--enable-encoder=pcm_s16le --enable-filter=aformat,aresample --enable-ffmpeg "
    "--extra-cflags='-mmacosx-version-min=13.0' "
    "--extra-ldflags='-mmacosx-version-min=13.0'"
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def replace_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.chmod(0o644)
        destination.unlink()
    shutil.copy2(source, destination)


def main() -> int:
    for tool in ("clang", "make", "codesign", "install_name_tool", "otool"):
        if shutil.which(tool) is None:
            raise SystemExit(f"required build tool is unavailable: {tool}")
    if not OPUS_SOURCE.is_file():
        raise SystemExit(
            f"pinned libopus source is unavailable at {OPUS_SOURCE}; "
            "install the exact arm64 Homebrew opus dependency before building"
        )
    BUILD.mkdir(parents=True, exist_ok=True)
    if not ARCHIVE.exists():
        print(f"downloading {SOURCE_URL}")
        urllib.request.urlretrieve(SOURCE_URL, ARCHIVE)
    actual = sha256(ARCHIVE)
    if actual != SOURCE_SHA256:
        raise SystemExit(f"FFmpeg SHA256 mismatch: expected {SOURCE_SHA256}, got {actual}")
    if not SOURCE.exists():
        with tarfile.open(ARCHIVE, "r:xz") as archive:
            archive.extractall(BUILD)
    # Reconfigure every invocation so the generated artifact always reflects this
    # recipe, even when a previous build used a different decoder list.
    subprocess.run(["make", "distclean"], cwd=SOURCE, check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(CONFIGURE.format(prefix=PREFIX), cwd=SOURCE, shell=True, check=True)
    subprocess.run(["make", "-j", str(os.cpu_count() or 2)], cwd=SOURCE, check=True)
    replace_file(SOURCE / "ffmpeg", OUT)
    OUT.chmod(0o755)
    replace_file(OPUS_SOURCE, OPUS_OUT)
    subprocess.run(["install_name_tool", "-id", "@rpath/libopus.dylib", str(OPUS_OUT)], check=True)
    for artifact in (OUT, OPUS_OUT):
        subprocess.run(["codesign", "--force", "--sign", "-", str(artifact)], check=True)
        subprocess.run(["codesign", "--verify", "--strict", str(artifact)], check=True)
    ffmpeg_info = subprocess.check_output(["file", str(OUT)], text=True)
    if "arm64" not in ffmpeg_info:
        raise SystemExit(f"FFmpeg is not arm64: {ffmpeg_info.strip()}")
    linked = subprocess.check_output(["otool", "-L", str(OPUS_OUT)], text=True)
    if "/opt/homebrew" in linked:
        raise SystemExit("bundled libopus still links to Homebrew")
    print(f"wrote {OUT}")
    print(f"wrote {OPUS_OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
