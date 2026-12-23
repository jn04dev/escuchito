"""Schema versioning and migration for the Escuchito core store (plan task 11).

Implements ruling R14: migrations are forward-only and additive within a MINOR
series (new tables, new nullable-or-defaulted columns, new meta keys only). Every
binary MUST tolerantly open a store whose ``user_version`` is HIGHER than its own
newest migration, ignoring unknown structures and never rewriting them. A store
older than this binary's read floor is refused (the boundary that makes the
one-deep update restore safe) rather than silently corrupted. Breaking changes
require a MAJOR bump and a raised read floor.

``PRAGMA user_version`` carries the integer schema version.
"""
from __future__ import annotations

import os
import sqlite3
from importlib import resources
from pathlib import Path
from typing import Callable, Union

from ..real_home_guard import STORE_SIDE_FILES, refuse_real_home, release_build
from . import backup, migrate_v6, migrate_v7
from .tx import immediate_transaction

# The newest schema version this binary knows how to produce.
#
# FREEZE CONTRACT. Version 1 is UNRELEASED until this branch first merges to main;
# while unreleased, the base schema (schema.sql) is edited in place across branch
# commits rather than accreting migrations, because no store has ever been created
# from a shipped v1 (verified 2026-07-15: no persistent Escuchito store exists on
# disk; the app does not yet run). The MERGE that ships this code FREEZES v1's
# shape: from that point on, ANY schema change (new column, new constraint) MUST
# bump SCHEMA_VERSION to 2 and land a transactional v2 migration (see
# _apply_version), never an in-place edit to the v1 base schema. Two review gates
# flagged the in-place v1 edit as a store-migration hazard; it is safe ONLY under
# this unreleased precondition, which the merge ends.
#
# v2 (2026-07-21): first post-freeze additive migration. v1 shipped to main
# (Wave 1, 5dd8835) with segments.rms_score but WITHOUT segments.threshold, which
# FR-9 requires ("rms_score AND threshold retained on the row for tuning"). Because
# v1 is now frozen, the missing column is added by a transactional v2 migration
# (ALTER TABLE ... ADD COLUMN), never by editing the frozen v1 base schema.
#
# v3 (2026-07-22): sessions.transcript_sha256, the PER-FILE ownership evidence
# publish needs before it may overwrite. transcript_path alone proves only which
# NAME a session recorded; publish additionally proved the recorded PARENT was the
# same filesystem object as out_dir and then treated whatever currently occupied
# that basename as session-owned. A transcript that was deleted or moved, with an
# unrelated note later taking the name, was therefore destroyed by the next
# re-publish. Recording the published digest lets publish prove the file it is
# about to replace is the one it wrote (see pipeline.publish.classify_recorded_path).
#
# v6 (lane L02): the 1.0.0 data model of the rebuild spec's appendix A, in db/migrate_v6,
# after MIG-1's backup of the store and settings, in db/backup, taken under the write lock
# of the same transaction (see _apply_version).
#
# v7 (2026-12-23): what each voiceprint was made from, and a voiceprint for every voice,
# in db/migrate_v7. Additive.
SCHEMA_VERSION = 7

# The oldest ``user_version`` this binary can safely open. Bumped only on a MAJOR
# (breaking) schema change. A store below this is refused, not migrated.
READ_FLOOR = 1


class IncompatibleSchemaError(RuntimeError):
    """Raised when a store is older than this binary's read floor (R14 boundary)."""


def _base_schema_sql() -> str:
    return resources.files("escuchito_core.db").joinpath("schema.sql").read_text(encoding="utf-8")


def _base_schema(conn: sqlite3.Connection) -> None:
    """Version 1: create the base schema. Idempotent (schema.sql uses IF NOT
    EXISTS), so an interrupted first run self-heals on the next open."""
    conn.executescript(_base_schema_sql())


# version -> migration, every value a uniform callable taking the connection.
# Version 1 is the base schema. Additive migrations (v >= 2) append here as
# (N, callable) with N = SCHEMA_VERSION after bumping it; each MUST use
# ``conn.execute`` statements only (never executescript), so the runner can wrap
# the migration and its version stamp in one transaction (see _apply_version).
def _v2_add_segment_threshold(conn: sqlite3.Connection) -> None:
    """Version 2 (FR-9): add ``segments.threshold``, the ruled RMS gate threshold
    retained per offline segment alongside ``rms_score`` for pilot tuning. Uses only
    ``conn.execute`` (never executescript) so _apply_version can wrap the ALTER and
    the version stamp in ONE transaction. Guarded idempotent (add only if absent):
    the runner's atomic apply-and-stamp already prevents replay, but mirroring the
    base schema's IF NOT EXISTS self-heal keeps a version-0-with-column state (a
    manual DB edit, a future runner change) from bricking the store on ADD COLUMN."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(segments)")}
    if "threshold" not in cols:
        conn.execute("ALTER TABLE segments ADD COLUMN threshold REAL")


def _v3_add_transcript_sha256(conn: sqlite3.Connection) -> None:
    """Version 3: add ``sessions.transcript_sha256``, the digest of the transcript
    bytes this session published to ``transcript_path``.

    Publish writes it in the same transaction that stamps the path, and requires the
    file currently at that path to still match it before overwriting in place. NULL is
    the correct value for every pre-v3 row and for a session that has never published:
    no recorded digest means no ownership evidence, which publish resolves to a
    no-clobber new publication rather than an overwrite (the safe direction).

    Same discipline as v2: ``conn.execute`` only, never executescript, so
    _apply_version can wrap the ALTER and the version stamp in ONE transaction; and
    guarded-idempotent so a version-2-with-column state cannot brick the store."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "transcript_sha256" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN transcript_sha256 TEXT")


def _v4_add_segment_incomplete_reason(conn: sqlite3.Connection) -> None:
    """Version 4 (FR-60): add ``segments.incomplete_reason``, the STRUCTURAL record that
    a segment's audio is known to be short of what was recorded.

    A typed column rather than a reuse of ``error``, and the distinction is not
    cosmetic. ``error`` is already written on segments that go on to transcribe
    SUCCESSFULLY -- ``controller`` stamps ``input_overflow xN`` and
    ``device_controller`` stamps ``opus_decode_failed xN``, and the transcribed
    transition does not clear either -- so a renderer keyed on ``error`` would insert
    new structural lines into existing healthy transcripts on any republish. It is
    also what makes incompleteness MACHINE-readable: ``sessions.partial`` is the
    completeness flag downstream consumers actually read, and a truncated recording
    that publishes with ``partial=0`` is a session asserting a completeness it does not
    have, whatever a human-readable line in the body says.

    NULL is the correct value for every pre-v4 row and for every complete segment.
    Same discipline as v2/v3: ``conn.execute`` only, never executescript, so
    _apply_version wraps the ALTER and the version stamp in ONE transaction; and
    guarded-idempotent so a version-3-with-column state cannot brick the store."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(segments)")}
    if "incomplete_reason" not in cols:
        conn.execute("ALTER TABLE segments ADD COLUMN incomplete_reason TEXT")


def _v5_add_segment_withheld_reason(conn: sqlite3.Connection) -> None:
    """Version 5 (FR-61): add ``segments.withheld_reason``, the single home for WHY a
    segment's audio is not in its transcript.

    Before this there was no such home, and the absence was not cosmetic. The FR-59
    envelope makes a gated transition either SCORED (``rms_score``/``threshold``) or
    CONSTRUCTION-BASED (``error``), never both, so a scored FR-9 quarantine had nowhere
    to put a reason and left ``error`` NULL by design. FR-61's renderer read ``error``
    and therefore printed the FR-9 case -- the dominant quarantine population, and the
    exact occasion FR-61 was written for -- with no reason at all. The ``discarded`` half
    was worse: it read ``end_reason``, which is the segment's STOP reason and is
    ``session_end`` on a micro-discard, so the line read as though the session ending was
    why the audio was thrown away.

    One column, one meaning, written by every path that withholds audio: the FR-9 gate,
    FR-57 ambient containment, and the micro-discard floor. ``error`` goes back to meaning
    an error occurred; ``rms_score``/``threshold`` stay as recorded diagnostics.

    NULL is correct for every pre-v5 row and every segment whose audio IS in the
    transcript. Same discipline as v2 to v4: ``conn.execute`` only, guarded-idempotent."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(segments)")}
    if "withheld_reason" not in cols:
        conn.execute("ALTER TABLE segments ADD COLUMN withheld_reason TEXT")


def _v6_rebuild_schema(conn: sqlite3.Connection) -> None:
    """Version 6: the data model of spec appendix A (db/migrate_v6). MIG-1's backup runs
    first, from _apply_version, when the store existed before this migrate call."""
    migrate_v6.apply(conn)


def _v7_add_voice_store(conn: sqlite3.Connection) -> None:
    """Version 7: voiceprints that carry their talk and speech, one kept for every voice, and
    indexes on the turns (db/migrate_v7)."""
    migrate_v7.apply(conn)


Migration = Callable[[sqlite3.Connection], None]
MIGRATIONS: dict[int, Migration] = {
    1: _base_schema,
    2: _v2_add_segment_threshold,
    3: _v3_add_transcript_sha256,
    4: _v4_add_segment_incomplete_reason,
    5: _v5_add_segment_withheld_reason,
    6: _v6_rebuild_schema,
    7: _v7_add_voice_store,
}

# MIG-1: the store is backed up inside this version's transaction, before its step runs.
BACKUP_BEFORE_VERSION = backup.BEFORE_VERSION


def _apply_version(conn: sqlite3.Connection, v: int, *, backup_first: bool = False) -> None:
    """Apply migration ``v`` and advance ``user_version`` to ``v``.

    ``backup_first`` takes MIG-1's backup (db/backup.py) after the lock is taken and
    before the step runs, so the backup is exactly the store the step then changes: no
    other process can commit in between.

    Version 1 (base schema) runs its idempotent executescript OUTSIDE an explicit
    transaction (executescript issues its own COMMIT) and stamps after; a crash
    before the stamp self-heals via IF NOT EXISTS on the next open. The stamp takes the
    write lock and is made only while ``user_version`` is still 0: another process may
    have migrated the store meanwhile, and a 1 over its 6 would replay versions 2 to 6
    (DS-1, lane L02's deferred row 19). Versions >= 2
    apply the migration AND stamp the version inside ONE transaction, so a crash
    between versions of a multi-step upgrade leaves the store at the last COMPLETED
    version and the re-run resumes there instead of replaying a committed (and
    possibly non-idempotent, e.g. ALTER TABLE ADD COLUMN) migration.

    The ``in_transaction`` check is a DEVELOPER tripwire, not a runtime safety net:
    a v>=2 migration that wrongly uses executescript will have already self-COMMITted
    its statements before this raises (ROLLBACK then has nothing to undo, and the
    version stays unstamped). It exists to fail loudly in dev/test (see the guard
    test) so no such migration ships; the durable protection is the contract above
    that v>=2 migrations use ``conn.execute`` only. A future hardening (plan, when a
    real v2 migration lands) is to pass migrations a restricted executor that cannot
    issue transaction control at all.
    """
    migration = MIGRATIONS[v]
    if v == 1:
        migration(conn)
        with immediate_transaction(conn):
            if _user_version(conn) == 0:
                _set_user_version(conn, 1)
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _user_version(conn) >= v:
            # Another process applied v between our read of the version and our lock.
            # Replaying it could re-mark rows that process has since written.
            conn.execute("COMMIT")
            return
        if backup_first:
            backup.before_v6(conn)
        migration(conn)
        if not conn.in_transaction:
            raise RuntimeError(
                f"migration {v} committed mid-apply (executescript?); v>=2 "
                f"migrations MUST use conn.execute so the version stamp is atomic"
            )
        _set_user_version(conn, v)  # PRAGMA user_version is transactional; rolls back with us
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass
        raise


def _user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _set_user_version(conn: sqlite3.Connection, v: int) -> None:
    # PRAGMA does not accept bound parameters; v is an int we control.
    conn.execute(f"PRAGMA user_version = {int(v)}")


def migrate(conn: sqlite3.Connection) -> int:
    """Bring ``conn`` to SCHEMA_VERSION, or tolerate a newer store. Returns the
    effective ``user_version`` after the call.

    - Fresh store (user_version 0): create at SCHEMA_VERSION.
    - Below READ_FLOOR: raise IncompatibleSchemaError (do not touch).
    - Between READ_FLOOR and SCHEMA_VERSION: apply pending additive migrations.
    - Equal to SCHEMA_VERSION: no-op.
    - Above SCHEMA_VERSION (store written by a newer binary): TOLERATE, leave
      untouched, use only what this binary understands (R14).

    First of all it refuses a store in the real home in a run from source or a
    pre-release build (plan PD-5), read from the connection's own files, so a
    connection that ``connect`` did not make is checked too (Appendix D, R21).
    """
    for row in conn.execute("PRAGMA database_list"):
        if row[2]:  # '' for an in-memory or temporary database
            _refuse_store(row[2])
    current = _user_version(conn)

    if current >= SCHEMA_VERSION:
        # At or ahead of us. A newer store (current > SCHEMA_VERSION) is tolerated
        # untouched (R14); an equal one is a no-op. Never modify either.
        return current

    if current != 0 and current < READ_FLOOR:
        # A pre-existing store below the read floor was migrated past a breaking
        # boundary by a newer binary; refuse rather than corrupt. (user_version 0
        # is a fresh/never-initialized store, not an old one -- it falls through to
        # create below.)
        raise IncompatibleSchemaError(
            f"store user_version {current} is below this binary's read floor "
            f"{READ_FLOOR}; refusing to open. A newer binary migrated it past a "
            f"breaking boundary. Reinstall the current version or restore a "
            f"compatible backup."
        )

    # Fresh store (current == 0) or an in-range older store (READ_FLOOR..<SCHEMA).
    # One loop serves both: with current==0 the range is the full base schema;
    # otherwise it is the pending additive set. A single loop keeps the fresh-install
    # and upgrade paths from drifting. Each step's apply-and-stamp discipline lives
    # in _apply_version (v1 idempotent-executescript-then-stamp; v>=2 transactional),
    # so a crash mid-upgrade never replays a committed migration.
    start = 1 if current == 0 else current + 1
    for v in range(start, SCHEMA_VERSION + 1):
        # MIG-1's rule (a store at 1 to 5), which connect applies to the header too.
        backup_first = v == BACKUP_BEFORE_VERSION and backup.needed(current)
        _apply_version(conn, v, backup_first=backup_first)  # applies AND stamps v
    # Read, not assumed: a step another process had already applied returns early, and that
    # process may be a newer binary that left the store past SCHEMA_VERSION.
    return _user_version(conn)


def connect(path: Union[str, Path]) -> sqlite3.Connection:
    """Open a store with the connection PRAGMas the core relies on: WAL for
    concurrent readers, enforced foreign keys, and a busy timeout so the daemon,
    worker, and shell contend gracefully rather than erroring immediately.

    Refuses a store in the real home first, in a run from source or a pre-release
    build (plan PD-5): ``sqlite3.connect`` creates the file and WAL adds two more.
    """
    if str(path) not in (":memory:", ""):
        _refuse_store(path)
        # Release builds skip it: its answer feeds only the folders' check, off there (L37 H1).
        if not release_build() and backup.may_back_up(path):  # see _refuse_store
            backup.refuse_folders(Path(os.path.realpath(path)).parent)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    # SQLite silently keeps the previous journal mode if it cannot switch to WAL
    # (e.g. a filesystem that does not support the shared-memory WAL index). The
    # three-process design (daemon/worker/shell) depends on WAL for concurrent
    # readers, so verify rather than assume; a silent fall back to a rollback
    # journal would serialize everything and surface only as intermittent
    # SQLITE_BUSY after the busy_timeout. 'memory' is accepted for in-memory stores.
    mode = str(conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
    if mode not in ("wal", "memory"):
        conn.close()
        raise RuntimeError(
            f"could not enable WAL journal mode on {path!r}; SQLite fell back to "
            f"{mode!r}. The core requires WAL for concurrent daemon/worker/shell "
            f"access. Place the store on a local filesystem that supports WAL."
        )
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    return conn


def _refuse_store(path: Union[str, Path]) -> None:
    """PD-5's guard on a store and on the files SQLite opens beside it (``-wal``, ``-shm``
    and, for a new store's switch to WAL, ``-journal``). A link at a side file would carry
    SQLite's writes past the store's own check (B1 of lane L02's round-1 gates), and SQLite
    names them from the store's resolved path, so both spellings are checked. SQLite opens
    no side file through a link, so one makes the store fail to open, before MIG-1's backup
    checks its folders; ``connect`` therefore checks them first for a store MIG-1 may back
    up (``backup.may_back_up``, L37). ``migrate`` on a caller's own connection cannot:
    whether that store would be backed up is known only once SQLite reads it, so there
    SQLite's error stands."""
    text = str(path)
    real = os.path.realpath(text)
    names = [text] + [s + side for s in (text, real) for side in STORE_SIDE_FILES]
    for name in dict.fromkeys(names):
        refuse_real_home(name, what="store")


def open_db(path: Union[str, Path]) -> sqlite3.Connection:
    """Connect and migrate in one step. The normal entry point for the core."""
    conn = connect(path)
    migrate(conn)
    return conn


def schema_info() -> dict[str, int]:
    """The read floor and newest version, for the updater's one-deep restore gate."""
    return {"schema_version": SCHEMA_VERSION, "read_floor": READ_FLOOR}
