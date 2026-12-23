# Escuchito

A private, local-first macOS desktop recorder and transcription application for Bluetooth wearable pendants, microphones, USB voice recorders, and imported audio files.

Escuchito captures audio locally, transcribes and diarizes on device, and keeps searchable, speaker-labelled transcripts on your Mac. Audio, transcripts, and voiceprints stay on device. Nothing leaves the Mac except model downloads you start yourself and signed update checks, and there is no telemetry.

Escuchito 1.3.2 targets Apple Silicon Macs running macOS 26.0 or later, including 8 GB models: transcription and speaker labelling work on 10-minute pieces, and the whole app (window included) peaked at 817 MiB on a 3-hour recording with speakers, against a 1,024 MiB budget.

## Features

- **On-device speech transcription (`transcribe.cpp`):** Runs Parakeet Ultra Q8_0 locally, downloaded on demand outside the app bundle (no PyTorch dependency).
- **Speaker diarization (Nemotron 3 through `transcribe.cpp`, with `sherpa-onnx` as backup) and voice matching (`sherpa-onnx`):** Per-recording speaker labels with 5-second voice clips, People management, naming/merge/turn-move with Undo, a Voices to name queue with Dismiss, optional local voiceprint suggestions (off by default; while on, a voiceprint is kept for each named voice until removed, and for each unnamed one until it is dismissed or its recording goes to the Trash), and optional auto-matching with one-click Undo or Keep, which weighs how alike two voices are with how many recordings a person's voice is known from (off by default; an auto-match never adds to a saved voice until you choose Keep).
- **On-device summaries:** Uses Apple's built-in on-device model via the bundled `escuchito-summarize` helper, clearly flagging filtered, incomplete, refused, or unavailable states.
- **Multi-device capture and import:**
  - **Bluetooth wearables:** Omi CV 1 live BLE capture and fail-closed on-device storage sync, Omi DevKit 2 and OpenGlass live capture, multi-pendant switcher, Check pendant, Empty pendant, and factory-reset Limitless Pendant BLE flash-drain.
  - **Built-in microphone and file import:** Sidebar record controls, compact menu-bar panel, and drag-and-drop audio import.
  - **USB recorders and watched folders:** Volume-UUID-bound read-only import for USB mass-storage voice recorders and iCloud Drive watched folders (see [docs/MULTI-DEVICE-SETUP.md](docs/MULTI-DEVICE-SETUP.md)).
- **Kept audio and playback:** Recordings keep compressed HE-AAC audio for a configurable retention period (default 30 days) and play as a single timeline in the reader over Tauri's runtime asset protocol.
- **Library, logical days, and bilingual search:** Groups recordings by logical day and configurable day parts (default Morning 04:00, Afternoon 12:00, Evening 17:00, Night 22:00), with SQLite FTS5 full-text search understanding English and Spanish date phrases, people, and words.
- **Copy and atomic export:** Clean selection copy, per-turn copy, full-transcript copy, and Export in Markdown or plain text written via stage-then-atomic-move into your export folder (default `~/Documents/Escuchito`), never overwriting existing files.
- **Signed Ed25519 in-app auto-updater:** Checks signed release manifests over strict HTTPS, verifies Ed25519 signatures and archive SHA-256 digests, enforces anti-downgrade semver checks, refuses installation during active capture/sync/transcription, and swaps the app bundle cleanly on restart. By default it installs updates by itself once the app has been idle for 10 minutes (Settings, General).

## Architecture

Escuchito splits responsibilities between a thin native desktop shell and a frozen Python core communicating over line-delimited JSON-RPC 2.0 on stdio (zero listening network sockets):

| Path | Role |
|---|---|
| `core/` | Python 3.12 (arm64) core: BLE/mic/USB/watch capture, `transcribe.cpp` ASR and diarization, `sherpa-onnx` voiceprints and backup diarization, HE-AAC audio store, SQLite + FTS5 library, Apple summary runner, atomic export, signed Ed25519 updater, and JSON-RPC stdio server. Frozen via PyInstaller inside the app bundle. |
| `shell/` | Tauri v2 shell (`src-tauri/`) and plain ES-module UI (`ui/`): main window, compact menu-bar panel, runtime asset protocol scope, and EN/ES i18n dictionaries with zero npm runtime dependencies. |
| `build/` | Build, audio vendoring, PyInstaller freezing (`package_core.py`), macOS app/DMG packaging (`package_mac.py`), bundle verification (`bundle_check.py`), scratch runner (`run_scratch.py`), and sandbox profiles. |
| `scripts/` | Release staging (`stage-release.sh`), release publishing (`publish-release.sh`), version parity checker (`set_version.py`), and file-size guard. |
| `docs/` | Bilingual user guide ([docs/user-guide.md](docs/user-guide.md)), multi-device setup ([docs/MULTI-DEVICE-SETUP.md](docs/MULTI-DEVICE-SETUP.md)), design reference ([docs/design.md](docs/design.md)), and device status notes ([docs/device-status.md](docs/device-status.md)). |
| `RUNBOOK.md` | Build, signing, scratch isolation, upgrade/rollback procedures, and release key custody. |

## Releases and Forks

Pre-built signed macOS releases are published on the public release mirror repository `jn04dev/JN-App-Development` (referenced by `core/escuchito_core/updater/manifest.py` and `scripts/publish-release.sh`).

If you fork Escuchito and want to distribute your own builds:

- Override the release target repository via `ESCUCHITO_RELEASE_REPO=<owner/repo>` (or `--repo` on `scripts/stage-release.sh` / `scripts/publish-release.sh`).
- Override the update feed URL at runtime via `ESCUCHITO_UPDATE_FEED_URL` or update `DEFAULT_FEED_URL` and `TRUSTED_PUBLIC_KEYS` in `core/escuchito_core/updater/manifest.py` with your own Ed25519 public key.

## Development and Testing

Runs from source refuse to read or write the real user home (`~/Library/Application Support/escuchito`) or default export folder (`~/Documents/Escuchito`). Always use scratch directories (`ESCUCHITO_HOME` and `ESCUCHITO_TRANSCRIPTS_DIR`) during development.

### Setup (Apple Silicon macOS, Python 3.12 arm64)

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --require-hashes --no-deps -r core/requirements-engine.txt
.venv/bin/python -m pip install --require-hashes --no-deps -r core/requirements-test.txt
.venv/bin/python -m pip install -r core/requirements.txt
.venv/bin/python -m pip install -r core/requirements-build.txt
npm ci --prefix shell
```

### Run Tests

Core Python test suite:

```sh
PYTHONPATH=core .venv/bin/python -m unittest discover -s core/tests -t core
```

UI lint and tests (plain Node, zero runtime dependencies):

```sh
node shell/ui/lint.mjs
node --test "shell/ui/**/*.test.mjs"
```

To also run the UI-to-core conformance cross-checks against the Python core:

```sh
ESCUCHITO_CORE_PYTHON="$(pwd)/.venv/bin/python" node --test "shell/ui/**/*.test.mjs"
```

### Build macOS App Bundle

See [RUNBOOK.md](RUNBOOK.md) for vendoring audio binaries, freezing the Python core, packaging `Escuchito.app` and `.dmg`, scratch launch via `build/run_scratch.py`, and Ed25519 release signing.

## Privacy and Hard Rules

- Audio and app state live under `~/Library/Application Support/escuchito` and never enter a synced or shared folder.
- Zero network listening sockets in shipped processes.
- All dependencies are exact-pinned across `pip`, `cargo`, and `npm`.

## Security

See [SECURITY.md](SECURITY.md) for vulnerability reporting and security design details.

## License

MIT License. See [LICENSE](LICENSE).
