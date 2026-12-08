"""A clip an edit left stale: the worker's half (SPK-5, SPK-13; ruling ADV1-R). The rule
and the records it reads are ``stale_clips``'s. The voiceprint step (``voice_job``) runs
it at each pass, whatever the suggestion switch says: it compares no voices and stores
nothing about one.

CUT AGAIN. While a recording's audio is kept, a withdrawn clip is cut again at the next
pass, from the speaker's turns as they are now, by lane L11's ``clips.window`` and
``clips.write`` (installed through ``atomic_publish``), one clip per pass. The RPC path
decodes nothing. Only the kept segment that holds the speaker's longest stretch is
decoded: the one L11's window cuts from, since it takes the middle of that stretch and
stays inside its segment. A speaker the cut finds no longer withdrawn when it reads it
(an Undo since the pass listed it) is not cut. The fresh clip is recorded in place of
the stale one, in one transaction and only if the speaker and the recording's turns are
what the cut read, still withdrawn (an edit or Undo made meanwhile wins: the clip is cut
again at a later pass if it is still withdrawn then). Its file is named for
its window (``<recording>-<label>-<ms>.m4a``), never the stale clip's name, so the file
an Undo would restore keeps playing the window it named. Once the audio has expired
(SPK-13), nothing is cut: the clip stays withdrawn and its file stays, named by its row.

ITS OWN SPEECH (ruling ADV3-R). ``clips.window`` widens the longest stretch to five
seconds within its segment, not within the speaker's turns. So a fresh clip is recorded,
and its withdrawal cleared, only when its five seconds lie wholly inside the speaker's
own turns as the cut read them, with no gap (``stale_clips.owned``: one turn, or turns of
its own that touch). The cut first asks whether any five seconds of the segment it would
decode are (``stale_clips.room``, from the turns alone): if none, nothing is decoded.
Either way, such a speaker keeps its clip withdrawn, no file is written and the cut ends
its count; it is marked (``UNCUT``, its turns as a key) and not cut again, across
restarts, while its own turns are those (an Undo back to them included).

THE WORKER'S TICK. The cut yields as the worker's other units do: after its one decode
it answers the worker's commands (``ctx.between_units``, no transaction open) and, when
the worker is stopping (``ctx.stop``), encodes and records nothing; the clip stays
withdrawn, is cut again at a later pass and the stop counts nothing. So a cut holds the
tick for one segment's decode and a five-second encode: no longer than one speaker of a
voiceprint unit, which decodes at least the segment that holds its speech before it
yields.

OLD FILES. Each pass first removes the clip files of the recordings marked for a look
(``collect``) that no speaker row names and the app's Undo record does not hold
(``stale_clips``, THE UNDO'S FILES); a recording is marked before a cut writes its file,
so a cut cut short leaves nothing behind. Only regular files named as clips of a
recording that has speaker rows go (lane L11's job never writes for one), each removed
through the clips folder it opened, never through a link. A recording whose files could
not all be removed keeps its mark and is looked at again ``RETRY_S`` later (a removal
fails for a reason in the file system, a permission or a folder that is a link, which no
change in the library mends; a look at every pass would log that fault every second); a
file found gone meanwhile is gone, and the look goes on to the others.

A cut that fails (a kept file that cannot be decoded, the clips folder not the step's
own) is logged; it touches no transcript and no other recording (NFR-6). It, and a clip
that cannot be cut (its audio expired, or no kept audio holds the speaker's turns), is
looked at again only once the library's change counter has moved (every speaker edit
moves it) or the worker restarts, so a pass costs one indexed read of the marks.

CRASHES. A cut that kills the worker would repeat at every start. It is counted as a
voiceprint unit is, by the same code under its own key (``voice_failures.CUTS``), never
against a voiceprint unit: recorded as under way before it begins, cleared after; one
found there at the next worker start (``start_up``) counts against that speaker's cut
unless PD-4's marker says the app stopped the worker on purpose. A cut that died
``attempts.FAIL_AT`` times in a row is passed over until its speaker or the recording's
turns change (``_key``), its clip still withdrawn; a cut that runs to its end ends the
count. A cut that raises, or meets a stop, clears the record and counts nothing.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import NamedTuple

from ..db.tx import immediate_transaction
from ..library import change_mark
from . import clips, embed, stale_clips, store, voice_failures
from .diarize import SessionAudio

log = logging.getLogger(__name__)

TEMP_DIR = "clips-tmp"
_NAME = re.compile(r"^(\d+)-\d+(?:-\d+)?\.m4a$")   # L11's <recording>-<label>.m4a, and the cuts here
_put_off: dict = {}   # (store, speaker id) -> the library's change counter when its cut was put off
_CUT, _NONE, _STOPPED, _FAILED = "cut", "none", "stopped", "failed"   # how a cut ended
_SHORT = "short"   # no five seconds of the speaker's own turns in its segment: nothing decoded
_UNOWNED = "unowned"   # decoded, but ``clips.window``'s five seconds are not wholly its own
RETRY_S = 600.0   # a look at old files that failed is made again after this long
_look_failed: dict = {}   # (store, recording id) -> ``time.monotonic()`` when a look at its files failed
UNCUT = "speakers.clip.uncut."   # + speaker id: its turns (``_turns``) when its cut found none of its own

# Read from the marks' own keys (``meta``'s primary key): no scan of every speaker each pass.
_WITHDRAWN = (
    "SELECT k.id, k.session_id, k.label FROM meta w JOIN speakers k ON k.id = CAST(substr(w.key, ?) AS INTEGER) "
    "JOIN sessions s ON s.id = k.session_id WHERE w.key > ? AND w.key < ? "
    "AND k.merged_into IS NULL AND s.speakers_status = 'ready' ORDER BY k.session_id DESC, k.label")


class _Cut(NamedTuple):
    """A cut as ``voice_failures.CUTS`` counts it."""

    session_id: int   # its recording
    who: int          # its speaker: its deaths in a row count against it
    key: str          # what it is (``_key``)


def reconcile(ctx) -> int:
    """One pass: the old files go, then one withdrawn clip is cut again. Returns how much
    was done (files removed, clips cut)."""
    conn, paths = ctx.conn, ctx.paths
    h = stale_clips.held(conn)
    if h is not None and (h["session_id"] is None or store.deleted(conn, h["session_id"])):
        with immediate_transaction(conn):   # Undo refuses a deleted recording
            stale_clips.release(conn, only=h["token"])
    done = collect(conn, paths)
    marks, counter = stale_clips.WITHDRAWN, _counter(conn)
    given_up = voice_failures.CUTS.failed(conn)
    for k, sid, label in conn.execute(_WITHDRAWN, (len(marks) + 1, marks, marks + "~")).fetchall():
        key = (str(paths.store), k)
        if key in _put_off and _put_off[key] == counter:
            continue   # nothing in the library has changed since it was put off
        if store.deleted(conn, sid):
            _put_off[key] = counter
            continue
        state = _state(conn, sid, k)
        if not state[1]:
            continue   # an Undo since the list was read restored its clip: nothing to cut
        if _uncut(conn, k) == _turns(k, state):
            _put_off[key] = counter   # no five seconds of its own in these turns: none until they change
            continue
        cut = _Cut(sid, k, _key(k, state))
        if given_up.get(k) == cut.key:
            _put_off[key] = counter   # it killed the worker FAIL_AT times in a row (CRASHES)
            continue
        voice_failures.CUTS.set_running(conn, cut)   # before it begins: a death in it is counted
        try:
            outcome = _cut(ctx, sid, k, label, state)
        except store.AudioGone:
            outcome = _NONE   # its audio expired: nothing is cut (SPK-13)
        except Exception:  # noqa: BLE001 - a clip never touches a transcript (NFR-6)
            log.exception("clips: speaker %s of recording %s could not be cut again", k, sid)
            outcome = _FAILED
        finally:
            try:
                _remove_tree(paths)
            except OSError:
                log.exception("clips: could not remove the temporary folder")
        voice_failures.CUTS.set_running(conn, None, ended=k if outcome in (_CUT, _SHORT, _UNOWNED) else None)
        if outcome in (_SHORT, _UNOWNED):
            with immediate_transaction(conn):
                conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                             "value = excluded.value", (UNCUT + str(k), _turns(k, state)))
        if outcome in (_NONE, _FAILED, _SHORT, _UNOWNED):
            _put_off[key] = counter   # expired, failed, no turn in kept audio or none its own: until a change
        if outcome not in (_NONE, _SHORT):
            return done + 1   # one cut per pass: cut, failed, not its own, or left at a stop (not put off)
    return done


def _counter(conn):
    """The library's change counter (``change_mark``): every speaker edit moves it."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (change_mark.KEY,)).fetchone()
    return row[0] if row else None


def collect(conn, paths) -> int:
    """Remove the clip files of the recordings marked for a look that no speaker row names
    and the Undo record does not hold; returns how many went. A recording whose files
    could not all be removed keeps its mark, looked at again ``RETRY_S`` later."""
    now, store_key = time.monotonic(), str(paths.store)

    def due(sid) -> bool:
        since = _look_failed.get((store_key, sid))
        return since is None or now - since >= RETRY_S
    if not any(due(sid) for sid in stale_clips.checks(conn)):
        return 0
    with immediate_transaction(conn):   # one view of the marks, the rows and the record
        marks = {sid: v for sid, v in stale_clips.checks(conn).items() if due(sid)}
        h = stale_clips.held(conn)
        keep = {}
        for sid in marks:
            names = {Path(r[0]).name for r in conn.execute(
                "SELECT clip_path FROM speakers WHERE session_id = ? AND clip_path IS NOT NULL", (sid,))}
            if conn.execute("SELECT 1 FROM speakers WHERE session_id = ? LIMIT 1", (sid,)).fetchone():
                keep[sid] = names | (h["names"] if h is not None and h["session_id"] == sid else set())
    gone, failed = _remove(paths, keep) if keep else (0, set())
    for sid in marks:
        if sid in failed:
            _look_failed[(store_key, sid)] = now
        else:
            _look_failed.pop((store_key, sid), None)
    with immediate_transaction(conn):
        stale_clips.unmark(conn, {sid: v for sid, v in marks.items() if sid not in failed})
    return gone


def _remove(paths, keep: dict) -> tuple:
    """Remove the clip files of ``keep``'s recordings that it does not name. Returns how
    many went and the recordings whose files could not all be removed: all of them when
    the folder cannot be opened or read (a link: ``clips.NotOwnFolder``)."""
    try:
        folder = clips.own_folder(paths.home, paths.clips_dir, make=False)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 0, set()   # no clips folder: nothing to remove
    except OSError:
        log.exception("clips: the old clip files of recording(s) %s were not removed", sorted(keep))
        return 0, set(keep)
    gone, failed = 0, set()
    try:
        names = os.listdir(fd)
    except OSError:
        log.exception("clips: the old clip files of recording(s) %s were not removed", sorted(keep))
        names, failed = [], set(keep)
    try:
        for name in names:
            m = _NAME.match(name)
            if m is None or int(m.group(1)) not in keep or name in keep[int(m.group(1))]:
                continue
            try:
                if stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=fd)
                    gone += 1
            except FileNotFoundError:
                continue   # gone already: the others are still looked at
            except OSError:
                log.exception("clips: the old clip file %s was not removed", name)
                failed.add(int(m.group(1)))
        return gone, failed
    finally:
        os.close(fd)


def start_up(conn, paths, marker_at_start=None) -> bool:
    """At worker start: whether a cut was found under way. It was cut short, and counts as
    ``voice_failures.CUTS.reclaim`` says (CRASHES), against PD-4's marker as the worker
    found it at its start (``marker_at_start``); what it left in the temporary folder goes."""
    found = voice_failures.CUTS.reclaim(conn, paths, marker_at_start)
    try:
        _remove_tree(paths)
    except OSError:
        log.exception("clips: could not remove the temporary folder")
    return found


def _key(k: int, state: tuple) -> str:
    """What a cut is: its speaker and the state it read (``_state``). A change of the
    speaker's clip or of the recording's turns makes a new cut, whose count is 0."""
    return hashlib.sha256(json.dumps([k, state]).encode()).hexdigest()[:16]


def _turns(k: int, state: tuple) -> str:
    """The speaker's own turns in the state a cut read, as a key. Its window depends on
    them and on where other speakers speak over them, which no edit changes without
    changing them (an edit only gives speech from one speaker to another)."""
    return hashlib.sha256(json.dumps([[s, e] for who, s, e in state[2] if who == k]).encode()).hexdigest()[:16]


def _uncut(conn, k: int):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (UNCUT + str(k),)).fetchone()
    return row[0] if row else None


def _state(conn, sid: int, k: int) -> tuple:
    """What a cut depends on: the speaker's clip and merge, whether it is withdrawn, and
    the recording's turns."""
    row = conn.execute("SELECT clip_path, clip_at_s, merged_into FROM speakers WHERE id = ?", (k,)).fetchone()
    return (tuple(row), bool(stale_clips.withdrawn(conn, [k])), tuple(tuple(r) for r in conn.execute(
        "SELECT speaker_id, start_s, end_s FROM speaker_turns WHERE session_id = ? ORDER BY start_s, end_s, "
        "speaker_id", (sid,))))


def _segment(turns: list, segments: list, k: int):
    """The kept segment holding ``k``'s longest stretch, as ``clips.window`` finds it: its
    longest solo stretch (else its longest turn), cut where segments meet; the first of
    equals."""
    spans = embed.solo_spans(turns).get(k) or [[s, e] for s, e, who in turns if who == k]
    parts = [(min(e, seg.base_s + seg.length_s) - max(s, seg.base_s), seg) for s, e in spans for seg in segments]
    parts = [p for p in parts if p[0] > 0]
    return max(parts, key=lambda p: p[0])[1] if parts else None


def _cut(ctx, sid: int, k: int, label: int, state: tuple) -> str:
    """``_CUT`` when the cut ran to its end (its clip recorded, or left for a later pass
    when the recording changed meanwhile); ``_NONE`` when no kept segment holds the
    speaker's turns; ``_STOPPED`` when the worker is stopping (nothing encoded or recorded)."""
    conn, paths = ctx.conn, ctx.paths
    turns = [(s, e, who) for who, s, e in state[2]]
    seg = _segment(turns, store.segments(conn, sid), k)
    if seg is None:
        return _NONE
    top = seg.base_s + seg.length_s
    own = [(s, e) for s, e, who in turns if who == k]
    if not stale_clips.room(own, seg.base_s, top):
        log.info("clips: speaker %s of recording %s has no five seconds of its own to cut", k, sid)
        return _SHORT
    local = [(max(s, seg.base_s) - seg.base_s, min(e, top) - seg.base_s, who) for s, e, who in turns
             if min(e, top) > max(s, seg.base_s)]
    with immediate_transaction(conn):
        stale_clips.check(conn, sid)   # before a file is written: one left half-recorded goes
    work = clips.own_folder(paths.home, paths.home / TEMP_DIR / str(sid), new=True)
    audio = SessionAudio.decode([seg], work)
    ctx.between_units()   # the worker's commands are answered (THE WORKER'S TICK)
    if ctx.stop.is_set():
        log.info("clips: speaker %s of recording %s left for later (the worker is stopping)", k, sid)
        return _STOPPED
    start, seconds = clips.window(audio, local, k)
    if not stale_clips.owned(own, seg.base_s, top, seg.base_s + start, seconds):
        log.info("clips: speaker %s of recording %s: its window is not wholly its own; not recorded", k, sid)
        return _UNOWNED
    at_s = audio.to_session(start, start + seconds)[0][0]
    final = clips.write(audio, start, seconds, paths, f"{sid}-{label}-{round(at_s * 1000)}.m4a", work)
    with immediate_transaction(conn):
        if _state(conn, sid, k) != state or store.deleted(conn, sid):
            log.info("clips: recording %s changed while speaker %s was cut; cut again later", sid, k)
            return _CUT
        conn.execute("UPDATE speakers SET clip_path = ?, clip_at_s = ? WHERE id = ?", (str(final), round(at_s, 3), k))
        stale_clips.set_withdrawn(conn, [k], ())
        change_mark.bump(conn)
    log.info("clips: speaker %s of recording %s has a fresh clip", k, sid)
    return _CUT


def _remove_tree(paths) -> None:
    """Remove ``<home>/clips-tmp``: a real folder only, never through a link."""
    try:
        folder = clips.own_folder(paths.home, paths.home / TEMP_DIR, make=False)
    except FileNotFoundError:
        return
    shutil.rmtree(folder)
