# Escuchito RUNBOOK

Operational procedures for building, testing, signing releases, upgrading, and rolling back on Apple Silicon macOS. Windows packaging remains future roadmap work.

## Toolchain

Exact-pinned versions of Rust, Node, PyInstaller, Tauri CLI (`2.11.4`), and Python (`3.12` arm64) are recorded in `build/toolchain.lock.md`. Verify Python architecture with `platform.machine() == "arm64"`.

## Platform

Apple Silicon Mac running macOS 26.0 or later. Apple Intelligence on-device summaries require a compatible Mac with Apple Intelligence enabled; transcription, diarisation, playback, search, and export run locally regardless.

## Real-home guard and scratch isolation (PD-5)

Escuchito 1.0.0 includes a built-in guard (`core/escuchito_core/real_home_guard.py`) that refuses to read or write the real home (`~/Library/Application Support/escuchito`) or default export folder (`~/Documents/Escuchito`), including symlinks, hard-links, and case or Unicode variants, unless BOTH hold:

1. The process is a PyInstaller frozen build (`sys.frozen` is true), AND
2. `escuchito_core.__version__` is a plain `N.N.N` release version (for example `1.0.0`, with no `-dev`, `rc`, or local suffix).

No environment variable disables this guard. Every run from source (unit tests, `python -m escuchito_core`, debug builds with `ESCUCHITO_DEV_PYTHON`) is refused on the real home at every version.

Rules for every development run, debug build, or acceptance test:

- Always set both `ESCUCHITO_HOME` and `ESCUCHITO_TRANSCRIPTS_DIR` to disjoint scratch directories (never put `ESCUCHITO_TRANSCRIPTS_DIR` inside `ESCUCHITO_HOME`).
- Launch packaged builds during testing strictly through `python3 build/run_scratch.py`, which enforces scratch paths and redirects `HF_HUB_CACHE` to a scratch copy so the real model cache is untouched.
- Never start a second instance with the production pendant's device claim, and never re-pair a production pendant during testing.
- When rehearsing a migration on a copied store, remove the device claim from the copied SQLite database and rewrite `transcripts_dir` in the copied `settings.json` to a scratch folder beside the scratch home, then read both back before any launch (a persisted `transcripts_dir` overrides `ESCUCHITO_TRANSCRIPTS_DIR`).

## Build and package (macOS)

Prepare an isolated arm64 Python 3.12 virtual environment outside the production checkout using the four pinned requirement files:

```sh
python3.12 -m pip install -r core/requirements.txt
python3.12 -m pip install --require-hashes --no-deps -r core/requirements-engine.txt
python3.12 -m pip install -r core/requirements-build.txt
# For tests only (never shipped in the app):
python3.12 -m pip install --require-hashes --no-deps -r core/requirements-test.txt
```

Build vendored audio tools, freeze the core, verify the bundle, and package the signed `.app` and `.dmg`:

```sh
npm ci --prefix shell
<venv>/bin/python build/vendor_audio.py
<venv>/bin/python build/package_mac.py
```

- Output artifact: `shell/src-tauri/target/release/bundle/macos/Escuchito.app` (and matching DMG).
- Binary compatibility (REL-1): `build/binary_compat.py` refuses any Mach-O file in the app that is not arm64 only or that needs a newer macOS than `LSMinimumSystemVersion` (26.0). `package_mac.py` runs it before the DMG and `stage-release.sh` before signing the manifest. A build Mac on a newer macOS can pick up libraries stamped for its own version (a package manager upgrade, a compiler default); such a library stops the core on older Macs, and the automatic updater would deliver it to every Mac. Check any app by hand with `python3 build/binary_compat.py <Escuchito.app>`.
- Idle memory (1.3.1): any long-lived thread that reaches Cocoa through PyObjC must drain an autorelease pool, or what each call returns is kept until the thread exits. The Bluetooth thread's event loop comes from `escuchito_core/objc_memory.py`, which drains one per pass; a polling thread wraps each poll in `objc_memory.autorelease_pool()`. `core/tests/test_supervisor_memory_soak.py` runs the real supervisor loop against bleak's CoreBluetooth code in both the fixed and the 1.3.0 shape and fails if the fixed one grows. For a longer soak, from `core/`: `PYTHONPATH=. <venv>/bin/python -m tests.soak_supervisor_memory --mode fixed --ticks 50000`.
- HTTPS trust (1.3.1): the frozen core bundles the build Mac's OpenSSL, whose default certificate paths sit under that Mac's package manager prefix and do not exist on a Mac without it; no CA bundle ships (`certifi` stays excluded). Every HTTPS caller in the core builds its context with `escuchito_core.tls.default_ssl_context()`, which falls back to the macOS root certificates at `/etc/ssl/cert.pem` and refuses rather than connect unverified; `build/frozen_runtime.py` also sets `SSL_CERT_FILE` to that file at start when the defaults are absent and the user set neither `SSL_CERT_FILE` nor `SSL_CERT_DIR`. A new HTTPS caller must use the same helper (`core/tests/test_tls.py` lists the callers). Build and test Macs have the package manager, so they never see the failure: `core/tests/test_tls.py` stands in for absent defaults, and `python3 build/smoke_tls.py --core <Escuchito.app>/Contents/Resources/core/escuchito-core --hide-openssl-defaults` checks a frozen build's update check and model downloads with the bundled OpenSSL's default paths refused by a sandbox profile (it needs the network; run it on a test Mac).
- Idle wakeups (1.3.2): the automatic updater (`escuchito_core/updater/auto.py`) sleeps until something is due rather than polling. With nothing to install it wakes once a day for the quiet update check (`AUTO_CHECK_INTERVAL_S`, 24 h; a check from Settings is never throttled) and does not open the database in between; it steps every 60 s (`STAGED_POLL_S`) only while an update waits to download or install. A settings change, a finished check, download or install, and the app stopping wake it at once. An import claimed in the last hour that has no recording yet (`ingest_files` `queued`) holds both the manual and the automatic install (`updater/guards.py`).
- Preserved bundle identifier (`PKG-2`): `com.escuchito.desktop`.
- Preserved local signing identity: `Escuchito Spike Self-Signed` (keeps macOS TCC microphone and Bluetooth permissions intact across upgrades).
- For shared Rust build caching during development, set `CARGO_TARGET_DIR` to a single scratch folder rather than one `target/` per worktree, and verify at least 10 GiB free disk space before building.

## Installing 1.0.0 over 0.2.10

Never reset setup or pendant pairing as part of an upgrade. Follow these steps in order:

1. **Confirm idle state:** Verify no live recording is in progress and no transcription job is running.
2. **Take an external pre-upgrade backup:** Without running the source core against the real home, back up `~/Library/Application Support/escuchito/escuchito.sqlite3` using `sqlite3 ... ".backup '<backup-dir>/escuchito.sqlite3'"`, and copy `settings.json` and the pendant identity record to the same backup folder outside `<home>`.
3. **Record the SAT-32 integrity manifest:** Compute and save SHA-256 content hashes of every file in `~/Library/Application Support/escuchito/library/` and a reference set of previously exported transcripts.
4. **Quit 0.2.10 cleanly:** Quit Escuchito from the menu bar and confirm both `worker` and `supervisor` child processes have exited.
5. **Preserve the 0.2.10 app:** Move the installed `Escuchito.app` aside into a versioned backup folder and keep its 0.2.10 DMG installer.
6. **Install 1.0.0 everywhere 0.2.10 was installed:** Check both `/Applications/Escuchito.app` and `~/Applications/Escuchito.app` and replace every installed copy with the 1.0.0 bundle.
7. **Verify signature and launch:** Run `codesign --verify --deep --strict /Applications/Escuchito.app`, then launch 1.0.0.
8. **First-start migration and automatic backup (MIG-1):**
   - On first start, the frozen 1.0.0 core automatically backs up the v5 database and `settings.json` to `~/Library/Application Support/escuchito/backups/before-1.0.0/` before migrating to schema v6 and running the library index fill job.
   - **Write-lock behaviour:** The automatic `before-1.0.0` backup holds the SQLite write lock (`BEGIN IMMEDIATE`) across the entire backup so no concurrent write can split the snapshot.
   - **Existing backup folder and full-disk safety:** If `<home>/backups/before-1.0.0/` already holds a valid backup, Escuchito leaves it untouched and does not overwrite it; move any old `before-1.0.0/` folder aside before upgrading if you want a fresh automatic backup. If that path exists but is not a usable backup, migration stops (`UnusableBackup`) and leaves it alone; move it aside and start again. If the disk fills or directory sync fails during backup, migration stops cleanly without modifying the database.
9. **Verify the upgraded profile:** Confirm macOS does not re-prompt for microphone or Bluetooth permissions, the paired pendant and nickname remain intact, recording counts match the rehearsal, `<home>/backups/before-1.0.0/` exists, the one-time 1.0.0 notice displays once, and all hashes in the step 3 manifest still match.

## Rollback to 0.2.10 (MIG-6)

0.2.10 refuses to start with a 1.0.0 `settings.json` (unknown settings keys are rejected by `settings.py`). To roll back cleanly:

1. Quit Escuchito 1.0.0 and confirm `worker` and `supervisor` have exited.
2. Restore `escuchito.sqlite3` and `settings.json` from `~/Library/Application Support/escuchito/backups/before-1.0.0/` (or from the external backup taken in step 2 of the upgrade) into `~/Library/Application Support/escuchito/`.
3. Remove any leftover `escuchito.sqlite3-wal` and `escuchito.sqlite3-shm` files beside the restored database so SQLite does not replay 1.0.0 WAL frames onto the v5 store.
4. Reinstall the preserved 0.2.10 `Escuchito.app` into `/Applications/Escuchito.app` (and any secondary location where it lived), verify its signature, and launch.

Recordings captured after upgrading to 1.0.0 are not contained in the pre-upgrade database backup; any transcripts exported during 1.0.0 remain in your export folder (`transcripts_dir`, default `~/Documents/Escuchito`).

## Updater keys, release publishing, and key recovery

Escuchito 1.2.0 ships a signed Ed25519 in-app auto-updater (`core/escuchito_core/updater/`) backed by `scripts/stage-release.sh` and `scripts/publish-release.sh`.

- **Default public release mirror:** `jn04dev/JN-App-Development` (rolling tag `escuchito-latest` and versioned tags `escuchito-v<VERSION>`). Forks can override the repository with `ESCUCHITO_RELEASE_REPO` (or `--repo`) and point clients at a custom feed with `ESCUCHITO_UPDATE_FEED_URL`.
- **Key generation (operator holds secret outside any repo):**
  ```sh
  mkdir -p ~/.config/escuchito && chmod 0700 ~/.config/escuchito
  openssl genpkey -algorithm ED25519 -out ~/.config/escuchito/release-signing-key
  chmod 0600 ~/.config/escuchito/release-signing-key
  ```
- **Custody:** Back up `~/.config/escuchito/release-signing-key` in at least two secure offline locations outside any repository or synced drive. Never commit private keys.
- **Public key pinning:** Add the 32-byte raw public key (base64) and its `ed25519-<sha256[:16]>` key ID to `TRUSTED_PUBLIC_KEYS` in `core/escuchito_core/updater/manifest.py`.
- **Staging and publishing:**
  ```sh
  ./scripts/publish-release.sh --notes "Release summary..." --dry-run
  ./scripts/publish-release.sh --notes "Release summary..."
  ```
- **Key recovery and rotation:** If a private key is lost, it cannot be regenerated. Ship a rotation update adding the new public key to `TRUSTED_PUBLIC_KEYS` signed by the old key while still available, or distribute a fresh installer containing the new pinned public key.
