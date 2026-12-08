# shell

Tauri v2 shell: tray / menu-bar, the direction-C popover (ported to HTML/TS), the first-run wizard, preferences, and Health Check. Thin Rust glue only; product logic is TypeScript and the Python core. Updater and Windows packaging are roadmap work.

Talks to the core over line-delimited JSON-RPC 2.0 on stdio. Zero listening sockets.

The UI lives in `ui/` and is plain HTML, CSS, and ES modules with no npm runtime dependencies. `ui/index.html` is the Tauri entry point. It calls the thin native bridge through `window.__TAURI__.core.invoke` and listens for `core-event`; the core remains authoritative for capture, settings, queue state, transcript metadata, and health results.

For a browser-only syntax and translation check, run `node shell/ui/lint.mjs`. A missing native bridge is rendered as a connection error. The UI never fabricates capture, model benchmark, transcript, or health success.

The UI owns presentation only: direction-C recording controls, explicit mic/Omi source selection, recent transcript actions, import drop zone, queue state, settings, Health Check, and the resumable bilingual first-run wizard. Rust owns native pickers, reveal, drag-drop forwarding, process transport, and packaging.

The visual provenance and desktop adaptation are recorded in [docs/design.md](../docs/design.md):
the exact V1 mark, palette, literary wordmark, direction-C capture column, transcript
library, motion cycle, reduced-motion rule, and native template tray treatment.

## Running and packaging

During development, run the core from the repository's arm64 Python 3.12 environment and
start the Tauri shell with `pnpm tauri dev`. The production shell starts the bundled
`escuchito-core` executable with the `app` role; the core starts its worker and supervisor
only after onboarding consent. The shell never opens a socket and never substitutes fake
success when the native bridge or core is unavailable.

Build the frozen core with `<venv>/bin/python build/package_core.py` after the pinned build
environment and vendored binaries are present. The DMG and signing flow are documented in
`RUNBOOK.md`, but distribution signing and a Windows release have not been validated in
the current build.
