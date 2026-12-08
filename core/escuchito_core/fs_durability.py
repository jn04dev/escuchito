"""Directory-entry durability: one implementation, one explicit policy per call site.

An atomic install (``os.replace`` / ``os.link``) makes a NAME appear atomically. It does
NOT make the directory ENTRY durable: POSIX requires an explicit ``fsync`` of the
CONTAINING directory, or a power loss can roll the entry back even though the file's own
contents reached stable storage.

WINDOWS CANNOT EXPRESS THIS OPERATION AT ALL. ``os.O_DIRECTORY`` does not exist there, so
the bare attribute access raises ``AttributeError``; and plain ``os.open(directory,
O_RDONLY)`` raises ``PermissionError``, because the CRT cannot open a directory as a file.
Both spellings appear in this codebase's history and BOTH are broken on Windows, which V2
targets alongside macOS.

So every call site must state what "cannot sync here" means for IT. ``on_unsupported`` is
a REQUIRED keyword with no default:

  ``Unsupported.RAISE``  the caller's guarantee DEPENDS on this sync, so refusing to
                         operate beats operating unsafely. Use where proceeding could
                         destroy the only copy of data.
  ``Unsupported.SKIP``   refusing would destroy the feature outright and the worst case is
                         a recoverable loss. Use where the sync is a durability
                         IMPROVEMENT rather than a safety PRECONDITION.

There is deliberately no module-wide default. A default is precisely how one call site's
policy silently becomes another's, which is the failure that produced this module: two
same-named ``_fsync_directory`` helpers with OPPOSITE contracts (one raising, one silently
returning) a hundred lines apart in the same package, plus four more open-coded copies that
nobody updated when the portability problem was found.

CONSEQUENCE FOR WINDOWS, STATED PLAINLY: with the policies the current call sites choose,
transcript publish degrades (the name may not be durable across power loss; a re-publish
reconverges) while the offline device drain REFUSES to run, because its marker must be
durable before ``CMD_READ`` destroys the on-device copy and that guarantee cannot be
provided. That is a real, tracked gap in Windows support, not something this module
papers over.
"""
from __future__ import annotations

import enum
import os
from pathlib import Path
from typing import Union


class Unsupported(enum.Enum):
    """What a call site wants when the platform has no directory-sync primitive."""

    RAISE = "raise"
    SKIP = "skip"


class DirectorySyncUnsupported(RuntimeError):
    """This platform cannot make a directory entry durable, and the caller requires it."""


def directory_sync_supported() -> bool:
    """True when this platform can fsync a directory descriptor.

    Probed rather than assumed: ``O_DIRECTORY`` is the flag whose absence makes the whole
    operation impossible, and it is absent on exactly the platforms where opening a
    directory fails anyway.
    """
    return hasattr(os, "O_DIRECTORY")


def fsync_directory(
    directory: Union[str, Path], *, on_unsupported: Unsupported
) -> bool:
    """Make ``directory``'s entries durable. Returns True when the sync actually ran.

    ``O_DIRECTORY`` is included in the open flags (the older open-coded copies used a bare
    ``O_RDONLY``): it costs nothing on a real directory and turns "this path is not a
    directory" into an immediate ``NotADirectoryError`` instead of an fsync against
    something else entirely.
    """
    if not directory_sync_supported():
        if on_unsupported is Unsupported.RAISE:
            raise DirectorySyncUnsupported(
                f"this platform cannot make a directory entry durable, and the caller "
                f"requires that guarantee: {directory}"
            )
        return False
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return True
