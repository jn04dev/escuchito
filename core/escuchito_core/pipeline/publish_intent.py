"""Durable publish intents: adopt a revealed-but-uncommitted transcript after a crash.

The database-backed sibling of this idea is ``pipeline.gated_transition``; the
filesystem-sidecar sibling is ``capture.device_sync.manifest``. This module is the
SECOND kind, and the reason is recorded below rather than left to be rediscovered.

Extracted from ``publish.py`` (which the intent machinery pushed past the 1000-line
limit), the same way ``quarantine_recovery`` was extracted from ``quarantine``. The
dependency runs ONE way: publish imports this, never the reverse.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Optional, Union

import logging

from ..capture.device_sync.manifest import sha256_file
from ..db.tx import immediate_transaction, require_autocommit
from ..fs_durability import Unsupported, fsync_directory
from ._timeutil import iso as _iso

log = logging.getLogger(__name__)

# Session statuses publish operates on. It lives HERE rather than in publish.py because
# both the projection and this reconciler gate on it and this is the lower layer; a
# duplicate constant a hundred lines from its twin is exactly the drift that produced
# the two opposite-contract _fsync_directory helpers.
PUBLISHABLE_SESSION_STATUSES = ("ended", "published")

# -- durable publish intent (closes the install -> COMMIT duplicate) -------------
#
# A FILESYSTEM SIDECAR, not a meta-table intent, and the choice is load-bearing.
# gated_transition's meta intents commit in the SAME transaction as their row change and
# only then perform the irreversible filesystem action. Publish cannot follow that shape:
# it REVEALS the transcript inside the transaction that stamps the row, which is what lets
# it hold ONE write lock across render -> stage -> stamp (the TOCTOU close that stops a
# concurrent retry publishing bytes the stamp no longer describes). A meta intent would
# have to COMMIT before the reveal, splitting that span in two and reopening exactly that
# window. A sidecar is durable independently of the transaction, so the locking invariant
# is untouched. Same reasoning capture.device_sync.manifest records for pull intents.
PUBLISH_INTENT_SCHEMA = 1
_INTENT_PREFIX = ".publish-intent-"
_INTENT_SUFFIX = ".json"


def publish_intent_path(staging_dir: Union[str, Path], session_id: int) -> Path:
    """The sidecar path for one session. Keyed by session id, so a retry REPLACES its
    own intent rather than accumulating one per attempt."""
    return Path(staging_dir).expanduser() / f"{_INTENT_PREFIX}{int(session_id)}{_INTENT_SUFFIX}"


def write_publish_intent(
    staging_dir: Union[str, Path],
    session_id: int,
    final: Path,
    digest: str,
    partial: bool,
) -> Path:
    """Durably record what publish is ABOUT to reveal, before revealing it.

    Written temp-then-``os.replace`` and fsync'd, so a crash observes a complete intent
    or none. The containing directory sync is SKIP-on-unsupported, matching publish's own
    policy rather than the drain's: on a platform that cannot express directory durability
    the intent may be lost, which degrades back to the pre-existing duplicate risk instead
    of refusing to publish at all. It is never used to authorise destroying anything, so
    RAISE would be the wrong trade here (contrast manifest.write_pull_intent, whose marker
    gates deleting the only on-device copy and therefore MUST raise)."""
    path = publish_intent_path(staging_dir, session_id)
    tmp = path.with_name(path.name + ".tmp")
    payload = {
        "schema": PUBLISH_INTENT_SCHEMA,
        "session_id": int(session_id),
        "final_path": str(final),
        "sha256": str(digest),
        "partial": bool(partial),
    }
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        fsync_directory(path.parent, on_unsupported=Unsupported.SKIP)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def clear_publish_intent(staging_dir: Union[str, Path], session_id: int) -> None:
    """Retire a resolved intent. Best-effort and idempotent: a surviving intent is
    re-resolved by reconciliation, so failing to remove one is never a correctness bug."""
    try:
        publish_intent_path(staging_dir, session_id).unlink(missing_ok=True)
    except OSError:
        pass


def _read_publish_intent(path: Path) -> Optional[dict]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema") != PUBLISH_INTENT_SCHEMA:
        return None
    if not payload.get("final_path") or not payload.get("sha256"):
        return None
    # session_id is validated HERE rather than at the int() call site. A sidecar carrying
    # a valid schema, final_path and sha256 but a missing or non-integer session_id used
    # to pass this gate and raise downstream, which (before per-intent isolation) aborted
    # the whole reconciliation loop. A payload that cannot identify its session is simply
    # not a usable intent.
    try:
        int(payload["session_id"])
    except (KeyError, TypeError, ValueError):
        return None
    return payload


def file_matches_digest(final: Path, digest: str) -> bool:
    """True when the file at ``path`` is byte-for-byte the content ``digest`` describes.

    PUBLIC because two modules need exactly this question: reconciliation asks it to
    decide whether an installed file may be adopted, and publish ownership asks it to
    decide whether a recorded path may be overwritten. It was private here and
    open-coded there, so the symlink and file-type rules existed in two places.
    """
    try:
        if final.is_symlink() or not final.is_file():
            return False
        return sha256_file(final) == digest
    except OSError:
        return False


def reconcile_publish_intents(conn, staging_dir: Union[str, Path], now=None) -> dict:
    """Resolve publish intents left by a crash, ADOPTING an orphaned transcript.

    This is what makes the module's convergence claim true. Publish reveals the file
    before it COMMITs, so a crash in that window leaves an installed transcript with
    ``transcript_path`` NULL. Without an intent the retry has no ownership evidence, finds
    the orphan occupying the name it wants, and uniquifies past it -- two transcripts, one
    permanently unreferenced, and the user sees a duplicate note.

    Three outcomes per intent, decided on HASH evidence, never on the name:

    * the row already carries the intent's EXACT path and digest -> the COMMIT landed;
      drop the intent.
    * otherwise, if the file at the recorded path hashes to the recorded digest -> ADOPT
      it: stamp path, digest and partial, and drop the intent.
    * anything else (no file, or a file that is not ours) -> nothing was revealed, or it
      was not ours to claim; drop the intent and let a normal re-publish proceed.

    Returns a summary rather than raising per-intent: a single unreadable sidecar must not
    stop the others from resolving.

    WIRED (Slice A unit 4, plan task 18). ``startup.role_startup`` calls this for the
    worker role via ``pipeline.recovery.reconcile_all``, in order and under the
    single-instance lock, and ``cli.main`` routes the ``worker`` argv role into
    ``role_startup`` (``worker.run_worker``), so it runs on every worker start. Same
    status as reconcile_gate_intents."""
    # AUTOCOMMIT REQUIRED, for the reason every sibling reconciler demands it. This stamps
    # a row and then UNLINKS the sidecar that is that row's only recovery evidence. Inside
    # a caller's transaction the stamp can still roll back while the unlink cannot, which
    # destroys the intent and leaves the orphan to be duplicated by the next publish --
    # exactly the failure this module exists to prevent.
    require_autocommit(conn, "publish intent reconciliation")
    staging = Path(staging_dir).expanduser()
    result = {"adopted": [], "discarded": [], "failed": []}
    if not staging.is_dir():
        return result
    now = now if now is not None else datetime.now().astimezone()
    for path in sorted(staging.glob(f"{_INTENT_PREFIX}*{_INTENT_SUFFIX}")):
        # PER-INTENT isolation. One malformed sidecar must never abort the loop and leave
        # every LATER intent unexamined, which would silently turn a single bad file into
        # unrecovered orphans across every other session. The function promises per-intent
        # recovery, so it has to actually be per-intent.
        try:
            payload = _read_publish_intent(path)
            if payload is None:
                path.unlink(missing_ok=True)
                continue
            session_id = int(payload["session_id"])
            row = conn.execute(
                "SELECT status, transcript_path, transcript_sha256 FROM sessions "
                "WHERE id=?",
                (session_id,),
            ).fetchone()
            final = Path(payload["final_path"])
            sha = str(payload["sha256"])
            # Did the COMMIT land? ONLY an exact (path, digest) match proves it. A
            # non-NULL transcript_path is NOT proof: a re-publish or partial heal
            # overwrites its OWN transcript, so after a failed COMMIT the row still holds
            # the PRIOR path and PRIOR digest while the file already holds the new bytes.
            # Reading that as "committed" discarded the intent, and the next publish then
            # saw a digest mismatch, judged the file NOT_OWNED and duplicated it -- this
            # module's whole purpose, defeated through the heal path rather than the
            # first-publish path.
            already_committed = (
                row is not None
                and row["transcript_path"] == str(final)
                and row["transcript_sha256"] == sha
            )
            if (
                row is not None
                and not already_committed
                and row["status"] in PUBLISHABLE_SESSION_STATUSES
                and file_matches_digest(final, sha)
            ):
                # COMPARE-AND-SET under the writer lock. The row read, the file hash and
                # the UPDATE used to be three separate autocommit statements, so another
                # connection could publish this session in between and have its NEWER
                # path, digest and partial flag silently overwritten with stale intent
                # data. The CAS pins the exact row state this decision was made against,
                # and the re-check inside the lock covers the destination changing after
                # it was hashed. IS rather than = because both compared columns are
                # nullable and NULL = NULL is not true in SQL.
                adopted = False
                with immediate_transaction(conn):
                    if file_matches_digest(final, sha):
                        cur = conn.execute(
                            "UPDATE sessions SET status='published', transcript_path=?, "
                            "transcript_sha256=?, partial=?, updated_at=? "
                            "WHERE id=? AND status=? "
                            "AND transcript_path IS ? AND transcript_sha256 IS ?",
                            (str(final), sha,
                             1 if payload.get("partial") else 0, _iso(now), session_id,
                             row["status"], row["transcript_path"],
                             row["transcript_sha256"]),
                        )
                        adopted = cur.rowcount == 1
                if adopted:
                    result["adopted"].append(session_id)
                    path.unlink(missing_ok=True)
                else:
                    # Losing the CAS is not a failure to recover: the state moved under
                    # us. RETAIN the intent so the next pass re-decides against fresh
                    # state, rather than destroying the only pointer to a possible orphan.
                    log.warning(
                        "publish intent %s lost its compare-and-set (the session changed "
                        "under reconciliation); retained for the next pass", path.name
                    )
                    result["failed"].append(path.name)
                continue
            result["discarded"].append(session_id)
            path.unlink(missing_ok=True)
        except Exception:
            # Left ON DISK deliberately: an intent we could not resolve is evidence, and
            # deleting it would discard the only pointer to a possible orphan.
            log.exception("publish intent %s could not be reconciled; skipping", path.name)
            result["failed"].append(path.name)
    return result

