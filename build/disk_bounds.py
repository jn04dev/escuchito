"""Whether a path is, lies under or holds a folder, by text and on disk, for ``run_scratch.py``.
cost: a few stat calls per part of the path and of each bound, per check, at a launch; review_by: 2027-02-22

The launcher keeps a scratch run off V1's home, the shared model cache and the protected
paths, and refuses a root that holds one before its walk lists it. Comparing resolved
text alone misses the spellings macOS reaches the same folder through while ``resolve()``
keeps them as written: ``/.vol/<dev>/<ino>``, ``/.nofollow/<path>``, ``/.resolve/<n>/<path>``
(FADV-1). So ``within`` compares twice:

* by text, as the core's guard does (``real_home_guard._key`` of the resolved path, by
  parts, case and Unicode folded, ``/System/Volumes/Data`` dropped);
* on disk, as the guard's disk compare does (``_landing``, ``_up_from``): each spelling of
  the path and of the bound (as given, and resolved: the kernel follows no link to one of
  these spellings, but the link names it) lands on its deepest existing folder, and the
  kernel walks up from there with ``..``. The path is at or under a bound when the bound's folder
  is among those it walks through (a missing bound: the same deepest folder and the same
  missing names below it). It holds a bound when its own folder is among those the bound's
  walk passes through (a missing path: the reverse of the names). The data volume's mount
  point counts as the disk's root, which the firmlinks make it: ``..`` from a folder under
  it leads to ``/``, never to it, so without this a root spelt by its inode would hold every
  home unseen. A path that lands on a file is placed by the folder the kernel names for it
  (``F_GETPATH``; for a file with two names, the one last looked up, so ``row_in`` refuses
  a store row with two names and places its folder too, and ``within``, but for
  ``holding``, places the folder of each spelling that is a file too), since ``..``
  cannot climb from a file named by its inode; so is a folder whose ``..`` the kernel
  refuses (``/.resolve/2``), and one it cannot place is refused.

A path that cannot be compared raises (``OSError``, ``RuntimeError``, ``ValueError`` for a
NUL): the caller refuses it.

That is the refusal's compare, where a match by any spelling is the safe direction. The
allow checks (``same``: a saved ``transcripts_dir`` is the export folder, ruling R29-7;
``lies_in``: a store row lies in the home or the export folder) place a value as the kernel
takes it as given, and nothing else, since the core uses it so (RG4-1).
"""
from __future__ import annotations

import errno
import fcntl
import os
import stat
import sys
from pathlib import Path
from typing import Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from escuchito_core import real_home_guard  # noqa: E402 - this checkout's core

# The data volume's mount point: firmlinks show its folders at ``/`` (see the docstring).
DATA_VOLUME = "/System/Volumes/Data"


def within(path, bounds: Sequence[Path], *, holding: bool = False) -> Optional[Path]:
    """The first bound that ``path`` is or lies under (with ``holding``, also one that lies
    under ``path``), by text or on disk; None when there is none."""
    resolved = real_home_guard._resolve(path)
    candidate = real_home_guard._key(resolved)
    given = _spellings(path, resolved)
    spellings = [_place(spelling) for spelling in given]
    if not holding:  # a file's folder too: a second name of the file can move ``F_GETPATH``'s (RG8-2)
        spellings += [_place(os.path.dirname(spelling)) for spelling in given if os.path.isfile(spelling)]
    for bound in bounds:
        try:
            named = real_home_guard._resolve(bound)
        except (OSError, RuntimeError, ValueError):
            named = Path(os.path.abspath(os.path.expanduser(bound)))
        key = real_home_guard._key(named)
        if candidate[:len(key)] == key or (holding and key[:len(candidate)] == candidate):
            return bound
        for theirs in map(_place, _spellings(bound, named)):
            if theirs is not None and any(mine is not None and _related(mine, theirs, holding) for mine in spellings):
                return bound
    return None


def _spellings(path, resolved) -> dict:
    """``path`` as given, as resolved, and with its links replaced by their targets (``..``
    left for the kernel): ``resolve()`` takes a ``..`` after ``/.vol/<dev>/<ino>`` as text."""
    return dict.fromkeys((os.fspath(path), str(resolved), _unlinked(path)))


def _unlinked(path) -> str:
    """``path`` with each link in it replaced by its target, as text, left to right; ``.``
    and ``..`` are kept for the kernel to read, but a ``..`` after a missing name is applied
    as text, as the guard's ``_landing`` applies it."""
    parts, done, hops = real_home_guard._absolute(path).split("/")[1:], "", 0
    while parts:
        name, parts = parts[0], parts[1:]
        here = f"{done}/{name}"
        if name == ".." and done and not os.path.lexists(done):
            done = done.rsplit("/", 1)[0]
            continue
        if name in ("", ".", "..") or not os.path.islink(here):
            done = here
            continue
        hops += 1
        if hops > 40:
            raise OSError(errno.ELOOP, "too many links", os.fspath(path))
        target = os.readlink(here)
        parts = target.split("/")[1:] + parts if target.startswith("/") else target.split("/") + parts
        done = "" if target.startswith("/") else done
    return done or "/"


def same(path, other) -> bool:
    """Whether the kernel takes ``path`` and ``other``, each as given, to the same place: the
    same folder, or the same deepest folder and the same missing names below it (``_given``,
    as a folder the core makes)."""
    mine, theirs = _given(path, made=True), _given(other, made=True)
    return mine is not None and theirs is not None and (mine[0], mine[2]) == (theirs[0], theirs[2])


def lies_in(path, bounds: Sequence[Path]) -> Optional[Path]:
    """The first bound the kernel puts ``path``, as given, at or under, each bound as given
    too (the launcher passes the command its one form); None when there is none."""
    mine = _given(path)
    for bound in bounds if mine is not None else ():
        theirs = _given(bound)
        if theirs is not None and _related(mine, theirs, False):
            return bound
    return None


def row_in(row, bounds: Sequence[Path]) -> bool:
    """Whether a store's ``transcript_path`` row is an absolute path that lies in one of
    ``bounds`` (``lies_in``), is no link as the core takes it (``Path(row)``, which drops a
    trailing ``/`` or ``.``) and, if it exists, has one name: the core's rename puts the new
    name beside the row, so a link in a protected folder to a home file would make a name in
    that folder (RG5-1), and ``lies_in`` places a file with two names by the one any process
    last looked it up by (``F_GETPATH``), so a protected file hard-linked into the export
    folder could pass (RG6-1). The folder that holds it must lie in one too, as the core takes
    it (``Path(row)``'s parent, where the rename writes): a folder has one name, so a second
    name of the file made after its link count is read cannot move it (RG7-1). A missing row
    is placed as given: a rename makes nothing."""
    if not (isinstance(row, str) and os.path.isabs(row)) or os.path.islink(Path(row)):
        return False
    try:
        if os.stat(Path(row)).st_nlink > 1:
            return False
    except (OSError, ValueError):
        pass  # nothing there (or a NUL, which ``lies_in`` refuses)
    return lies_in(row, bounds) is not None and lies_in(os.path.dirname(Path(row)), bounds) is not None


def _given(path, *, made: bool = False):
    """``path`` placed as the kernel takes it as given (``_place`` of that spelling only), for
    an allow check; None when it cannot be. No other spelling counts for an allow:
    ``resolve()`` takes a ``..`` after ``/.vol/<dev>/<ino>``, and a link's, as text. With
    ``made`` (a folder the core makes, ``mkdir(parents=True)``), a ``..`` the kernel cannot
    take (after a missing name, a file, or in ``/.resolve/2``) is None too: the core would
    make the missing name, in a protected folder if it lies there (RG4-1)."""
    text = real_home_guard._absolute(path)
    parts = text.split("/")
    if "\0" in text or made and any(name == ".." and not os.path.isdir("/".join(parts[:i + 1]))
                                    for i, name in enumerate(parts)):
        return None
    try:
        found = _place(text)
    except (OSError, RuntimeError, ValueError):
        return None
    return found if found is not None and found[2] is not None else None


def _related(mine, theirs, holding: bool) -> bool:
    here, chain, below = mine
    there, their_chain, their_below = theirs
    if below is None or their_below is None:  # a ``..`` out of a file: the kernel goes nowhere
        return False
    if their_below == () and there in chain:
        return True  # at or under the bound's folder
    if their_below and here == there and below[:len(their_below)] == their_below:
        return True  # would be made at or under the missing bound
    if not holding:
        return False
    if below == () and here in their_chain:
        return True  # the bound's folder, or the deepest one it has, lies under the path
    return bool(below) and here == there and their_below[:len(below)] == below


def _place(path):
    """Where the kernel takes ``path``: ``(folder, folders up from it, missing names below)``,
    or None when nothing of it exists. Raises when it cannot be read."""
    found = real_home_guard._landing(path)
    if found is None:
        return None
    at, prefix, below = _entered(*found)
    here = (at.st_dev, at.st_ino)
    if not stat.S_ISDIR(at.st_mode):
        prefix = os.path.dirname(_named(prefix))  # a file, or below one: up from the folder that holds it
        folder = os.stat(prefix)
        chain = real_home_guard._up_from(prefix, (folder.st_dev, folder.st_ino)) | {here}
    else:
        chain = real_home_guard._up_from(prefix, here)
    roots = _roots()
    if not chain & roots:  # ``..`` refused on the way up (``/.resolve/2``): up from the folder's own path
        chain |= real_home_guard._up_from(_named(prefix), here)
        if not chain & roots:
            raise OSError(errno.ENOENT, "the folders above it cannot be reached", os.fspath(path))
    if chain & roots:
        chain |= roots
    if here in roots:
        here = min(roots)  # one identity for the root, whichever spelling reached it
    return here, chain, below


def _entered(at, prefix: str, below):
    """The folder that names below ``prefix`` resolve from, and the names left below it.
    Mostly ``prefix`` itself; but ``/.nofollow`` is an empty folder of its own while
    ``/.nofollow/`` is ``/``, and ``/.resolve/<n>`` cannot be read while ``/.resolve/<n>/``
    is ``/`` (so it lands on ``/.resolve`` with ``<n>`` left below)."""
    if not stat.S_ISDIR(at.st_mode) or below is None:
        return at, prefix, below
    stem = prefix.rstrip("/")
    for name, rest in ((None, below), *([(below[0], below[1:])] if below else [])):
        inner = f"{stem}/{name}" if name is not None else stem
        try:
            entered = os.stat(inner + "/")
        except (OSError, ValueError):
            continue
        if stat.S_ISDIR(entered.st_mode) and (entered.st_dev, entered.st_ino) != (at.st_dev, at.st_ino):
            return entered, inner + "/", rest
    return at, prefix, below


def _roots() -> set:
    """The identities of ``/`` and of the data volume's mount point (where it exists)."""
    found = set()
    for root in ("/", DATA_VOLUME):
        try:
            info = os.stat(root)
        except OSError:
            continue
        found.add((info.st_dev, info.st_ino))
    return found


def _named(path: str) -> str:
    """The path the kernel names for the file at ``path`` (``F_GETPATH``), opened for events
    only, so neither its contents nor a FIFO's writer are waited on."""
    fd = os.open(path, getattr(os, "O_EVTONLY", os.O_RDONLY) | os.O_NONBLOCK)
    try:
        return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
    finally:
        os.close(fd)
