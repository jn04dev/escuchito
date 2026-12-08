"""Session titling chain and Windows-safe transcript names.

The chain is deliberately small and ordered:

1. An optional title supplied when capture starts.
2. An end-of-session prompt, enabled unless the preference says otherwise.
3. A bilingual first-content-words fallback when the prompt is skipped.
4. An explicit rename operation for a recent session.

This module owns title selection and the filename token. Publishing remains the
owner of rendering and atomic file installation. Renames reuse its atomic helper
instead of growing a second file-move implementation here.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from ._timeutil import iso as _iso, now as _default_now, parse as _parse
from .publish import atomic_publish

log = logging.getLogger(__name__)


FALLBACK_TITLE = "capture"
MAX_HEURISTIC_WORDS = 4
NAMING_PROMPT_PREFERENCE = "titling.naming_prompt_enabled"

_FORBIDDEN = frozenset('<>:"/\\|?*')
_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{number}" for number in range(1, 10)}
    | {f"LPT{number}" for number in range(1, 10)}
)
_WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
_LEADING_STRUCTURAL_RE = re.compile(r"^\s*\[[^\]]*\]\s*")

# Common function words and speech fillers in both supported languages. Matching
# uses casefolded tokens, while the returned words retain their original accents.
_STOP_WORDS = frozenset(
    {
        # English
        "a", "ah", "an", "and", "are", "as", "at", "be", "been", "but",
        "by", "er", "erm", "for", "from", "had", "has", "have", "he", "her",
        "hers", "him", "his", "hmm", "i", "if", "in", "into", "is", "it",
        "its", "like", "me", "my", "of", "oh", "ok", "okay", "on", "or",
        "our", "ours", "she", "so", "that", "the", "their", "theirs", "them",
        "they", "this", "to", "uh", "um", "us", "was", "we", "well", "were",
        "with", "yeah", "yes", "you", "your", "yours",
        # Spanish
        "al", "algo", "bueno", "con", "de", "del", "eh", "el", "ella", "ellas",
        "ellos", "em", "en", "era", "eran", "es", "esta", "estas", "este",
        "estos", "esto", "fue", "la", "las", "le", "les", "lo", "los", "me",
        "mi", "mis", "mmm", "ni", "nos", "nosotras", "nosotros", "o", "para",
        "pero", "por", "pues", "que", "se", "sin", "son", "su", "sus", "sí",
        "tu", "tus", "tú", "un", "una", "unas", "uno", "unos", "usted",
        "ustedes", "vale", "y", "yo", "él",
    }
)


@dataclass(frozen=True)
class TitleChoice:
    """A selected display/filename title and its frozen-schema source."""

    title: str
    source: str


@dataclass(frozen=True)
class RenameResult:
    """The stored title and optional published path after a rename."""

    title: str
    path: Optional[Path]


def sanitize_title(value: Optional[str], fallback: str = FALLBACK_TITLE) -> str:
    """Return one safe filename component while preserving readable Unicode.

    Windows-forbidden punctuation and control characters become spaces. Runs of
    whitespace are collapsed and a trailing dot or space is removed. Reserved
    device basenames receive a safe prefix. Ordinary accented Latin text is not
    normalised or case-folded, so a title such as ``Reunión de prueba`` survives
    byte for byte.
    """
    text = "" if value is None else str(value)
    cleaned = "".join(
        " " if char in _FORBIDDEN or unicodedata.category(char) == "Cc" else char
        for char in text
    )
    cleaned = " ".join(cleaned.split()).rstrip(". ")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback

    # Windows reserves these names even when followed by a file extension.
    basename = cleaned.split(".", 1)[0].rstrip(". ").casefold().upper()
    if basename in _RESERVED:
        cleaned = "_" + cleaned
    # A word-count limit does not bound languages without spaces. Reserve room
    # below the 255-byte component limit for timestamps, collision suffixes and
    # the publisher's .tmp- prefix. Decode only complete UTF-8 characters.
    cleaned = cleaned.encode("utf-8")[:180].decode("utf-8", errors="ignore").rstrip(". ")
    return cleaned or FALLBACK_TITLE


def first_words_heuristic(
    transcript: Optional[str], max_words: int = MAX_HEURISTIC_WORDS
) -> str:
    """Derive stable leading content words from Spanish or English speech.

    Leading transcript markers such as ``[0:00:00 - 0:00:05]`` are ignored.
    Function words and common fillers in either language are skipped. Original
    word spelling and accents are retained. Empty or filler-only input resolves to
    ``capture``.
    """
    if max_words < 1:
        raise ValueError("max_words must be at least 1")
    content: list[str] = []
    for line in (transcript or "").splitlines() or [transcript or ""]:
        line = _LEADING_STRUCTURAL_RE.sub("", line)
        for word in _WORD_RE.findall(line):
            if word.casefold() in _STOP_WORDS:
                continue
            content.append(word)
            if len(content) == max_words:
                return sanitize_title(" ".join(content))
    return sanitize_title(" ".join(content)) if content else FALLBACK_TITLE


def resolve_title(
    transcript: Optional[str],
    start_title: Optional[str] = None,
    end_title: Optional[str] = None,
) -> TitleChoice:
    """Resolve the exact priority order without touching the database."""
    if start_title is not None and start_title.strip():
        return TitleChoice(sanitize_title(start_title), "user_start")
    if end_title is not None and end_title.strip():
        return TitleChoice(sanitize_title(end_title), "user_prompt")
    return TitleChoice(first_words_heuristic(transcript), "heuristic")


def timestamp_prefix(started_at: str | datetime, seconds: bool = False) -> str:
    """Format the Windows-safe local session prefix ``YYYY-MM-DD HHMM``.

    ``seconds=True`` widens it to ``YYYY-MM-DD HHMMSS``, the disambiguator publish
    uses when two sessions in the same minute would collide on one filename."""
    started = _parse(started_at) if isinstance(started_at, str) else started_at
    return started.strftime("%Y-%m-%d %H%M%S" if seconds else "%Y-%m-%d %H%M")


def transcript_filename(
    started_at: str | datetime, title: Optional[str], seconds: bool = False
) -> str:
    """Build ``YYYY-MM-DD HHMM - <safe title>.md`` (SAT-G1).

    This is the SINGLE naming authority for published transcripts: publish.py
    delegates here rather than deriving its own name, so a transcript carries the
    same convention whether it was just published or later renamed."""
    return f"{timestamp_prefix(started_at, seconds)} - {sanitize_title(title)}.md"


def naming_prompt_enabled(conn: sqlite3.Connection) -> bool:
    """Read the default-ON end prompt preference from ``meta``."""
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (NAMING_PROMPT_PREFERENCE,)
    ).fetchone()
    if row is None:
        return True
    return str(row[0]).strip().casefold() not in {"0", "false", "off", "no"}


def set_naming_prompt_enabled(conn: sqlite3.Connection, enabled: bool) -> None:
    """Persist the end prompt preference without adding schema."""
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (NAMING_PROMPT_PREFERENCE, "on" if enabled else "off"),
    )


def _session_row(conn: sqlite3.Connection, session_id: int):
    row = conn.execute(
        "SELECT id, started_at, user_title, title_source, transcript_path, "
        "naming_prompt FROM sessions WHERE id=?",
        (session_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"no session id={session_id!r}")
    return row


def _transcript_text(conn: sqlite3.Connection, session_id: int) -> str:
    """Read ASR text in segment/sub-segment order for the fallback heuristic."""
    parts: list[str] = []
    rows = conn.execute(
        "SELECT asr_segments FROM segments WHERE session_id=? "
        "AND asr_segments IS NOT NULL ORDER BY seq",
        (session_id,),
    ).fetchall()
    for row in rows:
        entries = json.loads(row[0])
        for entry in entries:
            if len(entry) > 2 and str(entry[2]).strip():
                parts.append(str(entry[2]))
    return " ".join(parts)


def set_start_title(
    conn: sqlite3.Connection,
    session_id: int,
    title: Optional[str],
    now: Optional[datetime] = None,
) -> Optional[TitleChoice]:
    """Apply an optional start title. Blank input means the opportunity declined."""
    _session_row(conn, session_id)
    if title is None or not title.strip():
        return None
    choice = TitleChoice(sanitize_title(title), "user_start")
    now = now if now is not None else _default_now()
    conn.execute(
        "UPDATE sessions SET user_title=?, title_source='user_start', "
        "naming_prompt='off', updated_at=? WHERE id=?",
        (choice.title, _iso(now), session_id),
    )
    return choice


def _apply_heuristic(
    conn: sqlite3.Connection,
    session_id: int,
    transcript: Optional[str],
    prompt_state: str,
    now: datetime,
) -> TitleChoice:
    text = transcript if transcript is not None else _transcript_text(conn, session_id)
    choice = TitleChoice(first_words_heuristic(text), "heuristic")
    conn.execute(
        "UPDATE sessions SET user_title=?, title_source='heuristic', "
        "naming_prompt=?, updated_at=? WHERE id=?",
        (choice.title, prompt_state, _iso(now), session_id),
    )
    return choice


def end_session_title_hook(
    conn: sqlite3.Connection,
    session_id: int,
    transcript: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[TitleChoice]:
    """Run the end-of-session title hook.

    A start title suppresses the prompt. With the default-ON preference, one
    key-only ``naming_prompt`` event is emitted and the function returns ``None``.
    With the preference disabled, the heuristic is applied immediately and
    returned. Repeated calls do not duplicate a pending event.
    """
    row = _session_row(conn, session_id)
    if row["user_title"]:
        return TitleChoice(str(row["user_title"]), str(row["title_source"]))
    if row["naming_prompt"] == "pending":
        return None

    now = now if now is not None else _default_now()
    if not naming_prompt_enabled(conn):
        return _apply_heuristic(conn, session_id, transcript, "skipped", now)

    conn.execute(
        "UPDATE sessions SET naming_prompt='pending', updated_at=? WHERE id=?",
        (_iso(now), session_id),
    )
    conn.execute(
        "INSERT INTO events (kind, payload, created_at) VALUES (?, ?, ?)",
        (
            "naming_prompt",
            json.dumps({"session_id": session_id}, separators=(",", ":")),
            _iso(now),
        ),
    )
    return None


def answer_naming_prompt(
    conn: sqlite3.Connection,
    session_id: int,
    title: Optional[str],
    transcript: Optional[str] = None,
    now: Optional[datetime] = None,
) -> TitleChoice:
    """Accept an end title, or use the heuristic when the user declines."""
    _session_row(conn, session_id)
    now = now if now is not None else _default_now()
    if title is None or not title.strip():
        return _apply_heuristic(conn, session_id, transcript, "skipped", now)

    choice = TitleChoice(sanitize_title(title), "user_prompt")
    conn.execute(
        "UPDATE sessions SET user_title=?, title_source='user_prompt', "
        "naming_prompt='answered', updated_at=? WHERE id=?",
        (choice.title, _iso(now), session_id),
    )
    return choice


def session_filename(conn: sqlite3.Connection, session_id: int) -> str:
    """Return the final name implied by a session's stored title."""
    row = _session_row(conn, session_id)
    return transcript_filename(str(row["started_at"]), row["user_title"])


def rename_session(
    conn: sqlite3.Connection,
    session_id: int,
    title: str,
    now: Optional[datetime] = None,
) -> RenameResult:
    """Rename a recent session and its published transcript when one exists.

    Unpublished sessions only need the metadata update. Published files keep their
    directory and receive the standard timestamp-prefixed name. A conflicting
    destination is refused rather than overwritten. The file move uses publish's
    existing atomic helper.
    """
    if not title.strip():
        raise ValueError("rename title must not be blank")
    safe_title = sanitize_title(title)
    now = now if now is not None else _default_now()
    moved_from: Optional[Path] = None
    moved_to: Optional[Path] = None

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _session_row(conn, session_id)
        current = Path(row["transcript_path"]) if row["transcript_path"] else None
        target: Optional[Path] = None
        if current is not None:
            if not current.exists():
                raise FileNotFoundError(current)
            target = current.with_name(
                transcript_filename(str(row["started_at"]), safe_title)
            )
            if target != current:
                # lexists, NOT exists: this guard must agree with the no-clobber
                # installer below, which uses os.link and fails EEXIST on a DANGLING
                # symlink that exists() follows and reports absent. With exists() the
                # guard passed and the install then raised, so rename failed
                # PERMANENTLY instead of reporting the destination as occupied.
                if os.path.lexists(target):
                    raise FileExistsError(target)
                # NO-CLOBBER. The check above is not atomic with the install:
                # a OneDrive sync or any other writer creating `target` in between used
                # to have its file silently replaced. Renaming a transcript may never
                # destroy a file this session does not own, so the install itself must
                # refuse an occupied destination rather than trusting the check.
                atomic_publish(current, target, overwrite=False)
                moved_from, moved_to = current, target

        conn.execute(
            "UPDATE sessions SET user_title=?, title_source='rename', "
            "transcript_path=?, updated_at=? WHERE id=?",
            (
                safe_title,
                str(target) if target is not None else None,
                _iso(now),
                session_id,
            ),
        )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        if moved_from is not None and moved_to is not None and moved_to.exists():
            # Compensating move back, also NO-CLOBBER: the original path was vacated by
            # us and is normally free, but if anything occupied it meanwhile, restoring
            # must not destroy that file. A failed restore leaves the transcript at
            # `moved_to` (nothing is lost) and must NOT mask the original error.
            try:
                atomic_publish(moved_to, moved_from, overwrite=False)
            except Exception:
                log.exception(
                    "rename rollback could not restore %s to %s; transcript remains "
                    "at %s", moved_to, moved_from, moved_to,
                )
        raise

    return RenameResult(safe_title, target)
