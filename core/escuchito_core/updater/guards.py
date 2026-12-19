"""The two active-work guards an update swap must pass.

``update_blocked_from_app``: may the user's own click swap the app now? It refuses while
recording (open or paused), transcribing, syncing the pendant, pairing, checking devices,
emptying the pendant, with a model download or export job running (``BLOCKING_JOB_KINDS``;
exports run as the ``export`` job kind), with a command pending, or while a file import is
being staged (``import_claimed``).

``idle_blocked_reason``: may an install nobody asked for swap the app now? It is that guard
plus, while the worker is alive, the work it is about to pick up or is doing between the
states the manual guard reads: a segment ``captured`` and queued for transcription; a speaker
labelling job ``running`` or queued (``speakers.store.next_pending``: a ``pending``
recording the step would take now); the voiceprint step, or the clip cuts it makes first,
recorded as under way in ``meta`` (``speakers.voice_failures``).

The worker-side checks apply only while the worker process is running. Without a worker
nothing picks that work up, so it cannot be cut short; and a queue that cannot drain (a
worker that crashed for good, say) must not hold back the update that may fix it. The
manual guard's checks always apply.

Each guard reads the store from one SQLite snapshot; ``idle_blocked_reason``'s own snapshot
reads every segment state and import claim that means work again, so no state change between
the two is missed.

IMPORTS. Every import (a watched folder, a USB recorder, a Limitless pendant drain, a dropped
file, a re-transcription) goes through ``pipeline.ingest.WatchIngest``: it copies the file to
a private temporary file and hashes it, claims an ``ingest_files`` row (``queued``, no
recording yet), moves the copy into ``staging/``, then in one transaction makes the recording
(a ``captured`` segment) and marks the row ``copied``. From there the segment states cover the
work. ``copied`` itself is not read: a row stays ``copied`` after transcription until the
audio keep step or an expiry releases its staged copy, and for good when its transcription or
audio conversion failed or its import predates that release, so reading it would hold updates
back for good. Dropped files and re-transcriptions run as worker commands, which ``commands``
already covers from start to end; a watcher's or a drain's copy before the claim leaves no row
to read, and a swap that cuts it short only means the import runs again at the next start
(nothing is marked done before the recording is made, and the original is never changed).
Library index jobs (``library.fill``) commit each batch and resume at the next start, so they
never hold an update.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from ..app_metrics import _parse_timestamp, _stale_metric
from ..speakers import voice_failures

# Job kinds a swap must never interrupt and that are refused while it is handed off.
# ``export`` is the kind ``export.write`` submits; the method name is kept as well.
BLOCKING_JOB_KINDS = frozenset({"models.download", "export", "export.write"})

IMPORT_IN_PROGRESS = "Wait for file import to finish before installing update."
# How long after a ``queued`` claim's ``first_seen_at`` (stamped before the file is copied)
# it still counts as an import under way. A claim becomes a recording seconds after the copy,
# so an older one was left by a process stopped mid-import (only a watcher's start-up pass
# finishes or marks it), and must not hold updates back for good.
IMPORT_CLAIM_MAX_AGE_S = 3600.0


def import_claimed(conn, now: Optional[datetime] = None) -> bool:
    """Whether an import claimed in the last ``IMPORT_CLAIM_MAX_AGE_S`` has no recording yet."""
    now = now or datetime.now(timezone.utc)
    for (stamp,) in conn.execute("SELECT first_seen_at FROM ingest_files WHERE status = 'queued'"):
        claimed = _parse_timestamp(stamp)
        if claimed is not None and abs((now - claimed).total_seconds()) <= IMPORT_CLAIM_MAX_AGE_S:
            return True
    return False


def update_blocked_from_app(app: Any) -> Optional[str]:
    """Return a user-facing refusal reason if ``app`` must not swap/relaunch right now.

    Reads open sessions, active/transcribing segments, pending commands, and pendant sync
    state from ONE consistent SQLite snapshot so an active recording or worker job is never
    interrupted by an update swap.
    """
    if app._client_mode:
        return "Install updates from the desktop app."
    if app._claiming:
        return "Finish pairing your pendant before installing an update."
    if app.recognition.busy:
        return "Finish checking for devices before installing an update."
    if app.empty.active:
        return "Finish emptying your pendant before installing an update."
    if hasattr(app.jobs, "has_active_kinds") and app.jobs.has_active_kinds(BLOCKING_JOB_KINDS):
        return "Wait for active model downloads or exports to finish before installing an update."

    conn = app._conn()
    try:
        conn.execute("BEGIN DEFERRED")
        try:
            if conn.execute("SELECT 1 FROM sessions WHERE status='open' LIMIT 1").fetchone() is not None:
                return "Finish active recording before installing update."
            if (
                conn.execute(
                    "SELECT 1 FROM segments WHERE status IN ('recording', 'transcribing') LIMIT 1"
                ).fetchone()
                is not None
            ):
                return "Wait for active recording or transcription to finish before installing update."
            if conn.execute("SELECT 1 FROM commands WHERE done_at IS NULL LIMIT 1").fetchone() is not None:
                return "Wait for active recording or background task to finish before installing update."
            if import_claimed(conn):
                return IMPORT_IN_PROGRESS
            meta = dict(
                conn.execute(
                    "SELECT key, value FROM meta WHERE key IN "
                    "('device.sync_status','standby.presence','device.last_seen_at','device.claimed_at')"
                ).fetchall()
            )
        finally:
            if conn.in_transaction:
                conn.rollback()
    finally:
        conn.close()

    raw_sync = meta.get("device.sync_status")
    if raw_sync:
        try:
            sync_status = json.loads(raw_sync)
        except (ValueError, TypeError):
            sync_status = None
        if isinstance(sync_status, dict) and sync_status.get("state") in ("syncing", "preparing"):
            supervisor = app.children.get("supervisor")
            supervisor_dead = supervisor.poll() is not None if supervisor is not None else not app._client_mode
            presence = meta.get("standby.presence", "unknown")
            claimed_at = _parse_timestamp(meta.get("device.claimed_at"))
            last_seen_at = _parse_timestamp(meta.get("device.last_seen_at"))
            if claimed_at is not None and last_seen_at is not None and last_seen_at < claimed_at:
                last_seen_at = None
            connected = presence in {"connected", "standby", "capturing"} and not supervisor_dead
            if connected and (
                last_seen_at is None
                or not 0 <= (datetime.now(timezone.utc) - last_seen_at).total_seconds() <= 60
            ):
                connected = False
            stamp = _parse_timestamp(sync_status.get("updated_at"))
            if not _stale_metric(1, stamp, connected, claimed_at):
                return "Wait for pendant sync to finish before installing update."
    return None


TRANSCRIPTION_QUEUED = "Waiting for queued recordings to be transcribed."
SPEAKERS_BUSY = "Waiting for speaker labelling to finish."
VOICEPRINTS_BUSY = "Waiting for voice matching to finish."


def _worker_alive(app: Any) -> bool:
    worker = getattr(app, "children", {}).get("worker")
    return worker is not None and worker.poll() is None


def _step_running(conn, key: str) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    try:
        data = json.loads(row[0]) if row and row[0] else {}
    except (ValueError, TypeError):
        return False
    return isinstance(data, dict) and isinstance(data.get("running"), dict)


def idle_blocked_reason(app: Any) -> Optional[str]:
    """Why an automatic install must wait now, or None when the app is fully idle."""
    reason = update_blocked_from_app(app)
    if reason:
        return reason
    if not _worker_alive(app):
        return None
    # Imported here, not at the top: the speaker store loads numpy (through the diarizer), and
    # the release scripts import this package with a plain python3 to sign the manifest.
    from ..speakers import store as speaker_store

    conn = app._conn()
    try:
        conn.execute("BEGIN DEFERRED")
        try:
            # Every segment state that means work is read again in this one snapshot, so a
            # segment moving from one state to the next between the manual guard's snapshot
            # and this one (captured -> transcribing, recording -> captured) is still seen.
            if conn.execute("SELECT 1 FROM sessions WHERE status = 'open' LIMIT 1").fetchone() is not None:
                return "Finish active recording before installing update."
            if conn.execute("SELECT 1 FROM segments WHERE status IN ('recording', 'transcribing') "
                            "LIMIT 1").fetchone() is not None:
                return "Wait for active recording or transcription to finish before installing update."
            if import_claimed(conn):
                return IMPORT_IN_PROGRESS
            if conn.execute("SELECT 1 FROM segments WHERE status = 'captured' LIMIT 1").fetchone() is not None:
                return TRANSCRIPTION_QUEUED
            if speaker_store.running(conn) or speaker_store.next_pending(conn) is not None:
                return SPEAKERS_BUSY
            if _step_running(conn, voice_failures.STATE) or _step_running(conn, voice_failures.CUT_STATE):
                return VOICEPRINTS_BUSY
        finally:
            if conn.in_transaction:
                conn.rollback()
    finally:
        conn.close()
    return None
