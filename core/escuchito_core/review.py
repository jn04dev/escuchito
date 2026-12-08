"""Local review library. Review metadata never modifies the source transcript.

Deletion is reversible visibility state; files exported earlier (0.2.10's Send to vault,
1.0.0's ``export.write``) remain independent files.

``metadata`` and the trash state it returns (``trash_plan``, ``trashed_at``) keep their
name, arguments and fields: the frozen pull code reads them
(``capture/device_sync/pipeline.py:289``, ``pipeline/worker_commands.py:12``; REM-2).
Fields of removed features (review states, decisions, categories, JEV) stay in old
records and are ignored (MIG-2).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from . import summary_analysis, summary_helper
from .library import change_mark
from .summary_analysis import MERGE_PROMPT  # noqa: F401 (the tests' stand-in helper reads it here)

PREFIX = "review."


def metadata(conn, ident):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (PREFIX + str(ident),)).fetchone()
    return json.loads(row[0]) if row else {}


def update(conn, ident, values, *, check=None):
    """Merge ``values`` into the record; ``check(record)`` may refuse, in the same transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not conn.execute("SELECT 1 FROM sessions WHERE id=?", (ident,)).fetchone():
            raise ValueError("transcript not found")
        data = metadata(conn, ident)
        if data.get("trashed_at") or data.get("trash_plan") is not None:
            raise ValueError("Conversation moved to Trash or cleanup interrupted; retry Empty Deleted")
        if check:
            check(data)
        data.update(values)
        change_mark.bump(conn)  # the front end refreshes on library_changed
        conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (PREFIX + str(ident), json.dumps(data, ensure_ascii=False)))
        conn.commit()
        return data
    except BaseException:
        conn.rollback()
        raise


def remember_output_root(conn, root):
    key = "review.output_roots"
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        roots = json.loads(row[0]) if row else []
        roots = list(dict.fromkeys(roots + [str(root.resolve())]))
        conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(roots)))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def transcript_path(conn, paths, ident):
    data = metadata(conn, ident)
    if data.get("trashed_at") or data.get("trash_plan") is not None:
        raise ValueError("Conversation moved to Trash or cleanup interrupted; retry Empty Deleted")
    row = conn.execute("SELECT transcript_path FROM sessions WHERE id=?", (ident,)).fetchone()
    if not row or not row[0]:
        raise ValueError("transcript not found")
    path = Path(row[0]).expanduser().resolve()
    roots_row = conn.execute("SELECT value FROM meta WHERE key='review.output_roots'").fetchone()
    historical = [Path(root) for root in json.loads(roots_row[0])] if roots_row else []
    if not any(root.resolve() in path.parents for root in (paths.library_dir, paths.transcripts_dir, *historical)):
        raise ValueError("transcript path is outside library and output folder")
    if not path.is_file():
        raise ValueError("Transcript file has been moved or is unavailable")
    return path


def helper_path():
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "bin/escuchito-summarize"
    return Path(__file__).resolve().parents[2] / "build/escuchito-summarize"


# Only full structural lines emitted by transcript_render are notices. A timestamped
# speech line containing these words remains evidence, including bracketed quotations.
_RECORDING_NOTICE = re.compile(
    r"^\s*\[(?:QUARANTINED(?:[: (])|DISCARDED(?:[: (])|TRANSCRIPTION FAILED(?:[ (])|"
    r"PAUSED\]|SOURCE |MARKED |TRUNCATED|truncated pull recovered by operator(?:[:;]|\])).*$"
)


def has_recording_notices(text):
    return any(_RECORDING_NOTICE.match(line) for line in text.splitlines())


def conversation_text(text):
    text = re.sub(r"\A---\r?\n.*?\r?\n---\r?\n", "", text, count=1, flags=re.S)
    return "\n".join(line for line in text.splitlines()
                     if not _RECORDING_NOTICE.match(line)
                     and not re.match(r"^(# .* - \d{4}-\d{2}-\d{2} \d{2}:\d{2}$|[-*] (Captured|Duration|Language \(auto-detected\)|Transcribed with):)", line))


def refresh_analysis_input(conn, ident, text):
    """Retire machine suggestions based on notices, preserving explicit human edits.

    Raw transcripts, recordings and export state are unchanged. Mixed recordings get a
    new draft using their actual speech only.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        data = metadata(conn, ident)
        if data.get("analysis_input_version") == 2 or not has_recording_notices(text):
            conn.commit()
            return data
        data["analysis_input_version"] = 2
        if not data.get("edited"):
            data.update(title="", summary="", topics=[], participants=[], analysis_error="",
                        analysis_status=summary_analysis.Status.PENDING if conversation_text(text).strip()
                        else summary_analysis.Status.NO_CONVERSATION)
        conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (PREFIX + str(ident), json.dumps(data, ensure_ascii=False)))
        conn.commit()
        return data
    except BaseException:
        conn.rollback()
        raise


def analyze(text, language="en", *, invoke=None, previous=(), resend=summary_analysis.SEND_ALL):
    """The summary fields of a transcript's record (``summary_analysis.summarise``, which
    says what is recorded and raised), from its conversation text only.

    Each request is one call of Apple's model through the helper (SUM-1;
    ``summary_helper.call``, or ``invoke(chunk, language)`` in its place). ``previous`` and
    ``resend`` are a retry's: the last attempt's ``analysis_pieces`` and the piece outcomes
    to send again.
    """
    body = conversation_text(text)
    if not body.strip():
        raise ValueError("No conversation text available")
    if invoke is None:
        helper = helper_path()
        invoke = lambda chunk, lang: summary_helper.call(chunk, lang, helper=helper)
    return summary_analysis.summarise(body, language, invoke, previous=previous, resend=resend)
