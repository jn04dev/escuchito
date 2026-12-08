"""Staged exports: ``export.write`` writes each file in ``<home>/staging`` before installing
it in the export folder (UI-8, MIG-4), and sweeps the staged files a crash left there
(lane L13's deferred row 2; lane L31).

``stage`` alone names a staged file (``export-<random>.tmp``), so ``sweep_staged`` removes
nothing else. The sweep runs at the start of each export job, since no start-up hook is
the export's (each is frozen or final).

The sweep stays inside the home (fix round 1, A4-R): it does nothing, with one warning,
unless the staging folder is a folder directly in the home and not a link, the rule the
audio store holds ``<home>/kept`` to (``audio_store.guards.require_kept_dir``). The folder
is opened from a descriptor of the home without following a link, then listed and emptied
through its own descriptor, so a swap of the folder after the check redirects nothing.
"""
from __future__ import annotations

import errno
import logging
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

_PREFIX, _SUFFIX = "export-", ".tmp"
_STAGED = re.compile(re.escape(_PREFIX) + r"[A-Za-z0-9_]+" + re.escape(_SUFFIX))   # ``stage``'s names
# How old a staged file must be to count as left by a crash between staging and install:
# an install takes seconds, never a day.
STAGED_MAX_AGE_S = 24 * 60 * 60


def stage(content: bytes, staging_dir) -> Path:
    """Write ``content`` to a new staged file in ``staging_dir``; its path. A write that
    fails leaves no file."""
    staging_dir = Path(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=_PREFIX, suffix=_SUFFIX, dir=staging_dir)
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return staged


def sweep_staged(staging_dir, home, now: Optional[float] = None) -> int:
    """Remove the staged files older than ``STAGED_MAX_AGE_S`` from ``staging_dir``:
    regular files named as ``stage`` names them, nothing else (a link or a folder of that
    name is left). Returns how many went; 0, with one warning, when the folder is refused
    (see the module docstring)."""
    now = time.time() if now is None else now
    folder = _open_staging(staging_dir, home)
    if folder is None:
        return 0
    removed = 0
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not _STAGED.fullmatch(entry.name):
                    continue
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and now - info.st_mtime > STAGED_MAX_AGE_S:
                    try:
                        os.unlink(entry.name, dir_fd=folder)
                    except FileNotFoundError:
                        continue
                    removed += 1
    finally:
        os.close(folder)
    if removed:
        log.info("removed %d staged export(s) left by an earlier run", removed)
    return removed


def _open_staging(staging_dir, home) -> Optional[int]:
    """A descriptor of ``staging_dir`` when it is a folder directly in ``home`` and not a
    link; None, with one warning, otherwise. Another failure to open it raises."""
    folder, home = Path(os.path.abspath(staging_dir)), Path(os.path.abspath(home))
    if folder.parent != home:
        log.warning("staged exports not swept: %s is not a folder directly in the home %s", folder, home)
        return None
    parent = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return os.open(folder.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):   # macOS gives ENOTDIR for a link
            raise
        log.warning("staged exports not swept: %s is a link, or not a folder", folder)
        return None
    finally:
        os.close(parent)
