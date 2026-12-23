"""The speaker job: label who spoke when in one recording (SPK-1 to SPK-5, SPK-14, SPK-15).

The reconciler's third step (LIB-9). One call does one unit of work:

* **At the first tick after a worker start** it reclaims a job found ``running``, whatever
  ``ctx.transcription_waiting`` says, and removes the step's temporary folder. A job left
  ``running`` was cut short by a crash: ``asr.attempts.count_found`` counts it (unless
  PD-4's marker was there when the worker started, ``ctx.stop_marker_at_start``) and it
  goes back to ``pending``, or to ``failed`` at the second count, so a native crash cannot
  repeat on every start (SPK-1). That pass starts no job. The worker notes and clears
  PD-4's marker before its first pass (``Reconciler.first_pass``), so the reclaim counts
  the same on whichever pass it runs, and a job's crash is never hidden behind it.
* **At a later call**, before anything else: a write that ended a job and raised (a busy
  store past its timeout: ``store.fail``, ``no_audio`` or ``requeue``) is written again,
  and a job still found ``running`` was left by an earlier worker whose reclaim raised at
  this start: it is reclaimed now, counted the same way. Such a call does nothing else.
  Left ``running``, either job would wait for the next worker start, which would count it
  as a crash.
* **While a segment waits for transcription** it does nothing but release its models: a
  waiting segment is taken before the next speaker job starts (SPK-1). The pass read that
  before the steps ahead of this one ran, so the step asks again just before its claim.
* **Otherwise** it settles new recordings (``store.decide``). With the models installed
  (and their runtime there) and the temporary folder its own (``_own_temp``), it
  reads the setting ``speaker_threshold`` from the settings file before it claims (SPK-14:
  a change reaches the next job without a restart; a file that does not read leaves the
  queue waiting, as missing models do). Then it runs the oldest queued job whole at that
  threshold, so the speech model is never loaded during it: decode the kept audio
  (SPK-15), label each 600-second piece by itself (step 1), take each piece speaker's
  voiceprint (step 2), fold, merge and link (steps 3 to 5), number the speakers (SPK-2),
  write a clip for each (SPK-5), take each one's own voiceprint while the audio and the
  model are there (``_voices``; only with ``suggest_names`` on) and store the result. After
  each piece it calls ``ctx.between_units()`` (no transaction is open then); on
  ``ctx.stop`` it puts the job back to ``pending`` and returns, so a clean stop is never
  counted as a crash.

A failure marks the recording ``failed`` ("Speakers unavailable", with a retry) and never
touches its transcript (NFR-6). The decoded audio and the clips' working files live in
``<home>/speakers-tmp/`` and are removed when the job ends. The models are loaded for one
job and released when it ends, even while another job waits (SPK-14, as ENG-6 for
speech): the worker drains transcription before each reconciler pass, and a segment can
be captured at any moment, so NFR-2's limit holds only if these are never held when the
drain loads the speech model.
"""
from __future__ import annotations

import dataclasses
import logging
import shutil
from pathlib import Path
from typing import Optional

from ..settings import load_settings
from . import clips, constants, diarize, embed, link, store, voiceprints

log = logging.getLogger(__name__)

TEMP_DIR = "speakers-tmp"
MODELS = diarize.SpeakerModels()
_settings_unreadable = False   # the last read of the settings file failed (``_threshold``)
_owed: dict = {}   # recording id -> the write that ends its job, which raised (``_end``)
_folder_fault = False   # the temporary folder was not the step's own at the last check


def reconcile_step(ctx) -> int:
    """One unit of work; returns how much was done (0 when there was nothing to do).

    Called once per worker tick by ``reconciler.tick`` with a
    ``reconciler.ReconcileContext``. Idempotent, at most one job per call; it may raise,
    and the reconciler then logs the error and goes on to the next step (LIB-9, NFR-6)."""
    if ctx.first_tick:
        _owed.clear()   # this start's reclaim takes up every job left running
        return _start_up(ctx)
    if _owed:
        return _write_owed(ctx.conn)
    if store.running(ctx.conn):   # its reclaim at this start raised
        return _start_up(ctx)
    if ctx.transcription_waiting:
        MODELS.release()
        return 0
    done = store.decide(ctx.conn)
    session_id = store.next_pending(ctx.conn)
    if session_id is None:
        MODELS.release()
        return done
    if not MODELS.loaded and not MODELS.installed(ctx.paths):
        return done   # the speaker models are not installed: the queue waits for them
    threshold = _threshold(ctx.paths)
    if threshold is None:
        return done   # the settings file does not read: the queue waits for it
    if ctx.transcription_waiting_now():   # captured while the steps ahead of this one ran
        MODELS.release()
        return done
    if not _own_temp(ctx.paths):
        return done   # a link in place of the temporary folder: the queue waits for it
    if not store.claim(ctx.conn, session_id):
        return done
    try:
        _run(ctx, session_id, _work_dir(ctx.paths, session_id), threshold)
    except store.AudioGone:
        log.info("speakers: recording %s lost its kept audio before labelling", session_id)
        _end(ctx.conn, session_id, store.no_audio)
    except store.NotKeptYet:
        log.info("speakers: recording %s has a part not kept yet; it waits", session_id)
        _end(ctx.conn, session_id, store.requeue)
    except Exception:  # noqa: BLE001 - a speaker failure never touches the transcript
        log.exception("speakers: labelling recording %s failed", session_id)
        _drop_unrecorded_clips(ctx, session_id)
        _end(ctx.conn, session_id, store.fail)
    finally:
        # After every job, whatever waits: the worker's next tick drains transcription
        # before this step runs again, and a segment captured during or after this job
        # would load the speech model beside these (NFR-2).
        MODELS.release()
        try:
            _remove_tree(ctx.paths)
        except OSError:
            log.exception("speakers: could not remove the temporary folder")
    return done + 1


def _end(conn, session_id: int, write) -> None:
    """End this worker's hold on a job with ``write`` (``store.fail``, ``no_audio`` or
    ``requeue``). One that raises is kept and written again at the next call."""
    try:
        write(conn, session_id)
    except Exception:  # noqa: BLE001 - kept: the job must not stay running
        log.exception("speakers: the state of recording %s did not write; it is written "
                      "again at the next pass", session_id)
        _owed[session_id] = write


def _write_owed(conn) -> int:
    """Write the kept end writes, oldest first; stop at the first that raises again."""
    done = 0
    for session_id, write in list(_owed.items()):
        try:
            write(conn, session_id)
        except Exception:  # noqa: BLE001 - kept for the next call
            log.exception("speakers: the state of recording %s still does not write", session_id)
            return done
        del _owed[session_id]
        done += 1
    return done


def _threshold(paths):
    """The setting ``speaker_threshold``, read from the settings file now, before a claim;
    None while that file does not read, so that no job runs at a value the user did not
    choose (not the reconciler's last good settings either). A missing file gives the
    defaults, as at every start. A failure is logged once, not on every tick."""
    global _settings_unreadable
    try:
        threshold = load_settings(paths.home).speaker_threshold
    except Exception as exc:  # noqa: BLE001 - any failure to read means the queue waits
        if not _settings_unreadable:
            log.warning("speakers: the settings file does not read; no labelling job starts "
                        "until it does: %s", exc)
        _settings_unreadable = True
        return None
    if _settings_unreadable:
        log.info("speakers: the settings file reads again; labelling goes on")
    _settings_unreadable = False
    return threshold


def _own_temp(paths) -> bool:
    """Whether ``<home>/speakers-tmp`` is the step's own folder (made when missing),
    checked before a claim. Anything else there is a fault of the install, not of a
    recording (AUD-7): the queue waits, logged once, rather than fail one recording a tick."""
    global _folder_fault
    try:
        clips.own_folder(paths.home, paths.home / TEMP_DIR)
    except OSError as exc:
        if not _folder_fault:
            log.warning("speakers: %s; no labelling job starts until it is mended", exc)
        _folder_fault = True
        return False
    _folder_fault = False
    return True


def _work_dir(paths, session_id: int) -> Path:
    """The job's own folder ``<home>/speakers-tmp/<id>``, made new through the step's one
    folder check: decoded audio never goes through a link out of the home (AUD-7)."""
    return clips.own_folder(paths.home, paths.home / TEMP_DIR / str(session_id), new=True)


def _drop_unrecorded_clips(ctx, session_id: int) -> None:
    """A job that stored nothing leaves no clip: no row records it, so deleting the
    recording would never take it (AUD-6). Never while the recording has speaker rows,
    whose clips bear the same names. Done before the job's state moves, so a crash in
    between leaves the job ``running`` for the start-up to take up again."""
    try:
        if not store.has_speakers(ctx.conn, session_id):
            clips.remove_unrecorded(ctx.paths, session_id)
    except Exception:  # noqa: BLE001 - the job's own state must still be recorded
        log.exception("speakers: could not remove the unrecorded clips of recording %s", session_id)


def _start_up(ctx) -> int:
    for session_id in store.running(ctx.conn):
        # Cut short, so it stored nothing: its rows and ``ready`` are one transaction.
        # Its clips go before the reclaim moves it, to ``failed`` or back to the queue.
        _drop_unrecorded_clips(ctx, session_id)
    done = store.reclaim_running(ctx.conn, ctx.paths, ctx.stop_marker_at_start)
    try:
        _remove_tree(ctx.paths)
    except OSError:
        log.exception("speakers: could not remove the temporary folder")
    return done


def _remove_tree(paths) -> None:
    """Remove the step's temporary folder: a real folder only, checked as the step's own,
    never through a link (``shutil.rmtree`` removes a link inside without following it)."""
    try:
        folder = clips.own_folder(paths.home, paths.home / TEMP_DIR, make=False)
    except FileNotFoundError:
        return
    shutil.rmtree(folder)


def _run(ctx, session_id: int, work: Path, threshold: float) -> None:
    conn, paths = ctx.conn, ctx.paths
    if store.has_speakers(conn, session_id):
        raise RuntimeError(f"recording {session_id} already has speakers; they are not replaced")
    if not MODELS.load(paths, threshold):
        # Uninstalled since the check above, or the runtime raised as it was imported: the
        # install's fault, so back in the queue uncounted. After a raise (logged once) the
        # check above holds the queue until the worker restarts (ruling R34-3).
        _end(conn, session_id, store.requeue)
        return
    segments = store.segments(conn, session_id)
    audio = diarize.SessionAudio.decode(segments, work)
    pieces = []
    for offset, pcm in audio.pieces(constants.PIECE_S):
        pieces.append(_label_piece(len(pieces), pcm, offset))
        del pcm
        ctx.between_units()
        if ctx.stop.is_set():
            _end(conn, session_id, store.requeue)
            log.info("speakers: recording %s put back in the queue (the worker is stopping)", session_id)
            return
    speakers = _on_the_session_clock(audio, link.label(pieces, link.link_pieces(pieces)))
    clips.remove_unrecorded(paths, session_id)
    every_turn = [(s, e, sp.label) for sp, _ in speakers for s, e in sp.turns]
    labelled = []
    for label, (sp, turns) in enumerate(speakers, start=1):
        start, seconds = clips.window(audio, every_turn, sp.label)
        final = clips.write(audio, start, seconds, paths, clips.clip_name(session_id, label), work)
        labelled.append(store.Labelled(label, sum(e - s for s, e in turns), turns, str(final),
                                       audio.to_session(start, start + seconds)[0][0]))
    labelled = _voices(ctx, session_id, audio, segments, labelled)
    if labelled is None:
        clips.remove_unrecorded(paths, session_id)
        _end(conn, session_id, store.requeue)
        log.info("speakers: recording %s put back in the queue (the worker is stopping)", session_id)
        return
    if store.save(conn, session_id, labelled, now=ctx.clock().isoformat(), voices_on=lambda: _suggesting(paths)):
        log.info("speakers: recording %s labelled at threshold %s: %d speakers, %d pieces",
                 session_id, threshold, len(labelled), len(pieces))
    else:
        clips.remove_unrecorded(paths, session_id)
        _end(conn, session_id, store.requeue)
        log.info("speakers: recording %s changed while it was labelled; not stored", session_id)


def _suggesting(paths) -> bool:
    """Whether ``suggest_names`` is on now; a file that does not read counts as off (SPK-9)."""
    try:
        return load_settings(paths.home).suggest_names is True
    except Exception:  # noqa: BLE001 - the labels do not depend on it
        return False


def _voices(ctx, session_id: int, audio, segments: list, labelled: list) -> Optional[list]:
    """``labelled``, each speaker with enough solo speech given its own voiceprint, as the
    voiceprint step would make it later from the same audio (``voice_job``): made now, it
    needs no second decoding. Nothing while suggestions are off. A failure leaves the speakers
    after it without one, and that step hears them. None when the worker is stopping with
    speakers still to hear: nothing half heard is stored, and the job goes back in the queue."""
    if not _suggesting(ctx.paths):
        return labelled
    turns = [(s, e, sp.label) for sp in labelled for s, e in sp.turns]
    out = list(labelled)
    try:
        for i, sp in enumerate(labelled):
            if ctx.stop.is_set():
                return None
            chosen, seconds = voiceprints.plan(turns, segments, sp.label)
            if seconds >= constants.STORED_VOICEPRINT_MIN_S:
                out[i] = dataclasses.replace(sp, voice=embed.from_parts(
                    audio.speech(chosen), MODELS, min_s=constants.STORED_VOICEPRINT_MIN_S))
            ctx.between_units()
    except Exception:  # noqa: BLE001 - never the labels' fault
        log.exception("speakers: the voices of recording %s were not kept; they are heard later", session_id)
    return out


def _label_piece(index: int, pcm, offset: float) -> list:
    """Steps 1 and 2 for one piece. Where the labeller has no speaker number left, the
    pipeline labels the piece too, and is used if it finds more people in it."""
    def speakers(turns: list, main: bool) -> list:
        placed = [(s + offset, e + offset, k) for s, e, k in turns]
        return _piece(index, placed, embed.piece_voiceprints(pcm, offset, placed, MODELS), main)

    turns = MODELS.diarize(pcm)
    piece = speakers(turns, MODELS.main)
    more = MODELS.crowd(pcm, turns)
    if more is not None:
        other = speakers(more, False)
        if _people(other) > _people(piece):
            return other
    return piece


def _people(piece: list) -> int:
    """How many speakers the repair leaves of one piece (steps 3 and 4)."""
    return len(set(link.link_pieces([piece]).values()))


def _piece(index: int, turns: list, prints: dict, main: bool) -> list:
    """The piece's speakers for ``link``, each with its turns and its voiceprint; ``main``:
    Nemotron 3 labelled it."""
    by_speaker: dict = {}
    for s, e, k in turns:
        by_speaker.setdefault(k, []).append((s, e))
    return [link.PieceSpeaker(index, k, tuple(spans), prints[k].vector if k in prints else None, main)
            for k, spans in sorted(by_speaker.items())]


def _merged(spans: list) -> list:
    out: list = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1] + 1e-6:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _on_the_session_clock(audio, speakers: list) -> list:
    """``(speaker, its turns on the session clock)`` in order of first appearance on that
    clock (SPK-2); a speaker whose turns all fall outside its segments' length is left out,
    and one first heard there is placed by its first turn inside them."""
    out = []
    for sp in speakers:
        turns = _merged([part for s, e in sp.turns for part in audio.to_session(s, e)])
        if turns:
            out.append((sp, turns))
    return sorted(out, key=lambda pair: pair[1][0][0])
