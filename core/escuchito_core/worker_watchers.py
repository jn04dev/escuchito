"""Background ingest watcher threads started by the worker role.

Extracted from ``worker.py`` so watch folders (recursive, audio-filtered,
iCloud-safe) and opt-in USB Mass-Storage volume watchers share one clean home
while keeping ``worker.py`` under its file-size baseline.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import List

from .capture.usb_volumes import UsbVolumeIngest
from .pipeline.audio_tree import (
    AudioTreeFolderSource,
    extract_file_recorded_at,
    infer_watch_source_detail,
)
from .pipeline.ingest import PriorityWorkQueue, WatchIngest


def _run_ingest_watcher(paths, folder: str, stop: threading.Event) -> None:
    """Own the SQLite connection inside one recursive audio-filtered watcher thread."""
    from .db import open_db

    conn = open_db(paths.store)
    try:
        watch_path = Path(folder).expanduser()
        source = AudioTreeFolderSource(watch_path, paths.staging_dir, recursive=True)
        watcher = WatchIngest(
            conn,
            PriorityWorkQueue(),
            source,
            source_detail=infer_watch_source_detail(watch_path),
            timestamp_extractor=extract_file_recorded_at,
            recorded_time_source="file_mtime",
        )
        watcher.run(stop)
    finally:
        conn.close()


def _run_usb_watcher(paths, recorders, stop: threading.Event) -> None:
    """Own the SQLite connection inside the opt-in USB volume watcher thread."""
    from .db import open_db

    conn = open_db(paths.store)
    try:
        watcher = UsbVolumeIngest(conn, PriorityWorkQueue(), paths.staging_dir, recorders)
        watcher.run(stop)
    finally:
        conn.close()


def start_watchers(paths, settings, stop: threading.Event) -> List[threading.Thread]:
    """Start all configured folder and USB recorder watcher threads."""
    threads: List[threading.Thread] = []
    for folder in list(getattr(settings, "watch_folders", ())):
        thread = threading.Thread(
            target=_run_ingest_watcher,
            args=(paths, folder, stop),
            name="escuchito-ingest",
            daemon=True,
        )
        thread.start()
        threads.append(thread)

    recorders = [
        dict(r) for r in getattr(settings, "usb_recorders", ())
        if r.get("enabled", True)
    ]
    if recorders:
        thread = threading.Thread(
            target=_run_usb_watcher,
            args=(paths, recorders, stop),
            name="escuchito-usb-ingest",
            daemon=True,
        )
        thread.start()
        threads.append(thread)
    return threads
