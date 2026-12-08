"""The check record and the hashing of model files (MOD-5; moved out of ``store``).

A model file is hashed after download and again only when it changes. ``digest`` gives a
file's sha256, from the record while the file is unchanged, else read again; ``remember``
records one a download has just checked; ``sha256_of`` is the one hash every installed
model file goes through (extraction hashes each archive member as it writes it,
``installer._extract_one``). ``store`` judges the digest against the catalogue.

Standard library only, and nothing heavy at module level (``store`` imports it).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import tempfile
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

# MOD-5: a file is hashed after download and again only when its size or modification
# time changes (or it is a different file: device and inode). ``checked.json`` in the
# model's folder of the home holds the last digest of each file with what it was taken
# from, so neither another call nor another process (the worker, after the app) hashes an
# unchanged file again. A refused file is recorded too: the worker asks before every claim.
RECORD = "checked.json"
# The same entries, kept in the process as well, by the file's path. A record that cannot be
# written (a linked ``<home>/models``, a folder that refuses the write) then still spares
# this process the hash of an unchanged file, which the worker, asking every tick, would
# otherwise pay each second. An entry is kept only after its write was tried, so PD-5's
# guard, which raises there, still refuses every call that would write. A call answered
# from a record returns before any write, and entries are kept by path, so a second home
# in one process would be answered unguarded; ``Paths`` refuses a protected home when it is
# built, so production never reaches that.
_KEPT: dict = {}
# The record folders whose refused write has been logged: once each, not on every hash,
# until a write there succeeds.
_UNWRITTEN: set = set()
# A digest counts only for a file that did not change while it was read; one that changes
# on each of this many reads is refused.
HASH_TRIES = 3


def _fingerprint(info: os.stat_result) -> list:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def digest(path: Path, info: os.stat_result, record_dir: Path, follow: bool) -> Optional[str]:
    """The sha256 of the file at ``path`` (``info`` is its ``stat``): the recorded one, on disk
    or in the process, while its fingerprint holds, else read again; None when it kept
    changing (``HASH_TRIES``)."""
    record = _read_record(record_dir)
    for seen in (record.get(str(path)), _KEPT.get(str(path))):
        if isinstance(seen, dict) and seen.get("fingerprint") == _fingerprint(info):
            return str(seen.get("sha256"))
    for _ in range(HASH_TRIES):
        read = _steady_digest(path, follow)
        if read is not None:
            _note(record_dir, record, path, *read)
            return read[1]
    return None


def _steady_digest(path: Path, follow: bool) -> Optional[tuple]:
    """``(fingerprint, sha256)`` of the file at ``path``, hashed through one open descriptor,
    or None when it changed while it was read: the descriptor's fingerprint before and after
    the hash, and what ``path`` names after it, must all be the same file, unchanged."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW))
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            return None
        digest = sha256_of(fd)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    now = os.stat(path, follow_symlinks=follow)
    if _fingerprint(before) == _fingerprint(after) == _fingerprint(now):
        return _fingerprint(before), digest
    return None


def remember(path: Path, digest: str, record_dir: Path) -> None:
    """Record the digest of a file this module has just checked, so it is not read again."""
    _note(record_dir, _read_record(record_dir), path, _fingerprint(os.stat(path)), digest)


def _note(record_dir: Path, record: dict, path: Path, fingerprint: list, digest: str) -> None:
    """Add a digest to the record on disk, then to ``_KEPT``: after the write, which PD-5's
    guard may refuse by raising, and whether or not it was written."""
    record[str(path)] = seen = {"fingerprint": fingerprint, "sha256": digest}
    _write_record(record_dir, record)
    _KEPT[str(path)] = seen


def _read_record(record_dir: Path, name: str = RECORD) -> dict:
    """The record ``name`` in ``record_dir``, or ``{}`` when there is none, it cannot be read,
    or it would be reached through a link (as it would never be written through one)."""
    from .store import link_below

    if link_below(record_dir.parent, record_dir / name) is not None:
        return {}
    try:
        record = json.loads((record_dir / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _write_record(record_dir: Path, record: dict, name: str = RECORD, what: str = "check record") -> None:
    """Replace the record ``name`` in ``record_dir`` whole. A record that cannot be written
    costs another process (or this one after a restart) a hash later, so the failure is
    logged, once per folder, and not raised. The folder is checked by PD-5's guard first."""
    from ..real_home_guard import refuse_real_home
    from .store import link_below

    refuse_real_home(record_dir, what="models folder")
    link = link_below(record_dir.parent, record_dir)
    if link is not None:
        _unwritten(record_dir, "the model %s was not written: %s is a link", what, link)
        return
    try:
        record_dir.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=f".{name}.", dir=record_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(record, stream, sort_keys=True)
            os.replace(temp, record_dir / name)
            _UNWRITTEN.discard(str(record_dir))  # written: a later refusal is news again
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
    except OSError:
        _unwritten(record_dir, "the model %s in %s could not be written", what, record_dir,
                   exc_info=True)


# The same reads and writes, for the other record kept beside this one (``load_record``).
read_beside, write_beside, fingerprint = _read_record, _write_record, _fingerprint


def _unwritten(record_dir: Path, *message, **kwargs) -> None:
    """Log a refused write of the record in ``record_dir``, the first time since the last
    write there that succeeded."""
    if str(record_dir) not in _UNWRITTEN:
        _UNWRITTEN.add(str(record_dir))
        log.warning(*message, **kwargs)


def sha256_of(source) -> str:
    """The sha256 of a file, given its path or an open descriptor (read from where it
    stands), in 1 MB blocks. Every hash of an installed model file goes through here; an
    archive member is hashed as it is extracted (``installer._extract_one``)."""
    digest, given = hashlib.sha256(), isinstance(source, int)
    fd = source if given else os.open(source, os.O_RDONLY)
    try:
        while block := os.read(fd, 1 << 20):
            digest.update(block)
    finally:
        if not given:
            os.close(fd)
    return digest.hexdigest()
