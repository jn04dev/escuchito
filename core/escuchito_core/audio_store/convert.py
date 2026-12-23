"""Keep one segment's audio: convert, check, rename, record, then remove the source (AUD-2).

The order is fixed (C10): write the ``.m4a`` under a temporary name in ``<home>/kept/``;
check that its duration matches the source's within ``MAX_GAP_S``; rename it to
``<segment id>.m4a`` (``atomic_publish``, no clobber); record ``kept_audio_path`` and the
state ``kept``; only then remove the source. A crash between any two of these is undone
or finished by ``startup_cleanup`` at the next worker start: temporary files are removed,
a renamed file that was not recorded is checked and adopted, and the source of a segment
already ``kept`` is removed.

A failed conversion or check leaves the source, removes the temporary file and records
the error in ``meta`` under ``kept_audio.<segment id>`` (``{"attempts", "error", "at"}``;
the plan keeps progress state in ``meta``, not in a new column). After ``KEEP_TRIES``
failed tries the segment is ``failed`` and its recording's speakers are unavailable.
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path

from ..db.tx import immediate_transaction
from ..library import change_mark
from ..models import store
from ..pipeline.decode import decode_to_wav
from ..pipeline.publish import atomic_publish
from . import guards, states

log = logging.getLogger(__name__)

# T0-1 (RESULT - a4): the converter built into macOS and its exact arguments.
AFCONVERT = ("/usr/bin/afconvert", "-f", "m4af", "-d", "aach", "-b", "32000")
AFINFO = "/usr/bin/afinfo"
MAX_GAP_S = 0.5  # the kept file's duration matches the source's within this
# The microphone and the live pendant record a 16 kHz mono WAV, converted directly (AUD-2).
LIVE_WAV_SOURCES = ("mic", "omi")
KEEP_TRIES = 3  # the first try and at most two more (AUD-2)
# The points of AUD-2's order where a crash leaves something for ``startup_cleanup``.
FAULT_POINTS = ("written", "renamed", "recorded")
# The step's own temporary files in ``kept/``, and ``atomic_publish``'s fallback copy.
_TEMP_NAME = re.compile(r"\.keep-\d+-[0-9a-f]{32}\.(?:m4a|wav)|\.tmp-\d+\.m4a")


class KeepFailed(RuntimeError):
    """The conversion or its check failed; the source stays and the error is recorded."""


def _checkpoint(point: str) -> None:
    """One of ``FAULT_POINTS`` has been reached. Tests stop the step here to stand in for
    a crash at that point."""


def keep_one(ctx) -> int:
    """The step: on the first tick, the start-up clean-up (the call ends there when it
    found anything, so no segment is tried twice in one call); otherwise one segment kept."""
    guards.require_store(ctx.conn)
    guards.require_kept_dir(ctx.paths)
    if ctx.first_tick:
        done = startup_cleanup(ctx)
        if done:
            return done
    if _transcript_comes_first(ctx) or ctx.stop.is_set():
        return 0
    row = _next(ctx.conn)
    return _keep(ctx, row) if row is not None else 0


def _transcript_comes_first(ctx) -> bool:
    """A segment waits for transcription and one can be made (NFR-6): the step idles. With
    no usable speech model the drain claims nothing (MOD-6), so the step keeps audio
    meanwhile. "Usable" is ``settings.model`` resolving to a checked file in the model
    store, the check the engine's ``available()`` starts from; a check that fails counts
    as usable, so the step waits as before."""
    if not ctx.transcription_waiting:
        return False
    try:
        return store.resolve(ctx.settings.model, ctx.paths) is not None
    except Exception:  # noqa: BLE001 - an unknown answer keeps a transcript first
        log.warning("could not tell whether the speech model is installed", exc_info=True)
        return True


def startup_cleanup(ctx) -> int:
    """AUD-2's clean-up at worker start; returns the files it removed or adopted.

    It adopts one renamed file at most per call (its check may convert again), and none
    once the worker is stopping; the keep step's later ticks adopt the others, as
    ``_keep`` adopts before it converts. Of the files in ``kept/`` it removes only the
    step's own temporary files. A ``kept/<id>.m4a`` renamed into place but never recorded
    whose recording is in Deleted or the Trash stays: the recording's Trash plan moves it
    to the Mac Trash (``trash._unrecorded``), or, in a plan made without it, it is left
    where it is, as it may be the last copy of the audio (ADV-F1).

    Everything it acts on is read from the store before the first removal, so a store
    that cannot be read stops it with nothing removed."""
    conn, paths = ctx.conn, ctx.paths
    busy = guards.pending_sessions(conn)
    unkept = {int(row["id"]): row for row in _unkept(conn)}
    kept = conn.execute(
        f"SELECT id, session_id, media_path FROM segments WHERE {states.removable()}").fetchall()

    def free(row) -> bool:   # as the keep step's own pick: not in Deleted, no pending command
        return row["session_id"] not in busy and not guards.deleted(conn, row["session_id"])

    try:
        names = sorted(os.listdir(paths.kept_dir))
    except FileNotFoundError:
        names = []
    done = 0
    for name in names:
        if _TEMP_NAME.fullmatch(name) and _is_regular(paths.kept_dir / name):
            os.unlink(paths.kept_dir / name)
            done += 1
    for name in names:   # one adoption at most, which may convert again; the later ticks
        match = states.KEPT_NAME.fullmatch(name)   # of the keep step adopt the rest
        row = unkept.get(int(match.group(1))) if match else None
        if row is not None and free(row) and not ctx.stop.is_set():
            done += _keep(ctx, row)
            break
    for row in kept:
        if free(row) and os.path.lexists(row["media_path"]):
            done += _remove_source(conn, paths, row)
    return done


def _unkept(conn) -> list:
    """Segments the step still has to keep (``states.to_keep``: never ``legacy``,
    AUD-10), in published sessions not in Deleted or the Trash (``guards.not_deleted``),
    fewest failed tries first."""
    return conn.execute(
        "SELECT g.id, g.session_id, g.source, g.media_path FROM segments g "
        "JOIN sessions s ON s.id = g.session_id "
        "LEFT JOIN meta m ON m.key = 'kept_audio.' || g.id "
        f"WHERE {states.to_keep('g')} AND s.status = 'published' AND {guards.not_deleted('g.session_id')} "
        "ORDER BY COALESCE(json_extract(m.value, '$.attempts'), 0), g.id").fetchall()


def _next(conn):
    """The next segment to keep: not in Deleted, no pending command needs it, and its
    source is not held by one naming a recording that shares it (``guards.held``)."""
    busy = guards.pending_sessions(conn)
    for row in _unkept(conn):
        if (row["session_id"] not in busy and not guards.deleted(conn, row["session_id"])
                and not guards.held(conn, row["id"], row["media_path"], busy)):
            return row
    return None


def _keep(ctx, row) -> int:
    """AUD-2's order for one segment, adopting a renamed file left by a crash."""
    conn, paths = ctx.conn, ctx.paths
    final = states.kept_file(paths, row["id"])
    try:
        if not _adopted(row, paths, final):
            temp = _convert(row, paths)
            _checkpoint("written")
            _rename(temp, final)
            _checkpoint("renamed")
    except KeepFailed as exc:
        _record_failure(conn, row, str(exc), ctx.clock())
        return 1
    recorded = _record_kept(conn, row, final)
    if recorded is None:   # the row left "to keep" meanwhile: what it now names is not ours
        log.warning("segment %s was no longer to keep when its copy was recorded; its source "
                    "and %s are left", row["id"], final.name)
        return 0
    if not recorded:   # the source stays; so does the copy, unless ``_record_kept`` removed it
        return 0
    _checkpoint("recorded")
    _remove_source(conn, paths, row)
    return 1


def _remove_source(conn, paths, row) -> bool:
    """Remove a kept segment's source (``states.removable``), only while its checked copy
    is there as a regular file: a source is never removed in favour of a copy that is gone.
    True when it went. A source the guard leaves stays: to another segment that needs it,
    or to a sharer's Trash plan that still moves it (``SHARED``); held for now
    (``REFUSED``), the keep step does not take it again; the next worker start's clean-up
    and the segment's expiry try it again (deferred row 16).

    An import is released first, in its own committed transaction, even though the kept
    record released it: the watcher's start-up pass can copy a just-kept import back and
    set its row ``copied`` again, and the start-up clean-up then removes that copy here.
    Released before it goes, the import is not copied back at the next start (A7), unless
    the clean-up runs inside the watcher's start-up pass, between the watcher's read of
    the row and its reaching it (deferred row 19): the watcher then copies the import back
    once more, and a later start's clean-up removes that copy."""
    if not states.has_kept_file(paths, row["id"]):
        log.warning("the kept file of segment %s is missing; its source stays", row["id"])
        return False
    with immediate_transaction(conn):
        states.release_import(conn, row["id"])
    return guards.remove_source(conn, paths, int(row["id"]), row["media_path"]) == guards.REMOVED


def _rename(temp: Path, final: Path) -> None:
    """``atomic_publish`` with no clobber; on failure the temporary file goes and the try
    counts, so a lasting fault cannot leave one file per tick."""
    try:
        atomic_publish(temp, final, overwrite=False)
    except OSError as exc:
        temp.unlink(missing_ok=True)
        raise KeepFailed(f"could not rename the kept file into place: {exc}") from exc


def _adopted(row, paths, final: Path) -> bool:
    """True when ``final`` exists and passes the conversion's own check. It is removed
    only when the check shows it bad against a source that was read; when the source is
    gone or cannot be read it is left and ``KeepFailed`` raised."""
    if not os.path.lexists(final):
        return False
    if not _is_regular(final):
        raise KeepFailed(f"{final.name} is not a regular file; left in place")
    if not os.path.lexists(row["media_path"]):
        raise KeepFailed(f"{final.name} was never recorded and its source is gone, so it cannot "
                         "be checked; left in place")
    with _source_wav(row, paths) as wav:
        source_s = _duration(wav)   # KeepFailed here: the source cannot be read; final left
    try:
        if abs(_duration(final) - source_s) <= MAX_GAP_S:
            return True
    except KeepFailed:
        pass   # the renamed file cannot be read: it is bad, and the source is good
    os.unlink(final)
    return False


def _convert(row, paths) -> Path:
    """Write the checked ``.m4a`` under a temporary name in ``kept/``; returns its path.
    Every intermediate file is removed whatever happens; raises ``KeepFailed``."""
    paths.kept_dir.mkdir(exist_ok=True)
    temp = paths.kept_dir / f".keep-{int(row['id'])}-{uuid.uuid4().hex}.m4a"
    try:
        with _source_wav(row, paths) as wav:
            _run([*AFCONVERT, str(wav), str(temp)], timeout=600)
            gap = abs(_duration(temp) - _duration(wav))
        if gap > MAX_GAP_S:
            raise KeepFailed(f"the kept file's duration differs from the source's by {gap:.3f} s")
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return temp


@contextmanager
def _source_wav(row, paths):
    """The source as a WAV ``afconvert`` reads: a live WAV as it is; a pendant-stored
    ``.omiopus`` decoded as the offline drain decodes it for transcription; an import's
    copy, of any format, through ffmpeg as for transcription. A decoded WAV is a
    temporary file in ``kept/``, removed on the way out."""
    source = Path(row["media_path"])
    if not os.path.lexists(source):
        raise KeepFailed("the source is gone")
    if row["source"] in LIVE_WAV_SOURCES and source.suffix.lower() == ".wav":
        yield source
        return
    paths.kept_dir.mkdir(exist_ok=True)
    wav = paths.kept_dir / f".keep-{int(row['id'])}-{uuid.uuid4().hex}.wav"
    try:
        try:
            if source.suffix.lower() == ".omiopus":
                _decode_container(source, wav)
            else:
                decode_to_wav(source, wav)
        except Exception as exc:  # noqa: BLE001 - any decode failure is a failed try
            raise KeepFailed(f"could not decode the source: {type(exc).__name__}: {exc}") from exc
        yield wav
    finally:
        wav.unlink(missing_ok=True)


def _decode_container(container: Path, wav: Path) -> None:
    """As the offline drain decodes it for transcription (``pipeline.offline_media``)."""
    from ..capture.container_pcm import decode_container
    from ..capture.mic import stage_wav_16k_mono   # lazily: the mic's DSP imports

    pcm, _stats = decode_container(container)
    stage_wav_16k_mono(pcm, wav)


def _run(command: list, *, timeout: float) -> str:
    try:
        return subprocess.run(command, capture_output=True, text=True, check=True,
                              timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None) or exc
        raise KeepFailed(f"{Path(command[0]).name} failed: {str(detail).strip()[-500:]}") from exc


def _duration(path: Path) -> float:
    match = re.search(r"estimated duration: ([0-9.]+) sec", _run([AFINFO, str(path)], timeout=60))
    if match is None:
        raise KeepFailed(f"afinfo gave no duration for {path.name}")
    return float(match.group(1))


def _is_regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def _record_kept(conn, row, final: Path):
    """Record the checked copy: True when recorded. False (nothing written) when,
    meanwhile, the recording was planned for the Trash or a pending command came to name
    it (the command may need the source, AUD-5). Both are read in the transaction that
    records, so the source is removed only after a check made then. The copy stays for a
    recording planned for the Trash: its plan moves it to the Mac Trash when the plan was
    made after the rename (``trash._unrecorded``), and it is left where it is otherwise, as
    the source may go with the Trash or a sharer's expiry (ADV-F1). For a command, the
    copy is removed in the same transaction, before a plan can be made that lists it, and
    a later tick keeps the audio again. None (nothing written) when the row was no longer
    to keep."""
    with immediate_transaction(conn):
        if guards.in_trash(conn, row["session_id"]):
            return False
        if row["session_id"] in guards.pending_sessions(conn):
            final.unlink(missing_ok=True)
            return False
        if not states.record_kept(conn, row["id"], final):
            return None
        conn.execute("DELETE FROM meta WHERE key = ?", (f"kept_audio.{int(row['id'])}",))
        change_mark.bump(conn)
    return True


def _record_failure(conn, row, error: str, now) -> None:
    """Count one failed try; at the last, the segment is ``failed`` and the recording's
    speakers are unavailable ("the audio could not be kept", AUD-2)."""
    key = f"kept_audio.{int(row['id'])}"
    with immediate_transaction(conn):
        old = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        attempts = (json.loads(old[0]).get("attempts", 0) if old else 0) + 1
        conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) "
                     "DO UPDATE SET value = excluded.value",
                     (key, json.dumps({"attempts": attempts, "error": error[-1000:],
                                       "at": now.isoformat()})))
        if attempts >= KEEP_TRIES:
            states.record_failed(conn, row["id"], row["session_id"])
            change_mark.bump(conn)
    log.warning("keeping the audio of segment %s failed (try %d of %d): %s",
                row["id"], attempts, KEEP_TRIES, error)
