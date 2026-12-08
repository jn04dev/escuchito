"""``export.write``: the open recording or a selection, written into the export folder (UI-8).

A service module of the service list (``services.py``, plan 6.2), filled by lane L13. A
long call (spec appendix B, SAT-28): the handler checks the request and returns
``{"job_id"}`` at once; the job (``jobs``) writes one file per recording, in the order
asked, and reports through ``job_progress``: ``progress`` ``{"done", "total"}``, then the
``result`` ``{"folder", "files", "failed"}``: each file ``{"id", "path"}`` (and
``names_left_out`` below), each failure ``{"id", "code", "error"}``. One recording that
cannot be exported stops no other; its ``code`` says why, for the reader to show in the
app's language, and ``error`` says it in English: ``deleted`` (in Deleted), ``not_found``
(no such recording, or in the Trash), ``no_transcript`` (none yet), ``unreadable`` (its
published file cannot be read), ``write_failed`` (the export folder refused the file) or
``error`` (anything else). A cancel, or the app stopping, ends the job between recordings.

Parameters: ``ids`` (required: recording ids, each once), ``format`` (required:
``markdown`` or ``text``), ``names`` and ``timestamps`` (default true; ``timestamps`` is
for plain text, as a Markdown line carries its own times). Anything else is refused.

THE TWO FORMATS (spec SAT-18, golden formats).

* Markdown, the full record: the published file from ``<home>/library``, byte for byte.
  With names on, a name line (after an empty line) goes before each run of speech lines
  by one speaker, and nothing else changes: no line is split, moved or rewritten, so the
  front matter, every ``[MARKED HH:MM:SS]`` line of the marker contract and every notice
  of withheld or failed audio stay as published. A line goes under the speaker who holds
  most of it (the read model's ``speaker``, ``library.query.recording_view``); in a
  recording with speakers, lines no speaker holds go under "Unknown speaker" rather than
  under the name before them, and a recording with no speakers gets no name line. Names are
  placed only when the file's speech lines are the recording's, one for one; otherwise
  the file is written unchanged and its entry says ``"names_left_out": "file_differs"``
  (never for a recording with no speakers, which has no name to leave out).
* Plain text, the reading copy: built from the read model, with lines cut where the
  speaker changes (``pieces``): the title, the date it was recorded (or imported), then
  each turn under its name and start time (the same "Unknown speaker" rule).

The file's name is the one 0.2.10's Send to vault gave: ``<the title's file
name> - <session token>``, from the title the library shows, ``.md`` or ``.txt``, and
``(2)``, ``(3)`` and on when the name exists. A file is staged in the home and installed by
``atomic_publish`` without overwriting (MIG-4); the export folder gets text files only
(AUD-7). Words a file carries (the date, "Speaker 1") follow the app's language.
"""
from __future__ import annotations

import itertools
import logging
import os
import re
import threading
from pathlib import Path
from typing import NamedTuple, Optional

from . import review
from .export_staging import stage, sweep_staged
from .library import days, query
from .pipeline.publish import DestinationTakenError, atomic_publish
from .pipeline.titling import FALLBACK_TITLE, transcript_filename
from .pipeline.transcript_render import _fmt_elapsed

EXTENSIONS = {"markdown": ".md", "text": ".txt"}
log = logging.getLogger(__name__)


class ExportError(ValueError):
    """A request or a recording the export refuses; the message says why, and ``code``,
    for a recording, says it as one of the codes above."""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


class Request(NamedTuple):
    ids: tuple
    format: str
    names: bool
    timestamps: bool


def handlers(ctx) -> dict:
    """Method name to handler, each taking the request's params. ``ctx`` is the
    ``services.ServiceContext``."""
    def write(params):
        request = parse(params)
        return {"job_id": ctx.jobs.submit("export", lambda job: _run(ctx, request, job))}

    return {"export.write": write}


def parse(params) -> Request:
    """The request, checked before any job starts; ``ExportError`` says what is wrong."""
    if not isinstance(params, dict):
        raise ExportError("parameters must be an object")
    unknown = set(params) - set(Request._fields)
    if unknown:
        raise ExportError(f"unknown parameter(s): {', '.join(sorted(unknown))}")
    ids = params.get("ids")
    if (not isinstance(ids, list) or not ids or any(type(i) is not int for i in ids)
            or len(set(ids)) != len(ids)):
        raise ExportError("ids must be a list of recording ids, each once")
    if not isinstance(params.get("format"), str) or params["format"] not in EXTENSIONS:
        raise ExportError(f"format must be one of: {', '.join(EXTENSIONS)}")
    for flag in ("names", "timestamps"):
        if type(params.get(flag, True)) is not bool:
            raise ExportError(f"{flag} must be true or false")
    return Request(tuple(ids), params["format"], params.get("names", True), params.get("timestamps", True))


def _run(ctx, request: Request, job) -> dict:
    """The job: one file per recording, in the order asked, with ``progress`` (``done`` of
    ``total``) after each. A recording that cannot be exported is listed in ``failed``
    with the reason, and the others are still written. A cancel, or the app stopping,
    ends it before the next recording; the files already written stay."""
    paths, settings = ctx.paths(), ctx.settings()
    try:   # the staged files a crash left: no start-up hook is this module's (all frozen or final)
        sweep_staged(paths.staging_dir, paths.home)
    except OSError:   # a sweep that fails stops no export
        log.warning("could not sweep staged exports", exc_info=True)
    files, failed = [], []
    total = len(request.ids)
    job.progress(done=0, total=total)
    conn = ctx.conn()
    try:
        for done, ident in enumerate(request.ids, 1):
            if job.cancelled.is_set() or ctx.stop.is_set():
                break   # between recordings: a file is written whole or not at all
            try:
                files.append(_export_one(conn, paths, settings, ident, request))
            except Exception as exc:  # noqa: BLE001 - one recording stops no other; logged, reported
                log.warning("export of recording %s failed", ident, exc_info=True)
                code = exc.code if isinstance(exc, ExportError) else (
                    "write_failed" if isinstance(exc, OSError) else "error")
                failed.append({"id": ident, "code": code, "error": str(exc) or type(exc).__name__})
            job.progress(done=done, total=total)
    finally:
        conn.close()
    return {"folder": str(paths.transcripts_dir), "files": files, "failed": failed}


def _export_one(conn, paths, settings, ident: int, request: Request) -> dict:
    try:
        view = query.recording_view(conn, ident, day_parts=settings.day_parts)
    except LookupError as exc:   # no such recording, or in the Trash
        raise ExportError(str(exc), "not_found") from exc
    if view["deleted"]:   # as Send to vault refused a Deleted recording
        raise ExportError("Restore this recording before exporting it", "deleted")
    if not view["transcript_path"]:
        raise ExportError("This recording has no transcript yet", "no_transcript")
    entry = {"id": ident}
    if request.format == "markdown":
        try:
            content = review.transcript_path(conn, paths, ident).read_bytes()
        except (OSError, ValueError) as exc:   # moved, gone, or outside the app's folders
            raise ExportError(str(exc), "unreadable") from exc
        if request.names:
            named = with_names(content, view, settings.language)
            if named is None:
                entry["names_left_out"] = "file_differs"
            else:
                content = named
    else:
        content = plain_text(view, names=request.names, timestamps=request.timestamps,
                             language=settings.language).encode("utf-8")
    path = _install(content, paths, _stem(conn, ident, view["title"]), EXTENSIONS[request.format])
    return {**entry, "path": str(path)}


_SPEECH = re.compile(r"\[\d+:\d{2}:\d{2} - \d+:\d{2}:\d{2}\] ")   # a published speech line


def with_names(published: bytes, view, language: str = "en") -> Optional[bytes]:
    """The published file with a name line (after an empty line) before each run of speech
    lines by one speaker, and nothing else changed: no line is split, moved or rewritten
    (UI-8, SAT-18). A line goes under the speaker who holds most of it (the read model's
    ``speaker``); in a recording with speakers, lines no speaker holds are a run under
    "Unknown speaker", and a recording with none is the published file as it is, since no
    name line could be placed. None when the file's speech lines are not, one for one, the
    lines the read model renders."""
    words = WORDS.get(language, WORDS["en"])
    expected = [(f"[{_fmt_elapsed(r['start_s'])} - {_fmt_elapsed(r['end_s'])}] {r['text']}", r["speaker"])
                for r in view["rows"] if r["type"] == "line"]
    if not any(speaker for _text, speaker in expected):
        return published   # no name line to place, so none is left out, whatever the file holds
    try:
        lines = published.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return None
    spoken = [i for i, line in enumerate(lines) if _SPEECH.match(line)]
    if len(spoken) != len(expected) or any(lines[i].rstrip() != text.rstrip()
                                           for i, (text, _s) in zip(spoken, expected)):
        return None
    runs, current = {}, ...   # no run yet
    for i, (_text, speaker) in zip(spoken, expected):
        if _key(speaker) != current:
            runs[i], current = speaker, _key(speaker)
    out = []
    for i, line in enumerate(lines):
        if i in runs:   # the name line ends as the speech line it goes before ends (CRLF or LF)
            end = "\r" if line.endswith("\r") else ""
            out += [end, f"**{_label(runs[i], words)}**{end}"]
        out.append(line)
    return "\n".join(out).encode("utf-8")


# The words a file carries, in the app's language (``settings.language``).
WORDS = {
    "en": {"recorded": "Recorded {when}. Exported from Escuchito.",
           "imported": "Imported {when}. Exported from Escuchito.",
           "when": "{weekday} {day} {month} {year}, {clock}", "speaker": "Speaker {label}",
           "unknown": "Unknown speaker",
           "weekdays": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
           "months": ("January", "February", "March", "April", "May", "June", "July", "August",
                      "September", "October", "November", "December")},
    "es": {"recorded": "Grabado el {when}. Exportado desde Escuchito.",
           "imported": "Importado el {when}. Exportado desde Escuchito.",
           "when": "{weekday} {day} de {month} de {year}, {clock}", "speaker": "Hablante {label}",
           "unknown": "Hablante desconocido",
           "weekdays": ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"),
           "months": ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
                      "septiembre", "octubre", "noviembre", "diciembre")},
}


def plain_text(view, *, names: bool, timestamps: bool, language: str = "en") -> str:
    """The reading copy (UI-8, SAT-18): the title, the date, then each turn, a run of the
    read model's pieces (lines cut where the speaker changes) by one speaker, under its
    name and start time on the session clock. Only speech: notices and markers belong to
    the full record."""
    words = WORDS.get(language, WORDS["en"])
    blocks = [_one_line(view["title"] or FALLBACK_TITLE), _dated(view, words)]
    for speaker, start, text in _turns(view["rows"]):
        head = (([_label(speaker, words)] if names and speaker else [])
                + ([f"[{_clock(start)}]"] if timestamps else []))
        blocks.append("\n".join(([" ".join(head)] if head else []) + [text]))
    return "\n\n".join(blocks) + "\n"


def _turns(rows) -> list:
    """``(speaker, start_s, text)`` per turn: pieces of one speaker in a row join, those no
    speaker holds as one "Unknown speaker" when the recording has speakers; with none,
    each line is a turn of its own, with no name. A gap in the recording (a pause, a
    source switch, a part withheld, failed or cut short) ends a turn; a marker does not."""
    labelled = any(piece["speaker"] for row in rows if row["type"] == "line" for piece in row["pieces"])
    turns: list = []
    joinable = False
    for row in rows:
        if row["type"] != "line":
            joinable = joinable and row["type"] == "marked"
            continue
        for piece in row["pieces"]:
            text, speaker = _one_line(piece["text"]), piece["speaker"]
            if not text:
                continue
            if joinable and labelled and _key(turns[-1][0]) == _key(speaker):
                turns[-1][2].append(text)
            else:
                turns.append((speaker if speaker or not labelled else UNKNOWN, piece["start_s"], [text]))
            joinable = True
    return [(speaker, start, " ".join(parts)) for speaker, start, parts in turns]


def _dated(view, words) -> str:
    """When it was recorded, else imported, from the wall clock stored with it, read as
    written (its offset dropped, never applied, as the library reads it: LIB-5)."""
    recorded = view["recorded_at"] is not None
    at = days.wall_clock(view["recorded_at"] if recorded else view["imported_at"])
    when = words["when"].format(weekday=words["weekdays"][at.weekday()], day=at.day,
                                month=words["months"][at.month - 1], year=at.year, clock=f"{at:%H:%M}")
    return words["recorded" if recorded else "imported"].format(when=when)


def _clock(seconds: float) -> str:
    """A time on the session clock: ``M:SS``, or ``H:MM:SS`` from an hour on."""
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _one_line(text) -> str:
    return " ".join(str(text).split())


UNKNOWN = {"id": None, "label": None, "name": None}   # who a line no speaker holds is under


def _key(speaker):
    return speaker["id"] if speaker else None


def _label(speaker, words) -> str:
    """The speaker's person's name, else its number in the recording (SPK-2), else
    "Unknown speaker" for lines no speaker holds."""
    if not speaker or speaker["id"] is None:
        return words["unknown"]
    return _one_line(speaker["name"] or "") or words["speaker"].format(label=speaker["label"])


def _stem(conn, ident, title) -> str:
    """0.2.10's Send to vault name: the title's file name, then the
    session token, a database identifier and never user text."""
    row = conn.execute("SELECT uuid, started_at FROM sessions WHERE id = ?", (ident,)).fetchone()
    token = re.sub(r"[^a-zA-Z0-9-]", "", row["uuid"])
    return f"{Path(transcript_filename(row['started_at'], title)).stem} - {token}"


# One install at a time in each export folder, across export jobs. When the export folder
# refuses a hard link from the home (another volume, a share), ``atomic_publish`` copies
# through one hidden name per file name, ``<folder>/.tmp-<name>``; two jobs installing one
# name at once would share it, and one could report a file holding the other's bytes. The
# lock is the folder's, keyed by its device and inode (one folder by two paths shares it),
# so an install held up in one folder holds up no export to another.
_INSTALLING: dict = {}
_INSTALLING_GUARD = threading.Lock()


def _install_lock(folder: Path) -> threading.Lock:
    info = os.stat(folder)
    with _INSTALLING_GUARD:
        return _INSTALLING.setdefault((info.st_dev, info.st_ino), threading.Lock())


def _install(content: bytes, paths, stem: str, extension: str) -> Path:
    """Stage ``content`` in the home and install it in the export folder under the first
    free name: ``<stem><extension>``, then ``<stem> (2)<extension>`` and on. Never over a
    file: a name that exists (a dangling link too) is passed over, and one that appears
    while this runs makes ``atomic_publish``'s no-clobber install refuse, so the next
    number is tried. The name and the install are chosen under the folder's lock
    (``_install_lock``); the staging write is not."""
    folder = paths.transcripts_dir
    folder.mkdir(parents=True, exist_ok=True)   # as Send to vault did
    staged = stage(content, paths.staging_dir)
    try:
        with _install_lock(folder):
            for n in itertools.count(1):
                final = folder / (f"{stem}{extension}" if n == 1 else f"{stem} ({n}){extension}")
                if os.path.lexists(final):
                    continue
                try:
                    atomic_publish(staged, final, overwrite=False)
                except DestinationTakenError:
                    continue
                return final
    finally:
        staged.unlink(missing_ok=True)
