"""MIG-1: back the store and ``settings.json`` up before the version 6 step.

``before_v6`` is the first thing the version 6 migration does, inside the write
transaction ``_apply_version`` has already opened with ``BEGIN IMMEDIATE``. Holding the
write lock is what makes the backup exactly the store the migration then changes: no
other process can commit in between, and a second process that migrates at the same time
waits for the lock and then finds the store already at version 6. Whichever process
migrates first takes the backup (the command-line and recovery roles can open the store
before the app does, so no role is relied on to go first).

Layout, beside the store: ``<home>/backups/before-1.0.0/`` holding a copy of the store
under its own name and, when present, ``settings.json``. To restore (the runbook's way
back, MIG-6), quit, copy both files back into the home and remove the store's ``-wal``
and ``-shm``.

Crash safety. The copy is written into ``<home>/backups/.before-1.0.0.partial`` and only
renamed to its final name once every file and the folder are synced, so a crash part-way
is never taken for a backup. The final name is durable only once ``backups`` and the home
are synced too, so those two syncs run before the backup counts, both for a folder this
run renamed and for one an earlier run left: a sync that failed, or never ran because the
process died after the rename, is made again rather than taken as done, and while it
fails the store stays as it is (B3 of lane L02's round-1 gates). A partial folder left by a crash is removed by the next run
before it starts again. When the final folder exists the backup is skipped, so a crash
between the backup and the schema step leaves a backup that the next run keeps. What
exists at the final name is kept only when it is a real folder holding a copy of the
store that SQLite reads, checks and finds below version 6; anything else there (a file, a
link, a folder without such a copy) stops the migration and is left as it is, for the
user to inspect (B4 of lane L02's round-1 gates).

The store is copied with SQLite's backup API, never as a file: the store runs in WAL
mode, so its newest pages may live in ``-wal``. The copy is read through a second,
read-only connection (a WAL reader is not blocked by the writer lock this one holds) and
switched to a rollback journal, so the backup is one self-contained file that can be
opened, or copied back, without a ``-wal`` beside it.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
from pathlib import Path
from typing import Optional, Union

from ..fs_durability import Unsupported, fsync_directory
from ..real_home_guard import (PAGE_SIDE_FILES, STORE_SIDE_FILES, RealHomeRefused,
                               refuse_real_home, release_build)

BACKUPS_DIRNAME = "backups"
BACKUP_NAME = "before-1.0.0"
PARTIAL_NAME = ".before-1.0.0.partial"
SETTINGS_FILENAME = "settings.json"  # settings.SETTINGS_FILENAME; db imports no app module
BEFORE_VERSION = 6  # migrations.BACKUP_BEFORE_VERSION: the backup holds a store below it


class UnusableBackup(RuntimeError):
    """The final name holds something that is not a backup; it is left as it is."""


def store_file(conn: sqlite3.Connection) -> Optional[Path]:
    """The main database's file, or None for an in-memory or temporary store."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


def needed(version: int) -> bool:
    """MIG-1's rule, the one ``migrations.migrate`` and ``may_back_up`` share: a store at
    version 1 to 5 is backed up before the version 6 step; a new store (0) and one at 6 or
    newer are not."""
    return 1 <= version < BEFORE_VERSION


def may_back_up(store: Union[str, Path]) -> bool:
    """Whether MIG-1 may back up the store at ``store``, told before SQLite opens it for
    writing (lane L37): from the ``user_version`` in its header, which SQLite reads with no
    lock and no side file (``_read``). The store is decided first. A missing store is new
    and a zero-byte one is at version 0, so both are False whatever stands beside them:
    SQLite reads no side file of a store that has no pages (it deletes a ``-wal`` beside
    one and takes no ``-journal`` of one as hot).
    Otherwise True wherever the header cannot tell, so the caller checks the folders,
    failing closed: a store that cannot be read or is not SQLite, or a ``-wal`` or
    ``-journal`` beside it that is not an empty file (a hot journal or a WAL may hold a page
    1 newer than the header's, and a link may hold either).

    Another process can swap the store after ``migrations._refuse_store`` checked it, and a
    False here means no folder check follows. So once the store is read, the path it read
    is checked again with PD-5's guard, and a store that is no longer the file it read is
    refused (re-gate 1, X-RG1-2): both raise ``RealHomeRefused``. A swap after this last
    check is not caught, as at ``main``, nor a swap and a swap back between ``_read``'s
    ``stat`` and SQLite's read."""
    text = os.fspath(store)
    real = os.path.realpath(text)
    seen, answer = _read(text, real)
    _refuse_again(text, real, seen)
    return answer


def _read(text: str, real: str) -> tuple:
    """``may_back_up``'s answer, with the ``stat`` of the store it read (None if none).

    No descriptor of the store is opened here (final round 1, H1): POSIX drops every
    ``fcntl`` lock a process holds on a file when it closes any descriptor of it, so a
    raw open and close would drop the locks of a connection this process still holds,
    and another process could then delete ``-wal`` and ``-shm`` under it. SQLite's own
    close keeps them, so the header is read through SQLite, read-only and ``immutable``
    (it takes no lock and reads no side file)."""
    try:
        seen = os.stat(real)
    except (FileNotFoundError, NotADirectoryError):
        return None, False
    except OSError:
        return None, True
    if not stat.S_ISREG(seen.st_mode):
        return seen, True
    if not seen.st_size:
        return seen, False
    if _side_file_may_hold_pages(text, real):
        return seen, True
    try:
        conn = sqlite3.connect(Path(real).as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return seen, True
    return seen, needed(version)


def _refuse_again(text: str, real: str, seen) -> None:
    """PD-5's guard, after the read, on the store as given and as resolved and on the files
    SQLite opens beside it (``migrations._refuse_store``'s names); then, where a store was
    found, its ``(st_dev, st_ino)`` against a fresh ``stat`` of both spellings. Off in a
    release build, as the guard is."""
    if release_build():
        return
    names = [text, real] + [s + side for s in (text, real) for side in STORE_SIDE_FILES]
    for name in dict.fromkeys(names):
        refuse_real_home(name, what="store")
    if seen is None:
        return
    for name in dict.fromkeys((text, real)):
        try:
            now = os.stat(name)
        except OSError:
            now = None
        if now is None or (now.st_dev, now.st_ino) != (seen.st_dev, seen.st_ino):
            raise RealHomeRefused(
                f"refusing the store {text}: {name} changed on disk while it was checked, so "
                f"the file SQLite would open is not the one checked. Open it again once "
                f"nothing else is replacing it.")


def _side_file_may_hold_pages(text: str, real: str) -> bool:
    """A ``-wal`` or ``-journal`` beside either spelling of the store that is a link, not a
    regular file, not empty, or cannot be read with ``lstat``."""
    for name in dict.fromkeys(s + side for s in (text, real) for side in PAGE_SIDE_FILES):
        try:
            st = os.lstat(name)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True
        if not stat.S_ISREG(st.st_mode) or st.st_size:
            return True
    return False


def refuse_folders(home: Path) -> tuple:
    """PD-5 on every folder the backup writes, beside a store in ``home``: ``backups`` (or a
    name in it) can be a link out of an allowed home into a protected one (B1 of lane L02's
    round-1 gates). Returns ``(backups, partial, final)``. ``migrations.connect`` calls this
    too, before SQLite opens the store, for a store ``may_back_up`` says MIG-1 may back up."""
    backups = home / BACKUPS_DIRNAME
    folders = (backups, backups / PARTIAL_NAME, backups / BACKUP_NAME)
    for folder in folders:
        refuse_real_home(folder, what="backup folder")
    return folders


def before_v6(conn: sqlite3.Connection) -> Optional[Path]:
    """Take MIG-1's backup unless it exists. Returns its folder (None: nothing to copy).

    The caller holds the write transaction (see the module docstring). An error before
    the rename leaves no backup folder; one in the syncs after it leaves the folder for
    the next run to sync again. Either way it propagates, so the schema step never runs
    without a durable backup."""
    store = store_file(conn)
    if store is None:
        return None
    home = store.parent
    backups, partial, final = refuse_folders(home)
    if os.path.lexists(final):
        why = _unusable(final, store.name)
        if why is not None:
            raise UnusableBackup(
                f"{final} cannot be kept as the backup before 1.0.0: {why}. It is left as "
                f"it is; move it aside, and the next start takes a new backup.")
    else:
        _write(store, home, partial, final)
    # RAISE, here as for the copy: the backup is the precondition of a change the user
    # cannot undo without it, so it counts only once its name is durable (fs_durability).
    fsync_directory(backups, on_unsupported=Unsupported.RAISE)
    fsync_directory(home, on_unsupported=Unsupported.RAISE)
    return final


def _write(store: Path, home: Path, partial: Path, final: Path) -> None:
    """Copy the store and settings into the partial folder, sync it, rename it to final."""
    partial.parent.mkdir(exist_ok=True)
    _remove(partial)
    partial.mkdir()
    try:
        _copy_store(store, partial / store.name)
        settings = home / SETTINGS_FILENAME
        if settings.is_file():
            with open(settings, "rb") as source, open(partial / SETTINGS_FILENAME, "xb") as copy:
                shutil.copyfileobj(source, copy)
                copy.flush()
                os.fsync(copy.fileno())
        # RAISE: the backup is the precondition of a change the user cannot undo without
        # it, so a platform that cannot make it durable does not migrate (fs_durability).
        fsync_directory(partial, on_unsupported=Unsupported.RAISE)
        os.rename(partial, final)
    except BaseException:
        _remove(partial)
        raise


def _unusable(final: Path, store_name: str) -> Optional[str]:
    """Why the entry at the final name is not a backup, or None when it is one: a real
    folder (not a link) holding the store's copy as a regular file that SQLite opens
    read-only, finds sound and below version 6. Opened ``immutable``, so the check itself
    writes nothing into the folder it keeps."""
    if not stat.S_ISDIR(os.lstat(final).st_mode):
        return "it is not a folder"
    copy = final / store_name
    try:
        mode = os.lstat(copy).st_mode
    except FileNotFoundError:
        return f"it holds no {store_name}"
    if not stat.S_ISREG(mode):
        return f"its {store_name} is not a regular file"
    try:
        conn = sqlite3.connect(copy.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            check = conn.execute("PRAGMA quick_check").fetchone()[0]
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return f"its {store_name} cannot be read ({exc})"
    if check != "ok":
        return f"its {store_name} fails SQLite's check ({check})"
    if not needed(version):
        return f"its {store_name} is at version {version}, not a version before {BEFORE_VERSION}"
    return None


def _copy_store(store: Path, dest: Path) -> None:
    source = sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        target = sqlite3.connect(dest, isolation_level=None)
        try:
            source.backup(target)
            target.execute("PRAGMA journal_mode = DELETE").fetchone()
            copied = target.execute("PRAGMA user_version").fetchone()[0]
        finally:
            target.close()
        expected = source.execute("PRAGMA user_version").fetchone()[0]
    finally:
        source.close()
    if copied != expected:
        raise RuntimeError(f"backup of {store} reads version {copied}, not {expected}")
    with open(dest, "rb") as handle:
        os.fsync(handle.fileno())


def _remove(partial: Path) -> None:
    """Remove a partial folder (ours, by its fixed name); a link there is unlinked, never
    followed."""
    if partial.is_symlink() or partial.is_file():
        partial.unlink()
    elif partial.exists():
        shutil.rmtree(partial)
