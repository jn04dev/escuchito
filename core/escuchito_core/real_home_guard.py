"""PD-5's guard: no run from source and no pre-release build touches the real home.

From version 6 on, any build that opens a store migrates it, and several roles write
into their home before they open the store at all (the role log, ``settings.json``, the
locks). A build under test that fell back to the default home would therefore change the
user's real data. This module is the one rule that stops it, and it is called from every
layer that writes into a home (plan PD-5 and Appendix D): ``config.load``,
``Paths.__post_init__``, ``Paths.ensure_dirs``, ``Paths.log_file`` and ``Paths.lock_file``,
``logsetup.install``, ``db.connect``, ``db.migrate``, ``db.backup.before_v6``,
``settings.save_settings``, the models store (``models.installer``,
``models.check_record``) and the stop marker (``asr.attempts``).

THE RULE. A path is refused when, resolved, it equals or lies under a protected path,
unless the process is a frozen build (``sys.frozen``, which PyInstaller sets in the
bundled core) at a plain ``N.N.N`` version. The version alone never allows anything: a
run from source (tests, ``python -m escuchito_core``, a debug build of the shell) is
refused at every version, so a fix branch cut after the release still cannot reach the
real home. Nothing else switches the guard off, and no environment variable exists for it.

THE PROTECTED PATHS are the union of two sets, so injecting one never removes another:

* the seam's defaults, ``config.default_home()`` and ``config.default_transcripts()``,
  which tests patch (through ``config``'s module attributes) into a temporary folder;
* the fixed real defaults below, under the account's home folder as the user database
  records it. ``pwd`` and not ``HOME``: ``Path.home()`` and ``expanduser`` follow ``$HOME``,
  so a run with ``HOME`` pointed at a scratch folder would otherwise move these too and
  let the real path through (deferred row D1).

THE COMPARE resolves both sides (``~``, ``..``, ``.``, doubled slashes, symlinks, a
relative path against the working folder) and compares path PARTS, never a string
prefix, so a neighbouring folder such as ``escuchito-wt`` or ``Escuchito-scratch``
passes. Each part is folded for case and for Unicode normalisation, because APFS
ignores both while ``resolve()`` keeps the caller's spelling (the trap
``pipeline/quarantine.py`` records). For the same reason a leading
``/System/Volumes/Data`` is dropped from both sides: macOS reaches the data volume's
folders through firmlinks, so ``/System/Volumes/Data/Users/...`` is ``/Users/...``, and a
firmlink is not a symlink, so ``resolve()`` keeps whichever spelling it was given.

THE DISK COMPARE catches the spellings ``resolve()`` keeps as written although macOS
reaches the same folder through them (``/.vol/<dev>/<ino>``, ``/.nofollow``,
``/.resolve/1``; deferred row 10). From the deepest prefix of the path that exists, the
kernel walks up with ``..``, and each folder it reaches is compared, by ``(st_dev,
st_ino)``, with each existing protected folder; a missing protected folder is matched by
its deepest existing folder and the names below it. A file that is a protected home's
store, ``-wal``, ``-shm`` or ``-journal`` by another name (a hard link, or its ``/.vol``
spelling) is refused too: SQLite writes those four in place (a ``-journal`` in any
rollback-journal transaction, such as a store's switch to WAL), while ``settings.json`` is
replaced by a rename, which breaks a hard link rather than writing through it. This costs a
few ``stat`` calls for each part of the path and of each protected path, outside a release
build only.

The version, ``sys.frozen`` and the protected paths are read at every call, never copied
at import.
"""
from __future__ import annotations

import os
import pwd
import re
import stat
import sys
import unicodedata
from pathlib import Path
from typing import List, Optional, Tuple, Union

import escuchito_core

from .config import ENV_HOME, ENV_TRANSCRIPTS, ConfigError

# The fixed real defaults, relative to the account's home folder (see the module
# docstring). Named so that no name here contains the seam's attribute names, which
# only ``config`` may name (plan 5.2 item 5).
_ACCOUNT_APP_SUPPORT = "Library/Application Support/escuchito"
_ACCOUNT_DOCUMENTS = "Documents/Escuchito"

# The data volume's mount point, folded as ``_key`` folds parts (see the module docstring).
_DATA_VOLUME = ("/", "system", "volumes", "data")

# ASCII digits only: ``\d`` would also accept other scripts' digits.
_PLAIN_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+", re.ASCII)

# Every file SQLite may make beside a store, each written in place (named once: L37, TH1).
STORE_SIDE_FILES = ("-wal", "-shm", "-journal")
# Those of them that may hold the store's pages (``-shm`` holds only the WAL's index).
PAGE_SIDE_FILES = ("-wal", "-journal")


class RealHomeRefused(ConfigError):
    """A run from source or a pre-release build named a protected path.

    A ``ConfigError`` on purpose: ``cli._install_logging`` then falls back to
    stderr-only logging (so no ``logs/`` folder is made), and ``cli.main`` prints the
    message and exits 2, as for any other configuration fault."""


def release_build() -> bool:
    """True only for a frozen build whose version is exactly ``N.N.N``."""
    version = getattr(escuchito_core, "__version__", None)
    return (bool(getattr(sys, "frozen", False)) and isinstance(version, str)
            and _PLAIN_VERSION.fullmatch(version) is not None)


def protected_paths() -> Tuple[Path, ...]:
    """The seam's defaults and the fixed real defaults, as defined (unresolved)."""
    from . import config

    account = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return (config.default_home(), config.default_transcripts(),
            account / _ACCOUNT_APP_SUPPORT, account / _ACCOUNT_DOCUMENTS)


def _fold(part: str) -> str:
    # Canonical caseless form: NFD, case fold, NFD again (case folding can denormalise).
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", part).casefold())


def _key(path: Path) -> Tuple[str, ...]:
    parts = tuple(_fold(part) for part in path.parts)
    while parts[:len(_DATA_VOLUME)] == _DATA_VOLUME:
        parts = ("/",) + parts[len(_DATA_VOLUME):]
    return parts


def _resolve(path: Union[str, Path]) -> Path:
    return Path(path).expanduser().resolve()


def refuse_real_home(path: Union[str, Path], *, what: str) -> None:
    """Raise ``RealHomeRefused`` when ``path`` is, or lies under, a protected path and
    this process is not a frozen build at a plain version. ``what`` names the path's
    role in the message ("home", "store", ...). Creates nothing.

    A path that cannot be resolved (a symlink loop, ``~`` with no home to expand) is
    refused too, and so is every path when the account's home folder cannot be read from
    the user database: the guard fails closed rather than let an unchecked path through."""
    if release_build():
        return
    try:
        resolved = _resolve(path)
        candidate = _key(resolved)
    except (OSError, RuntimeError) as exc:
        raise RealHomeRefused(_message(what, path, None, f"it cannot be resolved ({exc})"))
    try:
        protected_all = protected_paths()
    except KeyError as exc:  # no user database entry for this account (deferred row 3)
        raise RealHomeRefused(_message(what, path, None, "the account's home folder cannot be "
                                       f"read from the user database ({exc})")) from exc
    for protected in protected_all:
        try:
            bound = _key(_resolve(protected))
        except (OSError, RuntimeError):
            bound = _key(Path(os.path.abspath(os.path.expanduser(protected))))
        if candidate[:len(bound)] == bound:
            raise RealHomeRefused(_message(what, path, protected, "it is or lies under"))
    # The path as given and as resolved: ``resolve()`` collapses ``..`` as text, so a
    # spelling such as ``/./.vol/...`` reads as one the kernel takes.
    for spelling in dict.fromkeys((os.fspath(path), str(resolved))):
        refusal = _disk_refusal(spelling, protected_all)
        if refusal is not None:
            raise RealHomeRefused(_message(what, path, *refusal))


def _disk_refusal(path, protected_all) -> Optional[Tuple[Path, str]]:
    """The protected path and the relation when the filesystem puts ``path`` in one, or
    None. An existing protected folder among the folders the kernel walks up through from
    where ``path`` lands, or a missing one that the rest of ``path`` would make (the same
    folder and the same missing names below it), refuses. So does a file that is a protected
    home's store, ``-wal``, ``-shm`` or ``-journal`` under another name or spelling (a hard
    link, ``/.vol``)."""
    from . import config

    found = _landing(path)
    if found is None:
        return None
    at, prefix, below = found
    here = (at.st_dev, at.st_ino)
    chain = _up_from(prefix, here)
    for protected in protected_all:
        mine = _landing(protected)
        if mine is None:
            continue
        p_at, _, p_below = mine
        p_here = (p_at.st_dev, p_at.st_ino)
        if p_below == () and p_here in chain:
            return protected, "on disk it is or lies under"
        if p_below and below is not None and p_here == here and below[:len(p_below)] == p_below:
            return protected, "on disk it would be made at or under"
        if below != () or not stat.S_ISREG(at.st_mode):
            continue
        for name in (config.STORE_FILENAME,) + tuple(
                config.STORE_FILENAME + side for side in STORE_SIDE_FILES):
            try:
                other = os.stat(Path(os.path.expanduser(protected)) / name)
            except (OSError, ValueError):
                continue
            if stat.S_ISREG(other.st_mode) and (other.st_dev, other.st_ino) == here:
                return Path(protected) / name, "on disk it is the same file as"
    return None


def _landing(path):
    """Where the kernel takes ``path``: ``(stat, prefix, below)``, the deepest prefix it
    finds and the folded names below it, of which the first does not exist. ``.`` and ``..``
    in the missing part are applied as text (no missing name can be a link) and the kernel
    looks again, so a step such as ``zz/..`` cannot hide an existing folder. ``below`` is
    None where a ``..`` climbs out of a file. None when nothing is found."""
    text = _absolute(path)
    for _ in range(64):
        parts = text.split("/")
        for i in range(len(parts), 0, -1):
            prefix = "/".join(parts[:i]) or "/"
            try:
                at = os.stat(prefix)
            except (OSError, ValueError):
                continue
            break
        else:
            return None
        rest, climbs = [], []
        for part in parts[i:]:
            if part == ".." and rest:
                rest.pop()
            elif part == "..":
                climbs.append(part)
            elif part not in ("", "."):
                rest.append(part)
        again = "/".join([prefix.rstrip("/")] + climbs + rest) if climbs or rest else prefix
        if again == text or (climbs and not stat.S_ISDIR(at.st_mode)):
            return at, prefix, (None if climbs else tuple(_fold(part) for part in rest))
        text = again
    return None


def _up_from(prefix: str, here) -> set:
    """``here`` and every folder above it, as ``..`` reaches them from ``prefix``."""
    chain = {here}
    for _ in range(256):
        prefix = prefix.rstrip("/") + "/.."
        try:
            up = os.stat(prefix)
        except (OSError, ValueError):
            break
        if (up.st_dev, up.st_ino) in chain:
            break
        chain.add((up.st_dev, up.st_ino))
    return chain


def _absolute(path) -> str:
    text = os.path.expanduser(os.fspath(path))
    return text if os.path.isabs(text) else os.path.join(os.getcwd(), text)


def _message(what: str, path, protected, relation: str) -> str:
    target = "" if protected is None else f" the protected path {protected}"
    return (f"refusing the {what} {path}: {relation}{target}. A run from source or a "
            f"pre-release build never uses the real home or the default transcripts "
            f"folder (this run: version {getattr(escuchito_core, '__version__', '?')}, "
            f"frozen: {'yes' if getattr(sys, 'frozen', False) else 'no'}). Set {ENV_HOME} "
            f"and {ENV_TRANSCRIPTS} to scratch folders.")
