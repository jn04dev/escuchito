"""Which of the home's files a destructive path may act on: one classifier, a scope per operation.

Two code paths remove or move a recording's files for good: the kept-audio code removes
a recording's source once its checked copy is recorded, or at expiry
(``audio_store.guards``, AUD-2, AUD-5), and the Trash moves a deleted recording's files
to the Mac Trash (``trash.py``, AUD-6). Both ask ``refusal`` with their own scope, so a
new folder or format is added in one place and the two cannot disagree on what a file is.

A path is in a scope when it sits directly in one of the scope's folders under the home,
neither it nor that folder is a link, the folder's real parent is the home, and its name
is not hidden and ends in one of the scope's suffixes. ``plain_file`` then says whether
the file is a regular file with one link, which both callers require before acting.
"""
from __future__ import annotations

import os
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# Every format a recording's own audio file comes in: the microphone's and the live
# pendant's WAVs, the pendant's containers, an import's copy, kept audio and clips.
RECORDING_SUFFIXES = frozenset({".wav", ".omiopus", ".mp3", ".m4a", ".mp4", ".aac", ".flac",
                                ".ogg", ".opus", ".aiff", ".aif", ".caf"})


@dataclass(frozen=True)
class Scope:
    """What one operation may act on: files directly in ``folders`` (named under the
    home) whose suffix is in ``suffixes``."""
    name: str
    folders: tuple
    suffixes: frozenset


# A recording's source, once its checked copy is recorded or by expiry (AUD-2, AUD-5;
# ruling R24): the microphone's, the live pendant's and an import's copy in ``staging``,
# the pendant's drained containers in ``audio``. Never the quarantines (``gated``,
# ``failed``), and never kept audio or clips, which only the Trash and expiry's own
# ``kept/<id>.m4a`` reach.
SOURCE_REMOVAL = Scope("source removal", ("staging", "audio"), RECORDING_SUFFIXES)
# A deleted recording's audio on its way to the Mac Trash: today's folders, and kept
# audio and clips since 1.0.0 (AUD-6).
TRASH = Scope("trash", ("audio", "staging", "gated", "failed", "kept", "clips"), RECORDING_SUFFIXES)
# A deleted recording's private transcript on its way to the Mac Trash.
TRASH_TRANSCRIPT = Scope("trash transcript", ("library",), frozenset({".md"}))

# Why a path is outside a scope, in the order ``refusal`` checks.
OUTSIDE = "not directly in a folder this operation reaches"
LINKED = "a link, or in a folder that is one"
ESCAPES = "its folder is not directly in the home"
NOT_ELIGIBLE = "not a file this operation handles"


class NotPlainFile(ValueError):
    """Not a regular file with exactly one link (a link, a folder, or a shared file)."""


def refusal(path, home, scope: Scope) -> Optional[str]:
    """None when ``path`` is in ``scope``; otherwise why not (one of the four reasons
    above). Reads only the path's folder and whether the path itself is a link."""
    path = Path(os.path.abspath(path))
    home = Path(os.path.abspath(home))
    folder = path.parent   # lexical: resolving a link is not proof of where a file is
    if folder not in {home / name for name in scope.folders}:
        return OUTSIDE
    if folder.is_symlink() or path.is_symlink():
        return LINKED
    if folder.resolve().parent != home.resolve():
        return ESCAPES
    if path.name.startswith(".") or path.suffix.lower() not in scope.suffixes:
        return NOT_ELIGIBLE
    return None


def plain_file(path) -> Optional[os.stat_result]:
    """``lstat`` of ``path`` when it is a regular file with one link; None when nothing
    is there; ``NotPlainFile`` otherwise."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise NotPlainFile(f"{path} is not a regular file with one link")
    return info


def _fold(text: str) -> str:
    """One form for the spellings a Mac volume takes as one name: letter case, and accents
    composed (NFC) or not (NFD). NFD again last, since case folding can denormalise."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())


def same_name(other, path) -> bool:
    """The last parts of the two paths are one name, however either is spelled."""
    return _fold(os.path.basename(other)) == _fold(os.path.basename(path))


def same_file(other, path) -> bool:
    """``other`` leads to the file at ``path``, however either is spelled.

    The last parts are compared first: two paths whose last parts differ lead to one file only
    when ``other`` is a link, so any other path is passed without resolving every folder above
    it (that took 1.8 s a file at 5,000 recordings). Resolving follows links but keeps the
    spelling it was given, and APFS opens one file by several, so two real paths that differ
    only in case or accents are settled by the disk (``samefile``), which also keeps
    ``A.wav`` and ``a.wav`` apart on a volume that does."""
    other, path = os.fspath(other).rstrip("/"), os.fspath(path)
    if not same_name(other, path) and not os.path.islink(other):
        return False
    real, target = os.path.realpath(other), os.path.realpath(path)
    if real == target:
        return True
    try:
        return _fold(real) == _fold(target) and os.path.samefile(real, target)
    except OSError:   # one of them is not there
        return False
