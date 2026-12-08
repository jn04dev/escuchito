"""Crash-safe file/row transitions for gated and failed quarantines.

This is the database-backed sibling of
``capture.device_sync.manifest``. Both envelopes use ``schema`` and an explicit
``state``, and both require size plus SHA-256 evidence before an irreversible
action. The stores differ deliberately: gate intents live in the frozen
``meta`` table, while destructive device pulls use filesystem sidecars. Gated
and failed audio deliberately share this one intent envelope and reconciler.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

from ..capture.device_sync.manifest import FINALIZED, sha256_file
from ..db.tx import require_autocommit
from ._rowutil import value as _row_value
from .quarantine import (
    PARTIAL_PREFIX,
    RESERVATION_PREFIX,
    QuarantineCopy,
    QuarantineKind,
    _contains,
    _directory_flags,
    _fd_contains,
    _open_quarantine_dir,
    _require_named_directory,
    _same_file,
    quarantine_dir,
)
from .quarantine_recovery import (
    reconcile_delete_tombstones,
    scavenge_abandoned_reservations,
    scavenge_partial_copies,
)


log = logging.getLogger(__name__)

GATED_SOURCE = "omi_offline"
# The segment statuses a GATED transition may originate from. See _parse_intent.
GATED_SOURCE_STATUSES = ("captured", "transcribing")
GATE_INTENT_PREFIX = "junk_gate.transition."
INTENT_SCHEMA = 1


@dataclass(frozen=True)
class GateTransitionIntent:
    """A finalized quarantine copy plus the guarded row transition it permits.

    The historical class and ``gated_path`` names remain for compatibility with
    persisted gate intents. ``kind`` discriminates the shared failed caller.
    """

    key: str
    segment_id: int
    source_path: Path
    gated_path: Path
    size_bytes: int
    sha256: str
    rms_score: Optional[float]
    threshold: Optional[float]
    withheld_reason: Optional[str]
    quarantined_at: str
    kind: QuarantineKind = QuarantineKind.GATED
    source_status: str = "captured"
    source_error: Optional[str] = None
    error: Optional[str] = None


@dataclass(frozen=True)
class GateReconciliation:
    completed: tuple[int, ...]
    rolled_back: tuple[int, ...]
    unresolved: tuple[str, ...]


@dataclass(frozen=True)
class GateRow:
    """Only the segment columns needed by the pure reconcile classifier."""

    source: str
    status: str
    media_path: Optional[Path]
    error: Optional[str] = None


@dataclass(frozen=True)
class Forward:
    update_row: bool


@dataclass(frozen=True)
class Rollback:
    update_row: bool


@dataclass(frozen=True)
class Unresolved:
    reason: str


ReconcileDecision = Union[Forward, Rollback, Unresolved]


def classify(
    intent: GateTransitionIntent,
    copy_exists: bool,
    source_exists: bool,
    row: GateRow,
) -> ReconcileDecision:
    """Classify file and row evidence without SQLite or filesystem access."""
    captured = (
        row.source == GATED_SOURCE
        and row.status == "captured"
        and row.media_path == intent.source_path
    )
    gated = (
        row.source == GATED_SOURCE
        and row.status == "gated"
        and row.media_path == intent.gated_path
    )
    if copy_exists:
        if captured:
            return Forward(update_row=True)
        if gated:
            return Forward(update_row=False)
        return Unresolved("durable copy conflicts with segment row")
    if not source_exists:
        return Unresolved("neither a durable copy nor the original is available")
    if gated:
        return Rollback(update_row=True)
    if captured:
        return Rollback(update_row=False)
    return Unresolved("original exists but segment row has an unexpected state")


def _classify_failed(
    intent: GateTransitionIntent,
    copy_exists: bool,
    source_exists: bool,
    row: GateRow,
) -> ReconcileDecision:
    source = (
        row.status == intent.source_status
        and row.media_path == intent.source_path
    )
    failed = row.status == "failed" and row.media_path == intent.gated_path
    if copy_exists:
        if source:
            return Forward(update_row=True)
        if failed:
            return Forward(update_row=False)
        return Unresolved("durable failed copy conflicts with segment row")
    if not source_exists:
        return Unresolved("neither a durable failed copy nor the original is available")
    if failed:
        return Rollback(update_row=True)
    if source:
        return Rollback(update_row=False)
    return Unresolved("original exists but failed segment row has an unexpected state")


def _classify_transition(
    intent: GateTransitionIntent,
    copy_exists: bool,
    source_exists: bool,
    row: GateRow,
) -> ReconcileDecision:
    if intent.kind is QuarantineKind.GATED:
        return classify(intent, copy_exists, source_exists, row)
    return _classify_failed(intent, copy_exists, source_exists, row)


def _require_autocommit(conn: sqlite3.Connection, transition: str) -> None:
    """Retained as a thin alias: this module is imported for it in several places, and
    the canonical implementation now lives in db.tx next to immediate_transaction."""
    require_autocommit(conn, transition)


def _require_intent_store(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
    ).fetchone()
    if row is None:
        raise RuntimeError(
            "meta table is required for crash-consistent quarantine intents"
        )


def _copy_digest(copied: QuarantineCopy) -> str:
    evidence_path = copied.evidence_path
    digest = sha256_file(evidence_path)
    if evidence_path.stat().st_size != copied.size_bytes:
        raise OSError(f"quarantine copy size changed before intent: {evidence_path}")
    return digest


def _new_gate_intent(
    segment_id: int,
    copied: QuarantineCopy,
    *,
    withheld_reason: str,
    source_status: str = "captured",
    rms_score: Optional[float] = None,
    threshold: Optional[float] = None,
    error: Optional[str] = None,
) -> GateTransitionIntent:
    """Build gated-quarantine evidence for a segment whose audio is being withheld.

    EVERY gated transition carries a ``withheld_reason``. Measurements are OPTIONAL
    diagnostics beside it: a scored gate records what it measured, a construction-based
    one (FR-57 ambient containment) measured nothing and records nothing.

    [AMENDED 2026-08-31, and this REPLACES the scored-XOR-construction rule that stood
    here from 3f83f1e. The XOR was not wrong about evidence, it was wrong about REASONS:
    it made the reason and the measurement alternatives, so a SCORED gate had nowhere to
    say why. The consequence was not theoretical. FR-9 is the scored gate and the
    dominant quarantine population, and it left the reason column NULL by construction,
    so FR-61's renderer printed the exact occasion it was written for -- a 290 s real
    conversation -- as "[QUARANTINED (audio retained ..., 290s)]" with no reason at all.
    The fix is a required field rather than a looser validator: `withheld_reason` is not
    optional, so no gate can be added that forgets to say why, which is the property the
    XOR was reaching for. The thing the XOR genuinely protected against is unchanged and
    still enforced below: a gate that measured NOTHING must not fabricate a score to
    satisfy a validator, so the score/threshold pair stays all-or-nothing.]

    The reason travels IN the envelope, which is what makes it survive a crash: the
    reconciler replays the envelope, so anything written outside it is lost on the
    forward-roll.
    """
    if not withheld_reason or not withheld_reason.strip():
        raise ValueError("a gated transition must record why the audio is withheld")
    if source_status not in GATED_SOURCE_STATUSES:
        raise ValueError(
            f"a gated transition may only originate from {GATED_SOURCE_STATUSES}, "
            f"got {source_status!r}"
        )
    if (rms_score is None) != (threshold is None):
        raise ValueError("gated evidence needs both rms_score and threshold, or neither")
    # THE WRITER MUST REFUSE WHAT THE READER REFUSES, or an intent is written that can
    # never be parsed back and the crash it exists for cannot be recovered.
    if rms_score is not None and (
        not math.isfinite(rms_score)
        or not math.isfinite(threshold)
        or rms_score < 0
        or rms_score > threshold
    ):
        raise ValueError("gated measurement must be finite with 0 <= rms_score <= threshold")
    digest = _copy_digest(copied)
    return GateTransitionIntent(
        key=f"{GATE_INTENT_PREFIX}{segment_id}.{uuid.uuid4().hex}",
        segment_id=segment_id,
        source_path=copied.source,
        gated_path=copied.path,
        size_bytes=copied.size_bytes,
        sha256=digest,
        rms_score=None if rms_score is None else float(rms_score),
        withheld_reason=withheld_reason,
        source_status=source_status,
        threshold=None if threshold is None else float(threshold),
        quarantined_at=copied.quarantined_at.isoformat(),
        error=error,
    )


def _new_failed_intent(
    segment_id: int,
    copied: QuarantineCopy,
    *,
    source_status: str,
    source_error: Optional[str],
    error: Optional[str],
) -> GateTransitionIntent:
    """Build failed-quarantine evidence using the shared transition envelope."""
    if copied.kind is not QuarantineKind.FAILED:
        raise ValueError("failed transition requires a failed quarantine copy")
    if not source_status:
        raise ValueError("failed transition requires the source row status")
    digest = _copy_digest(copied)
    return GateTransitionIntent(
        key=f"{GATE_INTENT_PREFIX}{segment_id}.{uuid.uuid4().hex}",
        segment_id=segment_id,
        source_path=copied.source,
        gated_path=copied.path,
        size_bytes=copied.size_bytes,
        sha256=digest,
        rms_score=None,
        withheld_reason=None,
        threshold=None,
        quarantined_at=copied.quarantined_at.isoformat(),
        kind=QuarantineKind.FAILED,
        source_status=source_status,
        source_error=source_error,
        error=error,
    )


def _intent_json(intent: GateTransitionIntent) -> str:
    return json.dumps(
        {
            "schema": INTENT_SCHEMA,
            "state": FINALIZED,
            "segment_id": intent.segment_id,
            "source_path": str(intent.source_path),
            "gated_path": str(intent.gated_path),
            "size_bytes": intent.size_bytes,
            "sha256": intent.sha256,
            "rms_score": intent.rms_score,
            "threshold": intent.threshold,
            "withheld_reason": intent.withheld_reason,
            "quarantined_at": intent.quarantined_at,
            "kind": intent.kind.value,
            "source_status": intent.source_status,
            "source_error": intent.source_error,
            "error": intent.error,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _legacy_withheld_reason(payload: dict) -> Optional[str]:
    """Read ``withheld_reason``, deriving one ONLY for a genuinely legacy envelope.

    ``withheld_reason`` became mandatory on 2026-08-31 while ``INTENT_SCHEMA`` stayed at
    1, so every gated intent written by the preceding implementation lacks the field. A
    reader that simply required it would report those permanently invalid rather than
    forward-rolling them, stranding a crash-surviving intent and leaving duplicate source
    and quarantine files behind it.

    THE DERIVATION IS DELIBERATELY NARROWER THAN "no reason, so guess one", and the first
    version of it was not. [Corrected 2026-08-31, 5th Codex round. That version derived
    from any truthy ``error`` even when measurements were also present, fell through to
    the scored branch on an empty-string ``error``, and treated a PRESENT-but-empty
    ``withheld_reason`` as legacy. All three are envelopes the old scored-XOR-construction
    validator REJECTED, so the accommodation was admitting shapes no historical writer
    could legally produce and forward-rolling them into a real quarantine transition. A
    compatibility path must reproduce the old contract exactly, not relax it: it exists to
    read what was written, and nothing else was ever written.]

    So: derive only when the key is ABSENT, only from `captured`, and only for the two
    shapes that writer could produce. An explicitly present ``withheld_reason`` is
    current-format and is returned as-is, empty or not, for the current validator to
    accept or refuse; that boundary belongs there, not here.

    ONE DELIBERATE INEXACTNESS, stated because the paragraph above would otherwise
    overclaim. The historical validator accepted any non-empty ``error`` string, including
    a whitespace-only one, and the current validator strips before checking, so such an
    envelope derives a reason and is then refused. It is not resurrected, for two reasons.
    No historical WRITER could produce it: the only construction-based caller passed the
    ``STANDBY_AMBIENT`` constant. And a whitespace reason would render as
    ``[QUARANTINED:  (...)]``, which is the reasonless line FR-61 exists to eliminate, so
    admitting it would defeat the requirement to satisfy a validator no longer in use.
    This path reproduces every envelope any historical writer WROTE, which is narrower
    than every envelope the historical validator would have TOLERATED.
    """
    if "withheld_reason" in payload:
        return payload["withheld_reason"]

    # A legacy envelope may only claim the ORIGIN the legacy writer could produce.
    # `transcribing` post-dates the field entirely (the FR-9 gate moved after ASR in the
    # same change that added it), so an absent-reason envelope claiming it is not legacy:
    # it is a current envelope that lost a field, and deriving for it would forward-roll
    # a corrupted intent as though it were historical.
    if payload.get("source_status", "captured") != "captured":
        return None

    error = payload.get("error")
    score, threshold = payload.get("rms_score"), payload.get("threshold")
    scored = score is not None and threshold is not None
    unmeasured = score is None and threshold is None

    # CONSTRUCTION-BASED: a non-empty string error and NO measurement.
    if isinstance(error, str) and error and unmeasured:
        return error
    # SCORED: both measurements present and NO error.
    if error is None and scored:
        return (f"low audio energy: max windowed RMS {float(score):.0f} "
                f"at or below {float(threshold):.0f}")
    # Anything else was never legally written. Leave it reasonless so the validator
    # refuses it and a human sees it, rather than inventing evidence for it.
    return None


def _parse_intent(key: str, value: str) -> GateTransitionIntent:
    payload = json.loads(value)
    # Valid JSON is not necessarily an OBJECT. A stored `[]` or scalar would raise
    # AttributeError on .get(), which is not caught by reconcile_gate_intents' per-intent
    # ValueError handler -- so ONE malformed row aborted the entire reconciliation pass
    # and every later intent went unprocessed.
    if not isinstance(payload, dict):
        raise ValueError(f"gate intent is not a JSON object in {key}")
    if payload.get("schema") != INTENT_SCHEMA:
        raise ValueError(f"unsupported gate intent schema in {key}")
    if payload.get("state") != FINALIZED:
        raise ValueError(f"gate intent is not finalized in {key}")
    try:
        kind = QuarantineKind(payload.get("kind", QuarantineKind.GATED.value))
    except ValueError as exc:
        raise ValueError(f"invalid quarantine kind in {key}") from exc
    rms_score = payload.get("rms_score")
    threshold = payload.get("threshold")
    intent = GateTransitionIntent(
        key=key,
        segment_id=int(payload["segment_id"]),
        source_path=Path(payload["source_path"]),
        gated_path=Path(payload["gated_path"]),
        size_bytes=int(payload["size_bytes"]),
        sha256=str(payload["sha256"]),
        rms_score=float(rms_score) if rms_score is not None else None,
        withheld_reason=_legacy_withheld_reason(payload),
        threshold=float(threshold) if threshold is not None else None,
        quarantined_at=str(payload["quarantined_at"]),
        kind=kind,
        source_status=str(payload.get("source_status", "captured")),
        source_error=payload.get("source_error"),
        error=payload.get("error"),
    )
    if not intent.source_path.is_absolute() or not intent.gated_path.is_absolute():
        raise ValueError(f"gate intent paths must be absolute in {key}")
    if (
        intent.size_bytes < 0
        or len(intent.sha256) != 64
        or any(character not in "0123456789abcdef" for character in intent.sha256)
    ):
        raise ValueError(f"invalid quarantine copy evidence in {key}")
    if intent.kind is QuarantineKind.GATED:
        # TWO legal origins since the FR-9 gate moved after transcription (2026-08-31).
        # `captured` is the pre-ASR origin (FR-57 ambient containment, which decides from
        # presence windows and needs no transcript); `transcribing` is the post-ASR origin
        # (the FR-9 transcript gate, which by definition holds the claim while it judges).
        # Enumerated rather than widened to "any status": these two are the only points in
        # the lifecycle where a gate runs, and a gated transition out of `transcribed` or
        # `failed` would be quarantining audio whose transcript already published.
        if intent.source_status not in GATED_SOURCE_STATUSES:
            raise ValueError(f"invalid gated decision evidence in {key}")
        # THE READER MUST ENFORCE EXACTLY WHAT THE WRITER ACCEPTS. `_new_gate_intent`
        # requires a non-empty `withheld_reason` and accepts measurements as an OPTIONAL
        # all-or-nothing pair, so that is the shape checked here.
        #
        # [AMENDED 2026-08-31 with FR-59. This block previously enforced scored XOR
        # construction-based. That rule made a reason and a measurement ALTERNATIVES, and
        # since FR-9 is the scored gate it left the dominant quarantine population with no
        # reason at all -- which FR-61's renderer then printed as an empty parenthesis on
        # the very occasion it was written for. A required reason is a stronger guarantee
        # than the XOR was, because no gate can now be added that forgets to say why.]
        #
        # THE THRESHOLD ENVELOPE IS SPEC FR-59: a ruled threshold is finite and >= 0.
        # `junk_gate._ruled_threshold` and `decide_rms` both accept >= 0. Zero is legal
        # because it is a real decision, not a degenerate one: `decide_rms` gates on
        # `score <= threshold` and scores are non-negative, so threshold=0 gates exactly
        # digital silence.
        #
        # THERE IS NO SEPARATE THRESHOLD COMPARISON, deliberately. The checks below state
        # the envelope in full: `0 <= rms_score` and `rms_score <= threshold` together
        # imply `threshold >= 0`. The deleted `threshold <= 0` line flip-flopped across
        # four gate rounds; as `<= 0` it wrongly rejected the legal zero threshold, and as
        # `< 0` it was dead. It is gone rather than flipped a fifth time.
        #
        # WHAT THE OLD XOR GENUINELY PROTECTED IS KEPT: a gate that measured NOTHING must
        # not fabricate a score to satisfy a validator, so the pair stays all-or-nothing
        # and a construction-based gate carries neither half.
        if not intent.withheld_reason or not str(intent.withheld_reason).strip():
            raise ValueError(f"gated evidence must say why in {key}")
        if intent.error is not None and not isinstance(intent.error, str):
            raise ValueError(f"invalid gated error evidence in {key}")
        if (intent.rms_score is None) != (intent.threshold is None):
            raise ValueError(f"partial gated measurement in {key}")
        if intent.rms_score is not None and (
            not math.isfinite(intent.rms_score)
            or not math.isfinite(intent.threshold)
            or intent.rms_score < 0
            or intent.rms_score > intent.threshold
        ):
            raise ValueError(f"invalid gated decision evidence in {key}")
    elif (
        intent.rms_score is not None
        or intent.threshold is not None
        or not intent.source_status
        or (
            intent.source_error is not None
            and not isinstance(intent.source_error, str)
        )
        or (intent.error is not None and not isinstance(intent.error, str))
    ):
        raise ValueError(f"invalid failed transition evidence in {key}")
    return intent


def _rollback(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        return
    try:
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError:
        pass


def _commit_gate_transition(
    conn: sqlite3.Connection, intent: GateTransitionIntent
) -> None:
    """Atomically record the intent and guarded captured-to-gated row CAS."""
    if intent.kind is not QuarantineKind.GATED:
        raise ValueError("gate transition requires gated intent evidence")
    _commit_transition(conn, intent)


def _commit_failed_transition(
    conn: sqlite3.Connection, intent: GateTransitionIntent
) -> None:
    """Atomically record the intent and guarded source-to-failed row CAS."""
    if intent.kind is not QuarantineKind.FAILED:
        raise ValueError("failed transition requires failed intent evidence")
    _commit_transition(conn, intent)


def _commit_transition(
    conn: sqlite3.Connection, intent: GateTransitionIntent
) -> None:
    _require_autocommit(conn, "quarantine transition")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            (intent.key, _intent_json(intent)),
        )
        if intent.kind is QuarantineKind.GATED:
            cur = conn.execute(
                "UPDATE segments SET status='gated', media_path=?, "
                "rms_score=?, threshold=?, error=?, withheld_reason=? "
                "WHERE id=? AND status=? AND source='omi_offline'",
                (
                    str(intent.gated_path),
                    intent.rms_score,
                    intent.threshold,
                    intent.error,
                    intent.withheld_reason,
                    intent.segment_id,
                    intent.source_status,
                ),
            )
            action = "RMS gate"
        else:
            cur = conn.execute(
                "UPDATE segments SET status='failed', media_path=?, "
                "error=COALESCE(?, error) WHERE id=? AND status=? AND media_path=?",
                (
                    str(intent.gated_path),
                    intent.error,
                    intent.segment_id,
                    intent.source_status,
                    str(intent.source_path),
                ),
            )
            action = "failed quarantine"
        if cur.rowcount != 1:
            raise RuntimeError(
                f"segment {intent.segment_id} changed while {action} was applied"
            )
        conn.execute("COMMIT")
    except BaseException:
        _rollback(conn)
        raise


def _clear_gate_intent(conn: sqlite3.Connection, intent: GateTransitionIntent) -> None:
    _require_autocommit(conn, "quarantine intent clear")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM meta WHERE key=?", (intent.key,))
        conn.execute("COMMIT")
    except BaseException:
        _rollback(conn)
        raise


def _durable_copy_exists(intent: GateTransitionIntent, directory=None) -> bool:
    """Require the finalized copy's recorded size and SHA-256."""
    if intent.gated_path == intent.source_path or _same_file(
        intent.gated_path, intent.source_path
    ):
        return False
    if directory is None:
        try:
            return (
                not intent.gated_path.is_symlink()
                and intent.gated_path.is_file()
                and intent.gated_path.stat().st_size == intent.size_bytes
                and sha256_file(intent.gated_path) == intent.sha256
            )
        except OSError:
            return False
    if not directory.accepts(intent.gated_path):
        return False
    if intent.gated_path.name.startswith(PARTIAL_PREFIX):
        return False
    try:
        directory.require_stable()
        descriptor = os.open(
            intent.gated_path.name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory.descriptor,
        )
    except (OSError, ValueError):
        return False
    try:
        info = os.fstat(descriptor)
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_size == intent.size_bytes
            and sha256_file(os.dup(descriptor)) == intent.sha256
        )
    except OSError:
        return False
    finally:
        os.close(descriptor)


def _source_exists(intent: GateTransitionIntent) -> bool:
    try:
        return not intent.source_path.is_symlink() and intent.source_path.is_file()
    except OSError:
        return False


def _delete_original_after_commit(
    intent: GateTransitionIntent,
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
) -> None:
    """Hash-validate the copy and exact source object before source unlink."""
    with _open_quarantine_dir(
        app_support_root,
        intent.kind,
        vault_root=vault_root,
        create=False,
    ) as directory:
        if directory is None or not _durable_copy_exists(intent, directory):
            raise RuntimeError(
                "refusing to remove original without hash-valid quarantine copy: "
                f"{intent.gated_path}"
            )

    source_parent = intent.source_path.parent
    try:
        parent_fd = os.open(source_parent, _directory_flags())
    except FileNotFoundError:
        # A swept staging directory means the original is already absent.
        return
    vault_fd: Optional[int] = None
    try:
        vault = Path(vault_root).expanduser().resolve()
        if vault.exists():
            vault_fd = os.open(vault, _directory_flags())
            if _fd_contains(vault_fd, parent_fd):
                raise ValueError(
                    f"refusing to remove source inside vault: {intent.source_path}"
                )
        _require_named_directory(source_parent, parent_fd)
        try:
            source_fd = os.open(
                intent.source_path.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent_fd,
            )
        except FileNotFoundError:
            return
        try:
            info = os.fstat(source_fd)
            source_matches = (
                stat.S_ISREG(info.st_mode)
                and info.st_size == intent.size_bytes
                and sha256_file(os.dup(source_fd)) == intent.sha256
            )
        finally:
            os.close(source_fd)
        if not source_matches:
            raise RuntimeError(
                f"refusing to remove changed original: {intent.source_path}"
            )
        _require_named_directory(source_parent, parent_fd)
        os.unlink(intent.source_path.name, dir_fd=parent_fd)
        try:
            os.fsync(parent_fd)
        except OSError:
            if not source_parent.exists():
                return
            raise
        try:
            _require_named_directory(source_parent, parent_fd)
        except ValueError:
            if not source_parent.exists():
                return
            raise
    finally:
        if vault_fd is not None:
            os.close(vault_fd)
        os.close(parent_fd)


def _safe_intent_paths(
    intent: GateTransitionIntent, expected_gated: Path, vault: Path
) -> bool:
    same_parent = _same_file(intent.gated_path.parent, expected_gated)
    if not same_parent:
        same_parent = (
            not intent.gated_path.parent.exists()
            and not expected_gated.exists()
            and intent.gated_path.parent.absolute() == expected_gated.absolute()
        )
    if (
        not same_parent
        or intent.gated_path.name.startswith(PARTIAL_PREFIX)
        or intent.gated_path == intent.source_path
        or _same_file(intent.gated_path, intent.source_path)
    ):
        return False
    return not _contains(vault, intent.source_path)


def _transition_row(raw, kind: QuarantineKind) -> Optional[GateRow]:
    if raw is None:
        return None
    if kind is QuarantineKind.GATED:
        source = str(_row_value(raw, "source", 0))
        status = str(_row_value(raw, "status", 1))
        media = _row_value(raw, "media_path", 2)
        error = None
    else:
        source = ""
        status = str(_row_value(raw, "status", 0))
        media = _row_value(raw, "media_path", 1)
        error = _row_value(raw, "error", 2)
    return GateRow(
        source=source,
        status=status,
        media_path=Path(media) if media is not None else None,
        error=error,
    )


def _apply_reconcile_decision(
    conn: sqlite3.Connection,
    intent: GateTransitionIntent,
    serialized: str,
    copy_exists: bool,
    source_exists: bool,
    app_support_root: Union[str, Path],
    vault_root: Union[str, Path],
) -> Optional[ReconcileDecision]:
    """Re-read state under one lock and dispatch forward, rollback, or unresolved."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute(
            "SELECT value FROM meta WHERE key=?", (intent.key,)
        ).fetchone()
        if current is None or str(_row_value(current, "value", 0)) != serialized:
            conn.execute("ROLLBACK")
            return None
        if intent.kind is QuarantineKind.GATED:
            raw_row = conn.execute(
                "SELECT source, status, media_path FROM segments WHERE id=?",
                (intent.segment_id,),
            ).fetchone()
        else:
            raw_row = conn.execute(
                "SELECT status, media_path, error FROM segments WHERE id=?",
                (intent.segment_id,),
            ).fetchone()
        row = _transition_row(raw_row, intent.kind)
        if row is None:
            conn.execute("ROLLBACK")
            return Unresolved("intent references a missing segment")
        decision = _classify_transition(intent, copy_exists, source_exists, row)
        if isinstance(decision, Unresolved):
            conn.execute("ROLLBACK")
            return decision
        if isinstance(decision, Forward) and decision.update_row:
            if intent.kind is QuarantineKind.GATED:
                cur = conn.execute(
                    "UPDATE segments SET status='gated', media_path=?, "
                    "rms_score=?, threshold=?, error=?, withheld_reason=? "
                    "WHERE id=? AND status=? "
                    "AND source='omi_offline' AND media_path=?",
                    (
                        str(intent.gated_path),
                        intent.rms_score,
                        intent.threshold,
                        intent.error,
                        intent.withheld_reason,
                        intent.segment_id,
                        intent.source_status,
                        str(intent.source_path),
                    ),
                )
                action = "gate forward-roll"
            else:
                cur = conn.execute(
                    "UPDATE segments SET status='failed', media_path=?, "
                    "error=COALESCE(?, error) WHERE id=? AND status=? "
                    "AND media_path=?",
                    (
                        str(intent.gated_path),
                        intent.error,
                        intent.segment_id,
                        intent.source_status,
                        str(intent.source_path),
                    ),
                )
                action = "failed-quarantine forward-roll"
            if cur.rowcount != 1:
                raise RuntimeError(
                    f"segment {intent.segment_id} changed during {action}"
                )
        elif isinstance(decision, Rollback) and decision.update_row:
            if intent.kind is QuarantineKind.GATED:
                cur = conn.execute(
                    # error goes back with the status: a rollback restores the
                    # pre-transition row, and a 'captured' segment carrying the reason it
                    # was gated for would be read as a live routing decision.
                    "UPDATE segments SET status='captured', media_path=?, error=? "
                    "WHERE id=? AND status='gated' AND source='omi_offline' "
                    "AND media_path=?",
                    (
                        str(intent.source_path),
                        intent.source_error,
                        intent.segment_id,
                        str(intent.gated_path),
                    ),
                )
                action = "gate rollback"
            else:
                cur = conn.execute(
                    "UPDATE segments SET status=?, media_path=?, error=? "
                    "WHERE id=? AND status='failed' AND media_path=?",
                    (
                        intent.source_status,
                        str(intent.source_path),
                        intent.source_error,
                        intent.segment_id,
                        str(intent.gated_path),
                    ),
                )
                action = "failed-quarantine rollback"
            if cur.rowcount != 1:
                raise RuntimeError(
                    f"segment {intent.segment_id} changed during {action}"
                )
        if isinstance(decision, Forward):
            # The copy is revalidated at hash strength immediately before unlink.
            # If a crash follows the durable unlink but precedes COMMIT, SQLite
            # rolls back and retains the intent, so startup retries the forward roll.
            _delete_original_after_commit(
                intent,
                app_support_root,
                vault_root=vault_root,
            )
        # Forward row movement and intent clear commit atomically. Rollback row
        # movement and intent clear use the same atomic boundary.
        conn.execute(
            "DELETE FROM meta WHERE key=? AND value=?", (intent.key, serialized)
        )
        conn.execute("COMMIT")
        return decision
    except BaseException:
        _rollback(conn)
        raise


def reconcile_gate_intents(
    conn: sqlite3.Connection,
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
) -> GateReconciliation:
    """Resolve gated and failed startup intents using hash evidence."""
    _require_intent_store(conn)
    _require_autocommit(conn, "quarantine intent reconciliation")
    reconcile_delete_tombstones(conn, app_support_root, vault_root=vault_root)
    scavenge_partial_copies(app_support_root, vault_root=vault_root)
    vault = Path(vault_root).expanduser().absolute()
    raw_intents = conn.execute(
        "SELECT key, value FROM meta WHERE substr(key, 1, ?) = ? ORDER BY key",
        (len(GATE_INTENT_PREFIX), GATE_INTENT_PREFIX),
    ).fetchall()
    completed: list[int] = []
    rolled_back: list[int] = []
    unresolved: list[str] = []

    # Reclaim reservations abandoned BEFORE their intent committed. Deliberately after
    # the intent read and before the transitions run: the protected set must reflect
    # EVERY committed intent, or this deletes durable evidence a forward roll needs.
    # An unparseable intent contributes nothing to the set, so its reservation is
    # protected by being skipped here rather than by being understood -- the safe
    # direction, since an unreadable intent is exactly when guessing is worst.
    protected_reservations = set()
    for raw in raw_intents:
        try:
            parsed = _parse_intent(
                str(_row_value(raw, "key", 0)), str(_row_value(raw, "value", 1))
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
        protected_reservations.add(
            f"{RESERVATION_PREFIX}{parsed.gated_path.name}"
        )
        protected_reservations.add(parsed.gated_path.name)
    scavenge_abandoned_reservations(
        app_support_root, vault_root=vault_root, protected=protected_reservations
    )

    for raw in raw_intents:
        key = str(_row_value(raw, "key", 0))
        serialized = str(_row_value(raw, "value", 1))
        try:
            intent = _parse_intent(key, serialized)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            log.error("quarantine reconcile invalid intent key=%s error=%s", key, exc)
            unresolved.append(key)
            continue
        expected = quarantine_dir(
            app_support_root, intent.kind, vault_root=vault_root
        )
        if not _safe_intent_paths(intent, expected, vault):
            log.error(
                "quarantine reconcile refused unsafe paths key=%s source=%s "
                "destination=%s",
                key,
                intent.source_path,
                intent.gated_path,
            )
            unresolved.append(key)
            continue

        with _open_quarantine_dir(
            app_support_root,
            intent.kind,
            vault_root=vault_root,
            create=False,
        ) as directory:
            copy_exists = (
                directory is not None and _durable_copy_exists(intent, directory)
            )
        source_exists = _source_exists(intent)
        try:
            decision = _apply_reconcile_decision(
                conn,
                intent,
                serialized,
                copy_exists,
                source_exists,
                app_support_root,
                vault_root,
            )
        except BaseException as exc:
            # One bad intent must not abort reconciliation for every OTHER intent.
            # _apply_reconcile_decision raises on several paths, notably the genuine
            # TOCTOU between the unlocked copy_exists probe above and its
            # revalidation under the lock. Before this loop was extracted out of
            # junk_gate it caught, logged, and continued; the extraction dropped that
            # handler, so a single raise left every later intent unexamined and its
            # audio unreconciled. Retain this intent and keep going.
            log.error(
                "quarantine reconcile retained intent key=%s error=%s", key, exc
            )
            unresolved.append(key)
            continue
        if decision is None:
            continue
        if isinstance(decision, Unresolved):
            unresolved.append(key)
        elif isinstance(decision, Forward):
            completed.append(intent.segment_id)
        else:
            rolled_back.append(intent.segment_id)

    return GateReconciliation(
        tuple(completed), tuple(rolled_back), tuple(unresolved)
    )


reconcile_quarantine_intents = reconcile_gate_intents
