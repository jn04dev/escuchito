# Toolchain lock (plan task 2)

Recorded 2026-09-10. Installed and confirmed on the Mac mini (M4, Apple Silicon).

| Tool | Version | Location | Notes |
|------|---------|----------|-------|
| Rust (rustc) | 1.97.0 (2026-07-07) | shims at `/opt/homebrew/opt/rustup/bin` | host `aarch64-apple-darwin`. Installed via `brew install rustup` + `rustup default stable`. |
| Cargo | 1.97.0 (2026-06-30) | same keg bin | |
| rustup | 1.29.0 | `/opt/homebrew/bin/rustup` (linked) | toolchains under `~/.rustup` |
| PyInstaller | 6.21.0 | `<venv>/bin/pyinstaller` | arm64 build venv (python 3.12.13). Deps pinned in `core/requirements-build.txt`. |
| Python (build venv) | 3.12.14 arm64 | `<venv>` | matches the arm64 py3.12 constraint |
| Node | 26.8.1 | `/opt/homebrew/bin/node` | pre-existing |
| npm | 11.19.0 | `/opt/homebrew/bin/npm` | paired with Node 26.8.1 |
| pnpm | 11.5.2 | pre-existing | |
| Tauri CLI | 2.11.4 | `shell/node_modules/@tauri-apps/cli` | per-project `@tauri-apps/cli` devDependency, not global. |

## Gotchas that bit us (carry into build scripts and future sessions)

1. **Avoid x86_64/Rosetta shells.** `brew` refuses ("Cannot install under Rosetta 2 in ARM default prefix") and toolchain installers pick the wrong arch. Prefix arch-sensitive commands with `arch -arm64` (brew, rustup-init). Confirm any produced binary/venv with `platform.machine() == arm64`, never `uname`/`arch` output.
2. **brew rustup is keg-only for the compiler shims.** Only `rustup` links into `/opt/homebrew/bin`; `rustc`/`cargo` live in `/opt/homebrew/opt/rustup/bin` and are NOT on the default PATH. Build scripts must prepend it.
3. **PyInstaller is venv-local by design** (not global). Invoke as `<venv>/bin/pyinstaller`.

## Canonical PATH prefix for Escuchito build sessions

```
export PATH="/opt/homebrew/opt/rustup/bin:/opt/homebrew/bin:/usr/local/bin:$HOME/Library/pnpm/bin:$PATH"
```

Interactive shells need `/opt/homebrew/opt/rustup/bin` on `PATH` for `cargo`/`rustc` (`tauri dev`).
