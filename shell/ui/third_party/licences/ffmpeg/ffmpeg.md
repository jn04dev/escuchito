# Bundled audio decoder

Escuchito ships one standalone macOS arm64 FFmpeg executable at
`build/vendor/ffmpeg/bin/ffmpeg`. The executable is built from the official
FFmpeg 9.0.1 source with LGPL-only configuration. It accepts local file input
for M4A/AAC and ALAC, MP3, WAV (including PCM 16/24/32-bit and float), FLAC,
Opus/Ogg, and AIFF (including big-endian PCM) and emits 16 kHz mono PCM16 WAV.
Network protocols, autodetection, GPL components,
nonfree components, and shared-library loading are disabled.

Source: https://ffmpeg.org/releases/ffmpeg-9.0.1.tar.xz

Source SHA256: `cf38e0e28c7e5605942c4a77755349b0145804a397af37eb1fb4c77cb237f635`

The configure line is encoded in `build/vendor_audio.py`. The build uses
`clang -target arm64-apple-macos13`, static FFmpeg libraries, and only the
`file` protocol. Verify with `ffmpeg -protocols` that no network protocol is
present, and with `file` or `otool -hv` that the output is arm64.

Run `python3 build/vendor_audio.py` to recreate both bundled artifacts. The
script requires the pinned arm64 Homebrew libopus 1.6.1 at
`/opt/homebrew/opt/opus/lib/libopus.dylib`, copies it, changes its install name,
ad hoc signs it, and strict-verifies it. It also ad hoc signs and strict-verifies
FFmpeg, and fails if either result is not arm64 or still links to Homebrew.

The bundled Opus runtime is `build/vendor/opus/libopus.dylib`, libopus 1.6.1,
BSD-3-Clause, with install name `@rpath/libopus.dylib`. Its source and license
metadata are in the adjacent `LICENSE.txt` and `VERSION.txt` files. The dylib
is loaded from the PyInstaller resource root or executable `bin` directory;
Homebrew is a development-only fallback and is never consulted by frozen code.
