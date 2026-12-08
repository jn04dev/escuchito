# core

Python 3.12 (arm64 on macOS) headless core. Ships frozen via PyInstaller onedir inside the Tauri app, role-switched by argv (supervisor / worker / cli).

Package `escuchito_core` (created in plan Phase 1). Claude lane owns this directory: the BLE/protocol port, the sessions/segments schema, and anything touching keys are Claude-only per the plan.

The arm64 macOS core is frozen with PyInstaller onedir and bundled inside the Tauri
application. Windows packaging remains roadmap work. See the repository build scripts
and `RUNBOOK.md` for the current build procedure.
