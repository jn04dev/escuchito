"""The full-text index of every speech line, kept by the reconciler (LIB-1, LIB-9, MIG-1).

``lines_fts`` (schema version 6, SQLite FTS5 with ``unicode61 remove_diacritics 2``) holds
one row per speech line of every recording the library lists: so a search ignores accents
and matches a word's prefix. A line is a segment's ASR sub-line with text, on the session
clock (the rebased clock of the published file, the clock ``speaker_turns`` use), and is
identified by its segment id and start time. Splits by speaker are computed when a
recording is read (SPK-4); the stored rows are never rewritten for them.

THE ROW ID. A line's ``rowid`` is ``session_id << ROWID_BITS | n``, ``n`` its place in the
recording. So a recording's rows are one rowid range: clearing or replacing them is a
range delete, a line's neighbours are ``rowid ± 1``, and a hit names its recording with
no read of the row (``session_id`` is UNINDEXED in the table, so a delete by it would scan
every row).

WHAT IS INDEXED, AND WHEN. A recording is indexed once it is published (or failed), and
again whenever its index key moves: the digest of the published file with the session's
``updated_at``, both stamped by every publish and rename, so a retried part that is
published again is indexed again. The key and the line count are kept in ``meta`` under
``library.indexed.<id>`` (a lane keeps progress state in ``meta`` and adds no column).
A recording in the Trash (``trashed_at`` in its ``review.<id>`` record) loses its rows. A
Deleted recording keeps them; the readers leave it out (LIB-1).

A recording not yet published (``ended``: still transcribing, or stalled) is indexed
from its transcribed parts once one is transcribed. Its parts are recorded on their own
rows (``pipeline/transcribe.py``): it has no digest yet, and its ``updated_at`` moves on
some paths only, so its key is its parts instead: those the publisher's loader reads
(transcribed and failed; a failed one moves the clock of the parts after it), each by
its id and status, in id order. A part transcribed, failed or put back for a retry moves
that key, and publishing moves it to the published one, so its rows are replaced, never
doubled. Until its first part is transcribed it has no key, so the list reads its speech
from its parts (``query._FACTS``), not from a count of 0.

``reconcile_step`` does one recording per worker tick, whichever path published it (LIB-9).

THE WALK. Units are taken in one order, the Trash first, then newest first. A call tries at
most its ``limit`` and ``SPARE`` more units, read in one query; it starts after the unit where
the last call on the same store stopped, and wraps to the start once. That position is held
in this process's memory, never in the store; one naming a recording since gone still sorts.
While no work waits past the position, a call starts at the start, Trash first, as before.
Work that arrives before it while a backlog waits past it is reached when the walk wraps: with
``R`` refused recordings waiting and nothing else, within ``R // (limit + SPARE) + 1`` calls.

WHEN A RECORDING FAILS. Each recording is one unit under a savepoint. One whose stored
lines cannot be read (``Unreadable``: any error reading them that is not a database
error, such as bad JSON, a bad entry or time, or too many lines) loses its rows and is
keyed done with no line count, under the key the work query does not select again
(``trashed`` for one in the Trash): search never shows a line that is no longer in its
transcript, the list shows the recording with an "unreadable" mark (``query.shown``),
and the recording is tried again only when it changes. A database error is not about the
record: that unit is undone and not marked, the units after it are still done and
committed (THE WALK passes each such recording once a walk, so recordings the store
keeps failing on hold up no other), and then the first such error
is raised to the caller, the worker's tick, which logs it. That holds while the
transaction stays open; an error that ends it (SQLite ends it on a full disk or an I/O
error) undoes the whole call, and that error is raised as it is. Any other error undoes
the whole call and is raised.

``fill_job`` is the first build after the upgrade: the logical days, then every recording
in batches, as a job that reports through ``job_progress``; it resumes where it stopped,
because each batch commits its own rows and keys. It ends once a whole walk does nothing
(a call that does nothing is not the end), and fails with the first refusal, if any.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from typing import List, Optional, Sequence

from ..pipeline.publish import _PROJECTED_STATUSES, _load_segments
from ..pipeline.transcript_render import rebase
from . import change_mark, days, visibility

ROWID_BITS = 20
_SPAN = 1 << ROWID_BITS
KEY_PREFIX = "library.indexed."
TRASHED = "trashed"
INDEXED_STATUSES = ("published", "failed", "ended")
log = logging.getLogger(__name__)
FILL_BATCH = 50   # recordings per transaction of the first fill
SPARE = 8   # units a call may try past its limit, for recordings the store refuses (THE WALK)
_START = (2, 0)   # a walk position before every unit (``trashed`` is 0 or 1)
_walks: dict = {}   # store file: (trashed, id) of the last unit tried there, this process's only

# The key of a recording not yet published, and when it is first taken: the module docstring.
# ``+g.status`` reads the recording's own parts by its id, never every part of a status.
_PARTS_SQL = f"""(SELECT 'parts|' || IFNULL(group_concat(p.id || substr(p.status, 1, 1), ','), '')
  FROM (SELECT g.id, g.status FROM segments g
        WHERE g.session_id = s.id AND +g.status IN {_PROJECTED_STATUSES} ORDER BY g.id) p)"""
# Raised when what a row holds changes, so every key moves and the fill indexes every
# recording again: 2, each line held composed (``_do``).
_KEY_VERSION = 2
_KEY_SQL = (f"'{_KEY_VERSION}|' || CASE WHEN s.status = 'ended' THEN {_PARTS_SQL} "
            "ELSE COALESCE(s.transcript_sha256, '') || '|' || COALESCE(s.updated_at, '') END")
# True when the recording's stored entry (``x``, its ``meta`` row) holds its current key, so
# its line count can be read (``query._FACTS``); a moved key is read from the parts instead.
CURRENT_KEY_SQL = f"json_extract(x.value, '$.key') = {_KEY_SQL}"
_TRANSCRIBED_PART_SQL = "EXISTS(SELECT 1 FROM segments g WHERE g.session_id = s.id AND +g.status = 'transcribed')"
# "In the Trash" is the visibility rule itself (``visibility.view_sql``), read on a connection
# given ``visibility.register_view``.
_TRASHED_SQL = f"({visibility.view_sql('r.value')} = 'trashed')"
_WORK = f"""
SELECT s.id, {_TRASHED_SQL} AS trashed, {_KEY_SQL} AS key
FROM sessions s
LEFT JOIN meta r ON r.key = 'review.' || s.id
LEFT JOIN meta x ON x.key = '{KEY_PREFIX}' || s.id
WHERE s.status IN {INDEXED_STATUSES}
  AND CASE WHEN {_TRASHED_SQL} THEN x.value IS NOT NULL AND json_extract(x.value, '$.key') IS NOT '{TRASHED}'
           WHEN x.value IS NULL THEN s.status <> 'ended' OR {_TRANSCRIBED_PART_SQL}
           ELSE json_extract(x.value, '$.key') IS NOT {_KEY_SQL} END
"""


class Unreadable(Exception):
    """A recording's stored lines cannot be read."""


@dataclass(frozen=True)
class Line:
    rowid: int
    segment_id: int
    start_s: float
    end_s: float
    text: str


@dataclass(frozen=True)
class Hit:
    rowid: int

    @property
    def session_id(self) -> int:
        return self.rowid >> ROWID_BITS


def first_rowid(session_id: int) -> int:
    return session_id << ROWID_BITS


def session_segments(conn, session_id: int) -> list:
    """``(segment_id, Seg)`` for every segment the published file projects, rebased onto
    the session clock: the publisher's own loader and clock, so a line here is a line there.
    A record the loader cannot read raises ``Unreadable``; a database error is raised as it is."""
    try:
        segs = _load_segments(conn, session_id)
        rebase(segs)
    except sqlite3.Error:
        raise
    except Exception as exc:  # noqa: BLE001 - any other error is the record's own
        raise Unreadable(f"recording {session_id}: {type(exc).__name__}: {exc}") from exc
    ids = dict(conn.execute("SELECT seq, id FROM segments WHERE session_id = ?", (session_id,)).fetchall())
    return [(ids[seg.seq], seg) for seg in segs]


def session_lines(conn, session_id: int, segments: Optional[Sequence] = None) -> List[Line]:
    """The recording's speech lines in order, each on the session clock."""
    lines: List[Line] = []
    for segment_id, seg in segments if segments is not None else session_segments(conn, session_id):
        if seg.status != "transcribed":
            continue
        for start, end, text in sorted(seg.asr, key=lambda item: item[0]):
            if text.strip():
                lines.append(Line(first_rowid(session_id) + len(lines), segment_id,
                                  seg.base + start, seg.base + end, text))
    if len(lines) > _SPAN:   # rowids n = 0 to _SPAN - 1: exactly _SPAN lines fit
        raise ValueError(f"recording {session_id} has more than {_SPAN} lines")
    return lines


def _set_key(conn, session_id: int, key: str, count: Optional[int]) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                 "value = excluded.value", (f"{KEY_PREFIX}{session_id}",
                                            json.dumps({"key": key, "lines": count})))


def _clear_rows(conn, session_id: int) -> None:
    conn.execute("DELETE FROM lines_fts WHERE rowid BETWEEN ? AND ?",
                 (first_rowid(session_id), first_rowid(session_id) + _SPAN - 1))


def _done_key(row) -> str:
    """The key that marks ``row``'s unit done, so the work query does not select it again."""
    return TRASHED if row["trashed"] else row["key"]


def _read_lines(conn, session_id: int) -> List[Line]:
    """The recording's lines; a database error is raised as it is, and any other error is
    about the record (bad JSON, a time too large for a float, nesting too deep to decode),
    so it is ``Unreadable``."""
    try:
        return session_lines(conn, session_id)
    except (Unreadable, sqlite3.Error):
        raise
    except Exception as exc:  # noqa: BLE001 - any other error is the record's own
        raise Unreadable(f"recording {session_id}: {type(exc).__name__}: {exc}") from exc


def _do(conn, row, day_parts) -> None:
    """One unit: clear the recording's rows, then write its lines, composed (NFC), unless it is
    in the Trash."""
    session_id = row["id"]
    _clear_rows(conn, session_id)
    lines = [] if row["trashed"] else _read_lines(conn, session_id)
    conn.executemany("INSERT INTO lines_fts(rowid, text, session_id, segment_id, start_s, end_s) "
                     "VALUES (?, ?, ?, ?, ?, ?)", [(l.rowid, unicodedata.normalize("NFC", l.text), session_id,
                                                    l.segment_id, l.start_s, l.end_s) for l in lines])
    _set_key(conn, session_id, _done_key(row), len(lines))
    if day_parts is not None and not row["trashed"]:
        days.refresh_session(conn, session_id, day_parts)


def _work(conn, limit: int, after=_START) -> list:
    """Up to ``limit`` units: those after ``after`` (a unit's ``(trashed, id)``) in the walk's
    order, then from the start (THE WALK)."""
    visibility.register_view(conn)
    return conn.execute(
        f"SELECT * FROM ({_WORK}) w ORDER BY (w.trashed < ? OR (w.trashed = ? AND w.id < ?)) DESC, "
        "w.trashed DESC, w.id DESC LIMIT ?", (after[0], after[0], after[1], limit)).fetchall()


def pending(conn) -> int:
    """How many recordings the index still has to add, replace or clear."""
    visibility.register_view(conn)
    return conn.execute(f"SELECT COUNT(*) FROM ({_WORK})").fetchone()[0]


def _unit(conn, row, day_parts) -> Optional[sqlite3.Error]:
    """One unit under its savepoint; the database error that undid it, else None."""
    conn.execute("SAVEPOINT index_one")
    try:
        _do(conn, row, day_parts)
    except Unreadable:
        conn.execute("ROLLBACK TO index_one")
        log.warning("recording %s cannot be read; its rows are cleared and it is tried again "
                    "when it changes", row["id"], exc_info=True)
        _clear_rows(conn, row["id"])
        _set_key(conn, row["id"], _done_key(row), None)
    except sqlite3.Error as exc:
        if not conn.in_transaction:   # SQLite ended it (a full disk): nothing to undo to
            raise
        conn.execute("ROLLBACK TO index_one")
        conn.execute("RELEASE index_one")
        return exc
    conn.execute("RELEASE index_one")
    return None


@dataclass(frozen=True)
class Call:
    """One call's units ``done``, the ids ``tried`` in order, the first database error that undid
    a unit, and ``whole``: its read held every unit with work, and it tried each."""
    done: int
    tried: tuple
    failure: Optional[sqlite3.Error]
    whole: bool


def _call(conn, limit: int, day_parts) -> Call:
    """``index_some``'s work; a unit's database error is returned in ``failure``, not raised."""
    if not _work(conn, 1):
        return Call(0, (), None, True)
    store = conn.execute("PRAGMA database_list").fetchone()[2]
    conn.execute("BEGIN IMMEDIATE")
    done, failure, tried, at = 0, None, [], _walks.get(store, _START)
    try:
        rows = _work(conn, limit + SPARE, at)
        for row in rows:
            if done == limit:
                break
            error = _unit(conn, row, day_parts)
            tried.append(row["id"])
            at = (row["trashed"], row["id"])
            done, failure = done + (error is None), failure or error
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    _walks[store] = at   # moved only by a call that committed
    return Call(done, tuple(tried), failure, len(rows) < limit + SPARE and len(tried) == len(rows))


def index_some(conn, limit: int, day_parts=None) -> int:
    """Do up to ``limit`` units in one transaction (THE WALK); returns how many were done. A
    failing recording is handled as the module docstring says.

    It looks for work first with a plain read, so a tick with nothing to do takes no write
    lock. The work is chosen again under the lock, so two processes filling at once never
    do one recording twice."""
    call = _call(conn, limit, day_parts)
    if call.failure is not None:
        raise call.failure
    return call.done


def reconcile_step(ctx) -> int:
    """One unit of work per worker tick (``reconciler.STEPS``): clear a trashed recording's
    rows, else index one recording whose key moved. Idempotent; may raise (the reconciler
    logs it and runs the next step)."""
    return index_some(ctx.conn, 1, ctx.settings.day_parts)


_TOKEN = re.compile(r"\w+", re.UNICODE)
_ACCENTS = re.compile("[\u0300-\u036f]")   # Combining Diacritical Marks: dropped from a typed word


def fts_query(words: Sequence[str]) -> Optional[str]:
    """Every word, each as a prefix, all on one line; None when no word has a letter or digit.
    A word is composed (NFC), as the index holds every line (``_do``), so a mark the index
    keeps (a kana's voicing mark, the breve of "й") stays in its letter; a Combining
    Diacritical Mark still apart after that, which no letter takes, is dropped: "a", U+0305,
    "b" finds "ab", as a word with an accent the index folds finds the plain word. When that
    phrase is not the composed word, the word as text is an alternative, so a line holding
    that text is found (a mark the index splits at, or keeps in a word)."""
    terms = []
    for word in words:
        nfc = unicodedata.normalize("NFC", word)
        tokens = _TOKEN.findall(_ACCENTS.sub("", nfc))
        if tokens:
            folded = '"' + " ".join(tokens) + '"*'
            text = '"' + nfc.replace("\x00", " ").replace('"', '""') + '"*'   # an FTS5 string
            terms.append(folded if text == folded else f"({folded} OR {text})")
    return " AND ".join(terms) or None


def match(conn, words: Sequence[str]) -> List[Hit]:
    """The lines holding every word (accents ignored, each word a prefix), in rowid order."""
    query = fts_query(words)
    if query is None:
        return []
    return [Hit(row[0]) for row in conn.execute(
        "SELECT rowid FROM lines_fts WHERE lines_fts MATCH ? ORDER BY rowid", (query,))]


def indexed_lines(conn, session_id: int) -> List[Line]:
    """A recording's lines as the index holds them, in order."""
    return [Line(*row) for row in conn.execute(
        "SELECT rowid, segment_id, start_s, end_s, text FROM lines_fts WHERE rowid BETWEEN ? AND ? "
        "ORDER BY rowid", (first_rowid(session_id), first_rowid(session_id) + _SPAN - 1))]


def lines_around(conn, rowid: int) -> List[Line]:
    """The line at ``rowid`` and the lines either side of it in the same recording."""
    first = first_rowid(rowid >> ROWID_BITS)
    return [Line(*row) for row in conn.execute(
        "SELECT rowid, segment_id, start_s, end_s, text FROM lines_fts WHERE rowid BETWEEN ? AND ? "
        "ORDER BY rowid", (max(first, rowid - 1), min(first + _SPAN - 1, rowid + 1)))]


def fill_job(ctx) -> None:
    """The first build of ``logical_day`` and of the index (MIG-1), an app task (``app_tasks``):
    ``ctx`` is the ``services.ServiceContext``. Starts a ``library.fill`` job when there is
    work, which reports ``{"done", "total"}`` and ends with ``{"indexed", "remaining"}``;
    ``ctx.stop`` (the app stopping) or a cancel ends it after the batch in hand. A store too
    busy for the days' refresh leaves the days to the readers, which refresh before every
    read, and the index's fill still starts."""
    conn = ctx.conn()
    try:
        try:
            days.refresh(conn, ctx.settings().day_parts)
        except sqlite3.OperationalError:   # a busy store: the readers refresh before every read
            log.warning("the logical days could not be filled at start; the readers fill them", exc_info=True)
        total = pending(conn)
    finally:
        conn.close()
    if total:
        ctx.jobs.submit("library.fill", lambda job: _fill(ctx, job, total, FILL_BATCH))


def _fill(ctx, job, total: int, batch: int) -> dict:
    conn = ctx.conn()
    done, failed, failure, quiet = 0, False, None, set()   # quiet: tried since a call last did one
    try:
        while not (ctx.stop.is_set() or job.cancelled.is_set()):
            try:
                call = _call(conn, batch, ctx.settings().day_parts)
            except sqlite3.Error:
                failed = True   # it ended the transaction: the batches before it are committed
                raise
            failure = failure or call.failure
            failed = failure is not None
            if call.done:
                done += call.done
                quiet.clear()
                job.progress(done=done, total=max(total, done))
            elif call.whole or quiet.intersection(call.tried):
                break   # a whole walk did nothing
            else:
                quiet.update(call.tried)
        if failure is not None:
            raise failure   # every unit the store took is done and committed
        return {"indexed": done, "remaining": pending(conn)}
    finally:
        try:
            if done or failed:   # the front end reads the new index and counts
                conn.execute("BEGIN IMMEDIATE")
                change_mark.bump(conn)
                conn.execute("COMMIT")
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if not failed:
                raise
            log.warning("the library's change mark could not be moved after a failed fill", exc_info=True)
        finally:
            conn.close()
