"""Durable, atomic publication of a session transcript.

Owns everything the rendering does not: which segments may be projected, the refusal to
publish an unfinished session, filename choice and ownership, the crash-safe intent
sidecar, and the atomic install into the vault directory. The FR-36 body format and the
meetings-schema frontmatter live in ``transcript_render``, which is pure; this module
imports four names from it and never re-implements any of them.

WIRED (Slice A unit 4, plan task 18). ``startup.role_startup`` runs the reconciler for
the worker role, in order, under the single-instance lock, and ``cli.main`` routes the
``worker`` argv role into ``role_startup``. So on worker start an installed-but-unstamped
transcript is ADOPTED rather than duplicated.

ATOMIC PUBLISH. The transcript is staged to a temp file and ``os.replace``-d into place,
so a partial file is never visible (a crash mid-write leaves only a temp, cleaned up on
the failing path). Only the transcript ever touches ``out_dir`` (a vault path); audio and
state never do.

``reconcile_publish_intents`` ADOPTS an installed file whose bytes match the recorded
digest, finalising the row instead of minting a new name. A sidecar rather than a
``meta``-table intent is deliberate; the reasoning is at that section.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from ..fs_durability import Unsupported, fsync_directory
from ._timeutil import iso as _iso
from .publish_ownership import (
    Ownership,
    classify_recorded_path,
    content_digest,
    reuses_recorded_path,
    transcript_filename,
)
from .transcript_render import (
    Marker,
    Seg,
    Withheld,
    build_frontmatter,
    rebase,
    render_body,
    total_duration,
)
from .publish_intent import (
    PUBLISHABLE_SESSION_STATUSES,
    clear_publish_intent,
    write_publish_intent,
)

# Segment statuses INCLUDED in the projection: only the two TERMINAL transcription
# outcomes. An allowlist (not a denylist) is used deliberately: a non-terminal segment
# (still 'captured'/'transcribing', or a partial-heal re-transcribe in flight) renders no
# content, yet would silently ADVANCE the rebased session clock by its audio length and be
# counted in ``segments:``/``sources`` while ``partial`` stayed 0 - corrupting the timeline
# and asserting a complete transcript. Allowlisting also future-proofs against new
# intermediate statuses. Excluded by omission: recording/captured/transcribing (not yet
# done) and discarded/gated (never part of the transcript).
_PROJECTED_STATUSES = ("transcribed", "failed")

# Segment statuses that mark UNFINISHED work. If ANY exist for a session, publish
# REFUSES (raises, no side effects): the rendering allowlist above would silently OMIT
# such a span, collapse later timestamps across its duration, leave ``partial`` 0, and
# still stamp the session 'published' as complete - a silently-incomplete transcript
# asserted complete. discarded/gated are deliberately NOT here: they are
# terminal-and-intentionally-absent (never part of the transcript), not work still in
# flight, so they never block publication.
_NONTERMINAL_STATUSES = ("recording", "captured", "transcribing")

# FR-61: segment statuses that are TERMINAL and deliberately NOT transcribed. These are
# withheld from the BODY's content, and named in it anyway. The distinction the allowlist
# above gets right is whether to project their text (no); the distinction it got wrong is
# whether to mention them at all (yes). A 290 s conversation quarantined by the FR-9 gate
# published `segments: 0` and an empty body on 2026-07-31, so the only reading available
# in the transcripts folder was that nothing had been recorded, while the audio sat under
# a 7-day purge clock. These contribute NO content and NO duration to the rebased clock,
# exactly as before; only their existence becomes visible.
_WITHHELD_STATUSES = ("gated", "discarded")

# Session statuses this projection will publish. First publish operates on an 'ended'
# session; a re-publish / partial-heal operates on an already-'published' one (the module
# is idempotent by design). Refusing everything else prevents projecting an open, void, or
# failed session and falsely stamping it 'published'.
_PUBLISHABLE_SESSION_STATUSES = PUBLISHABLE_SESSION_STATUSES


# -- atomic publish (ported from V1 atomic_publish) ----------------------------


class DestinationTakenError(RuntimeError):
    """A NEW transcript's destination was claimed by someone else between choosing
    the name and installing the file. Publication is aborted with the other file
    INTACT; the caller may retry, which picks a fresh name."""


def _fsync_file(path: Path) -> None:
    """Make a closed, fully-written file's contents durable before installation."""
    with path.open("rb") as file:
        os.fsync(file.fileno())


def _installed(hook: Optional[Callable[[], None]]) -> None:
    """Signal a completed install. Kept as a named helper so all four install points in
    atomic_publish notify identically; a missed one would silently under-report."""
    if hook is not None:
        hook()


def atomic_publish(
    staged: Path,
    final: Path,
    *,
    overwrite: bool,
    on_installed: Optional[Callable[[], None]] = None,
) -> None:
    """Move a fully-staged file into place atomically. ``os.replace`` is atomic on the
    same filesystem; when ``final`` is on another filesystem (e.g. OneDrive File
    Provider) and the rename raises, fall back to copying to a HIDDEN temp inside the
    destination directory and same-dir installing it, which keeps the visible write
    atomic and never writes in place.

    ``overwrite`` is the ownership decision, and it is the difference between healing
    a transcript and destroying a stranger's file. It has NO DEFAULT on purpose: every
    caller must state which it means. It was briefly defaulted to ``True`` for
    backwards compatibility, and the rename path immediately inherited the unsafe
    behaviour by simply omitting it, which is exactly the failure a permissive default
    invites.

    * ``True`` (a re-publish onto the session's OWN recorded path) replaces in place,
      which is what makes publication idempotent.
    * ``False`` (a NEW transcript) installs with ``os.link``, which fails with
      ``FileExistsError`` if the destination appeared after the name was chosen. That
      closes the window between the occupancy check and the install: checking
      ``exists()`` and then calling ``os.replace`` is not atomic, so a file created in
      between was silently destroyed. ``os.link`` is the atomic no-clobber primitive
      (the hard link is then unlinked, leaving one visible file).

    The staged file (and any destination-side copy) is fsync'd before installation.
    After either install, the containing directory is fsync'd so the new directory
    entry is durable before the caller commits the database publish record.

    A no-clobber install retains ``staged`` until that directory sync succeeds. If the
    sync raises after installation, the helper removes ``final`` before propagating,
    leaving the caller's original path intact. This is load-bearing for renames: their
    transaction still records ``staged`` until this function returns, so an exception
    must not strand the only transcript at ``final``.

    ``on_installed`` fires the moment the destination is genuinely in place, BEFORE the
    directory sync that can still fail. It exists so a caller can record that IT
    installed the file rather than inferring authorship afterwards from the destination's
    contents: on a lost no-clobber race the destination may hold byte-identical content
    written by someone else, and a digest comparison cannot tell the two apart."""
    # A durable directory entry pointing at incomplete file data is not a durable
    # transcript. Sync the source inode before either same-filesystem install primitive.
    _fsync_file(staged)

    if overwrite:
        try:
            os.replace(staged, final)
            _installed(on_installed)
        except OSError:
            # try/finally, matching the no-clobber branch below. Adding _fsync_file here
            # introduced a failure point BETWEEN creating this temp and consuming it, so
            # without the finally a sync error strands a visible `.tmp-<name>` in the
            # vault forever. os.replace consumes tmp on success, making the unlink a
            # no-op; on failure it is the only thing that reclaims it.
            tmp = final.parent / f".tmp-{final.name}"
            try:
                shutil.copyfile(staged, tmp)
                _fsync_file(tmp)
                os.replace(tmp, final)
                _installed(on_installed)
            finally:
                tmp.unlink(missing_ok=True)
    else:
        # No-clobber install. os.link needs both paths on ONE filesystem, so when staging
        # lives elsewhere (app-support vs the vault) stage a hidden copy in the
        # destination directory first and link from there.
        source = staged
        tmp: Optional[Path] = None
        try:
            os.link(source, final)
            _installed(on_installed)
        except FileExistsError:
            raise DestinationTakenError(
                f"transcript destination already exists: {final}"
            )
        except OSError:
            tmp = final.parent / f".tmp-{final.name}"
            shutil.copyfile(staged, tmp)
            _fsync_file(tmp)
            try:
                os.link(tmp, final)
                _installed(on_installed)
            except FileExistsError:
                raise DestinationTakenError(
                    f"transcript destination already exists: {final}"
                )
            finally:
                tmp.unlink(missing_ok=True)

    # INVARIANT (load-bearing): the atomic install alone does not make its directory
    # entry durable. Sync final.parent before publish_session may COMMIT a row claiming
    # this transcript exists; otherwise a crash can preserve the row but lose the name.
    #
    # SKIP on a platform without the primitive (Windows): the sync is a durability
    # IMPROVEMENT here, not a safety precondition. Raising would mean no Windows user
    # could publish anything, while the worst case of skipping is a lost directory entry
    # after power loss, which a re-publish reconverges. Contrast the device drain, which
    # RAISES because its guarantee gates destroying the only on-device copy.
    try:
        fsync_directory(final.parent, on_unsupported=Unsupported.SKIP)
    except BaseException:
        if not overwrite:
            # os.link left `staged` in place specifically so compensation cannot fail
            # for lack of a source. The cross-filesystem path likewise retains the
            # original staged file until this barrier succeeds. Even if unlinking the
            # newly-installed name itself fails, the old path remains reachable for a
            # caller whose transaction now rolls back.
            try:
                final.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    if not overwrite:
        # The destination name is now durable. Only now retire the source name, so a
        # directory-sync exception can never mean "moved, but reported as not moved".
        # Its removal need not be durable before the caller's COMMIT: after a crash an
        # extra old link is harmless, while the DB-recorded destination is guaranteed
        # to exist.
        try:
            staged.unlink(missing_ok=True)
        except BaseException:
            # Preserve the helper's all-or-nothing runtime contract for no-clobber
            # callers. `staged` still exists, so removing `final` makes an exception
            # unambiguously mean that the original path remains authoritative.
            try:
                final.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    elif staged.exists():
        # The cross-filesystem overwrite fallback copied rather than moved the source.
        staged.unlink(missing_ok=True)


# -- filename ownership (extracted to publish_ownership, re-exported above) ----


# -- DB projection -------------------------------------------------------------


class PublishRacedError(RuntimeError):
    """Raised when a concurrent writer changed publish eligibility between the entry
    guard and the locked snapshot (for example, by moving a segment back to recording,
    captured, or transcribing), so publication was ABORTED with NO side effects: no
    transcript is revealed in ``out_dir`` and the session is NOT stamped 'published'.

    This is distinct from the entry-guard ValueError (which fires when the session is
    unfinished at CALL time): this fires when the set was terminal at the guard but a
    re-transcribe/retry raced in afterwards. The caller may safely retry the publish once
    every segment has settled back to a terminal status."""


@dataclass(frozen=True)
class PublishResult:
    path: Path
    partial: bool
    filename: str
    body: str


def _load_segments(conn, session_id: int) -> List[Seg]:
    rows = conn.execute(
        "SELECT id, seq, source, source_detail, status, started_at, ended_at, duration_s, "
        "asr_segments, incomplete_reason FROM segments "
        "WHERE session_id=? AND status IN (?,?) ORDER BY seq",
        (session_id, *_PROJECTED_STATUSES),
    ).fetchall()
    segs: List[Seg] = []
    seg_by_id = {}
    for r in rows:
        asr: List[Tuple[float, float, str]] = []
        if r["asr_segments"]:
            for entry in json.loads(r["asr_segments"]):
                # [start_s, end_s, text, lang]; lang (index 3) is unused here.
                asr.append((float(entry[0]), float(entry[1]), str(entry[2])))
        seg = Seg(
            seq=int(r["seq"]),
            source=str(r["source"]),
            status=str(r["status"]),
            started_at=str(r["started_at"]),
            ended_at=r["ended_at"],
            duration_s=r["duration_s"],
            asr=asr,
            incomplete_reason=(
                str(r["incomplete_reason"]) if r["incomplete_reason"] else None
            ),
            source_detail=(
                str(r["source_detail"]) if r["source_detail"] else None
            ),
        )
        segs.append(seg)
        seg_by_id[int(r["id"])] = seg

    for m in conn.execute(
        "SELECT segment_id, wall_clock, audio_offset_s FROM markers "
        "WHERE session_id=? ORDER BY audio_offset_s, id",
        (session_id,),
    ).fetchall():
        seg = seg_by_id.get(int(m["segment_id"]))
        if seg is not None:  # a marker on an excluded segment is dropped with it
            seg.markers.append(
                Marker(audio_offset_s=float(m["audio_offset_s"]), wall_clock=str(m["wall_clock"]))
            )
    return segs


def _load_withheld(conn, session_id: int) -> List[Withheld]:
    """Load the FR-61 terminal-but-not-transcribed segments, in capture order.

    Deliberately a SEPARATE query from ``_load_segments`` rather than a widened one.
    The projection allowlist is the rule that keeps a non-transcribed span from moving
    the rebased clock or being counted in ``segments:``, and it earned that shape over
    several review rounds; loading these rows into the same list and then filtering them
    back out at every use site is how that rule gets lost. They are different things and
    they stay in different lists.

    ``retained`` is resolved by ASKING THE FILESYSTEM, not by trusting the status. The
    7-day purge, an operator delete, and a failed quarantine copy all leave the row
    saying 'gated' with a ``media_path`` that no longer resolves, and a transcript that
    tells a reader their audio is recoverable when it is gone is worse than one that
    never mentioned it. A missing path reads as not retained.
    """
    rows = conn.execute(
        "SELECT seq, source, status, duration_s, media_path, withheld_reason, "
        "incomplete_reason FROM segments WHERE session_id=? AND status IN (?,?) ORDER BY seq",
        (session_id, *_WITHHELD_STATUSES),
    ).fetchall()
    out: List[Withheld] = []
    for r in rows:
        status = str(r["status"])
        reason = r["withheld_reason"]
        media = r["media_path"]
        retained = False
        if media:
            try:
                retained = Path(str(media)).exists()
            except OSError:
                retained = False
        out.append(
            Withheld(
                seq=int(r["seq"]),
                source=str(r["source"]),
                status=status,
                duration_s=r["duration_s"],
                reason=str(reason) if reason else None,
                retained=retained,
                incomplete_reason=(
                    str(r["incomplete_reason"]) if r["incomplete_reason"] else None
                ),
            )
        )
    return out


def publish_session(
    conn,
    session_id: int,
    out_dir,
    staging_dir,
    now: Optional[datetime] = None,
    model: Optional[str] = None,
) -> PublishResult:
    """Project session ``session_id`` to a published transcript file and update its row.

    Reads the committed session/segment/marker rows, renders the FR-36 body on the
    rebased timeline, stages the file locally, and atomically moves it into ``out_dir``.
    Then stamps ``sessions``: ``status='published'``, ``transcript_path``, and
    ``partial`` (1 iff any rendered segment failed, else 0). Re-running is idempotent and
    performs PARTIAL HEALING: once a previously-failed segment is re-transcribed to
    'transcribed', a re-publish recomputes ``partial`` as 0 and overwrites the same file.

    Only the transcript is written to ``out_dir`` (a vault path); staging and all audio
    live under ``staging_dir`` (app-support). ``now`` and ``model`` are injectable for
    deterministic tests; both default from the session row / wall clock.
    """
    out_dir = Path(out_dir).expanduser()
    staging_dir = Path(staging_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)
    now = now if now is not None else datetime.now().astimezone()

    srow = conn.execute(
        "SELECT * FROM sessions WHERE id=?", (session_id,)
    ).fetchone()
    if srow is None:
        raise ValueError(f"publish_session: no session id={session_id!r}")
    if srow["status"] not in _PUBLISHABLE_SESSION_STATUSES:
        # Refuse to project (and thus stamp 'published') a session that is not 'ended' or
        # already 'published'. This is a no-side-effect guard: an open/void/failed session
        # is left exactly as it was, not resurrected to 'published'.
        raise ValueError(
            f"publish_session: session id={session_id!r} has status "
            f"{srow['status']!r}; only {_PUBLISHABLE_SESSION_STATUSES} are publishable"
        )

    # HIGH: refuse to declare an unfinished session complete. The rendering allowlist
    # (_PROJECTED_STATUSES) drops non-terminal segments from the body, so an ended session
    # that STILL holds a recording/captured/transcribing segment would publish with that
    # span omitted and the session stamped 'published' as if complete. Query all segment
    # statuses BEFORE any side effect and refuse while ANY unfinished-work segment exists.
    # discarded/gated do NOT block (terminal-and-intentionally-absent), so a session whose
    # only non-terminal work is now resolved to transcribed/failed still publishes (partial
    # healing). This runs before staging, the file write, and the status update: refusing
    # here leaves the session and vault dir untouched.
    unfinished = conn.execute(
        "SELECT status, COUNT(*) AS n FROM segments "
        "WHERE session_id=? AND status IN (?,?,?) GROUP BY status ORDER BY status",
        (session_id, *_NONTERMINAL_STATUSES),
    ).fetchall()
    if unfinished:
        detail = ", ".join(f"{r['status']}={r['n']}" for r in unfinished)
        raise ValueError(
            f"publish_session: session id={session_id!r} still has unfinished segments "
            f"({detail}); refusing to publish an incomplete transcript"
        )

    staged: Optional[Path] = None
    hidden_tmp: Optional[Path] = None
    # Whether an intent was written, and whether THIS invocation actually installed the
    # destination. The failure path needs both to tell "a transcript was revealed and is
    # waiting to be adopted" from "nothing happened", and neither can be inferred from
    # the filesystem after the fact.
    intent_written = False
    installed = False
    try:
        # ATOMIC SNAPSHOT-AND-PUBLISH (TOCTOU close). Session metadata and the
        # _load_segments snapshot used to be loaded before the transaction containing the
        # file replace and 'published' stamp. A concurrent retry that completed back to a
        # TERMINAL state after the snapshot but before this lock passed the non-terminal
        # revalidation while stale content/partial was still published. Take the write lock
        # BEFORE loading any publish-bearing row, and retain it through the stamp and file
        # replace, so the bytes can only come from the same state the stamp commits.
        #
        # The connection is autocommit (isolation_level=None), so a plain ``with conn`` is
        # NOT atomic here. Use BEGIN IMMEDIATE, which takes the WRITE lock up front: while
        # we hold it no other connection can mutate a segment until we COMMIT/ROLLBACK, and
        # the statements inside read the LATEST committed state, so any retry a concurrent
        # writer COMMITTED before we acquired the lock is included in the snapshot. This is
        # the same BEGIN IMMEDIATE / COMMIT / ROLLBACK idiom the migration runner uses.
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Reload session metadata under the lock. The row read by the entry guard is
            # deliberately not reused: title/language/model/path/status are part of the
            # publish snapshot and may all have changed before BEGIN IMMEDIATE succeeded.
            srow = conn.execute(
                "SELECT * FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            if srow is None or srow["status"] not in _PUBLISHABLE_SESSION_STATUSES:
                raise PublishRacedError(
                    f"publish_session: session id={session_id!r} changed after the "
                    "entry guard; aborting publish"
                )

            # Re-run the entry guard under the write lock and against fresh state. If a
            # non-terminal segment appeared before the lock was acquired, ABORT before
            # loading or staging the publish snapshot.
            unfinished_now = conn.execute(
                "SELECT status, COUNT(*) AS n FROM segments "
                "WHERE session_id=? AND status IN (?,?,?) GROUP BY status ORDER BY status",
                (session_id, *_NONTERMINAL_STATUSES),
            ).fetchall()
            if unfinished_now:
                detail = ", ".join(f"{r['status']}={r['n']}" for r in unfinished_now)
                raise PublishRacedError(
                    f"publish_session: session id={session_id!r} gained unfinished "
                    f"segments ({detail}) after the entry guard; aborting publish"
                )

            # Load and render the complete publish snapshot only after the write lock is
            # held. Segments, markers, metadata, body, partial, and filename occupancy now
            # remain current until the transaction stamps and reveals these exact bytes.
            segs = _load_segments(conn, session_id)
            withheld = _load_withheld(conn, session_id)
            rebase(segs)
            # PARTIAL IS THE MACHINE-READABLE COMPLETENESS FLAG and must mean what it
            # says. A failed segment has always set it; an INCOMPLETE one must too, or an
            # operator-recovered truncated pull publishes real words that stop early under
            # a session stamped whole. The rendered line is for a human; this is the same
            # fact for everything that is not one.
            #
            # THESE TWO LISTS ARE EXHAUSTIVE over anything that can reach here, which is
            # why there is no third query. The status CHECK admits seven values:
            # recording/captured/transcribing make publish REFUSE above, transcribed and
            # failed are `segs`, and discarded and gated are `withheld`. A backstop that
            # re-queried every segment was written first and then removed: it could never
            # change an answer, and a check that cannot fail reads as safety without
            # being any. If a new terminal status is ever added, it must join one list or
            # the other, and this comment is the note saying so.
            partial = (
                any(s.status == "failed" or s.incomplete_reason for s in segs)
                or any(w.incomplete_reason for w in withheld)
            )

            # Distinct sources and source details in first-appearance order.
            sources: List[str] = []
            source_details: List[str] = []
            for s in segs:
                if s.source not in sources:
                    sources.append(s.source)
                if s.source_detail and s.source_detail not in source_details:
                    source_details.append(s.source_detail)

            body = render_body(segs, withheld)
            total_dur = total_duration(segs)
            language = srow["language"]
            snapshot_model = model if model is not None else srow["model"]
            title = srow["user_title"]

            frontmatter = build_frontmatter(
                srow["started_at"], total_dur, language, snapshot_model, title,
                sources, len(segs),
                quarantined=sum(1 for w in withheld if w.status == "gated"),
                discarded=sum(1 for w in withheld if w.status == "discarded"),
                source_details=source_details,
            )
            content = frontmatter + body.strip() + "\n"

            # Resolve the display title through titling (the naming authority): a user
            # title wins, else the bilingual first-words heuristic reads the body.
            # Accents survive verbatim, so "Reunión de prueba" reaches the filename
            # unchanged (SAT-G1).
            from . import titling as _titling

            resolved_title = _titling.resolve_title(
                body if body.strip() else None, start_title=title
            ).title
            taken = {
                str(out_dir / Path(r[0]).name)
                for r in conn.execute(
                    "SELECT transcript_path FROM sessions WHERE transcript_path IS NOT NULL"
                ).fetchall()
                if r[0]
            }
            # Do we OWN the destination? Only a session re-publishing onto a file whose
            # bytes still hash to what IT published may overwrite; anything else is a new
            # publication and installs no-clobber. Directory identity alone is not
            # ownership -- see classify_recorded_path.
            ownership = classify_recorded_path(
                srow["transcript_path"], srow["transcript_sha256"], out_dir
            )
            owns_destination = ownership is Ownership.OWN_OVERWRITE
            name = transcript_filename(
                srow["started_at"], srow["transcript_path"], resolved_title,
                out_dir, taken, ownership=ownership,
            )
            final = out_dir / name
            staged = staging_dir / name
            hidden_tmp = final.parent / f".tmp-{final.name}"

            # Stage the fully-rendered transcript LOCALLY. This touches only staging_dir;
            # nothing is visible in out_dir until the atomic replace below.
            # write_BYTES, not write_text. Text mode applies newline translation, so on
            # Windows every "\n" becomes "\r\n" on disk while content_digest hashes the
            # LF-only string -- the recorded digest could then NEVER match the installed
            # file. Ownership would resolve NOT_OWNED on every same-root re-publish and
            # reconciliation would reject every valid orphan, so Windows would duplicate
            # a transcript on each heal. Encoding here makes the staged bytes identical
            # to what the digest describes on every platform.
            staged.write_bytes(content.encode("utf-8"))

            # Revalidation folded into the final update as a COMPARE-AND-SET: the UPDATE
            # only stamps 'published' when NO non-terminal segment exists (the NOT EXISTS
            # subquery re-checks under the same lock). rowcount == 0 means the snapshot
            # changed under us -> abort. Under the write lock this cannot differ from
            # the guard above, but making the stamp itself conditional means the "declare
            # complete" write can never commit against an incomplete segment set.
            # transcript_sha256 is written in the SAME statement as transcript_path, and
            # is the digest of the exact bytes staged above. The pair is the ownership
            # evidence a later re-publish checks; recording the path without the digest
            # would leave the row asserting a file it cannot prove it wrote.
            content_sha = content_digest(content)
            cur = conn.execute(
                "UPDATE sessions SET status='published', transcript_path=?, "
                "transcript_sha256=?, partial=?, "
                "updated_at=? WHERE id=? AND NOT EXISTS ("
                "SELECT 1 FROM segments WHERE session_id=? AND status IN (?,?,?))",
                (str(final), content_sha, 1 if partial else 0, _iso(now),
                 session_id, session_id, *_NONTERMINAL_STATUSES),
            )
            if cur.rowcount != 1:
                raise PublishRacedError(
                    f"publish_session: session id={session_id!r} status CAS matched no "
                    f"row (a non-terminal segment raced in); aborting publish"
                )

            # Only now, with both revalidations passed and the row stamped inside this txn,
            # REVEAL the transcript, then make its directory entry durable. The installer
            # completes both before COMMIT: if install/fsync raises we ROLLBACK the stamp
            # (below); if COMMIT itself fails the file is published but UNSTAMPED, never
            # stamped-but-missing.
            #
            # UNSTAMPED IS THE SAFER DIRECTION, AND IT IS RECOVERABLE AT STARTUP: the
            # reconciler runs for the worker in startup.role_startup, and cli.main routes
            # the worker argv role there (worker.run_worker, Slice A unit 4), so on a
            # shipped build's worker start reconcile_publish_intents ADOPTS the unstamped
            # file rather than leaving a duplicate.
            # Without that adoption it would not self-heal: with transcript_path NULL the
            # retry has no ownership evidence, so classify_recorded_path returns NOT_OWNED,
            # the orphan occupies the intended name, and transcript_filename uniquifies
            # past it -- two transcripts, one unreferenced. The DURABLE INTENT written
            # immediately below is what closes that: it records the intended path and the content
            # digest BEFORE the file is revealed, so reconcile_publish_intents can ADOPT a
            # matching installed file and finalise the row instead of minting a new name.
            #
            # The caveat is repeated here rather than only at module top BECAUSE this is
            # the line where a future maintainer decides whether the unstamped window is
            # safe to leave alone. Delete it from both sites in the same commit as the
            # wiring, never before.
            write_publish_intent(staging_dir, session_id, final, content_sha, partial)
            intent_written = True

            def _mark_installed() -> None:
                # Set only once the destination is genuinely in place. The failure path
                # must not INFER installation from the destination's digest: if another
                # writer wins the no-clobber race with byte-identical content, os.link
                # raises DestinationTakenError while the digest still matches, and
                # inferring success there would retain an intent for a file this publish
                # never created -- which reconciliation would then adopt, letting a later
                # heal overwrite a stranger's file. Digest equality proves CONTENT, not
                # authorship.
                nonlocal installed
                installed = True

            atomic_publish(
                staged, final, overwrite=owns_destination, on_installed=_mark_installed
            )
            conn.execute("COMMIT")
            # The row is durable, so the intent has nothing left to resolve.
            clear_publish_intent(staging_dir, session_id)
        except BaseException:
            # Undo the (uncommitted) stamp so the session row is left exactly as it was.
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
    except BaseException:
        # Discard any remaining staged transcript and hidden temp. An install or directory
        # fsync failure rolls back the session row; if installation succeeded before a later
        # failure, the complete destination may remain in the safe UNSTAMPED direction. The
        # row is never stamped 'published' on this path.
        if staged is not None:
            staged.unlink(missing_ok=True)
        if hidden_tmp is not None:
            hidden_tmp.unlink(missing_ok=True)
        # The intent is kept ONLY when THIS invocation actually installed the destination,
        # which is the one state reconciliation can adopt. Every other failure (a refused
        # no-clobber install, a raise before the reveal) leaves nothing this publish may
        # claim, so the intent is dropped here rather than left for reconciliation to
        # re-derive from a filesystem that cannot tell it who wrote the file.
        if intent_written and not installed:
            clear_publish_intent(staging_dir, session_id)
        raise

    return PublishResult(path=final, partial=partial, filename=name, body=body)
