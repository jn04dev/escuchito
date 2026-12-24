"""Escuchito core: capture (Omi BLE + mic + USB/watch), local ASR, speaker
diarisation, sessions/segments pipeline, publish, ingest, and signed auto-updater.
Ships frozen via PyInstaller inside the Tauri app, role-switched by argv
(app / supervisor / worker / cli)."""

__version__ = "1.3.3"
