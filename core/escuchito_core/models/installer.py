"""Every file a download writes in ``<home>/models/<id>/``, and what dead downloads left there (MOD-4, MOD-5, MOD-7).

Filled by lane L06 as one of the three parts of ``models.service`` (plan 6.2): it holds a
model's folder for one download, gives the downloader its partial file, checks a finished
download against the catalogue's sha256 and puts it in place with ``atomic_publish``,
extracts an archive's listed files, checks each against the catalogue's list and puts them
in place together (the old folder set aside, the staging folder renamed into its place),
and reclaims what dead downloads left behind (lesson L13:
``ABANDONED_AFTER``). Nothing it writes or removes goes through a link: before any write
or removal ``<home>/models`` itself, and each part below it, is read with ``lstat`` and
refused when it is a link (``store.link_below``); the home and the folders above it are
used as found. It knows nothing of the network.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import logging
import os
import shutil
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import check_record, store
from .store import ModelError

log = logging.getLogger(__name__)

# Bytes read per block when an archive member is extracted.
CHUNK = 1 << 16

# Lesson L13: an unfinished download is resumed by the next one, and one abandoned by a
# dead job is reclaimed. A partial file in a folder no download holds is removed once it is
# this old (or at once when its model is no longer listed); a temporary file once it is
# an hour old, which also spares a check record another process is writing.
ABANDONED_AFTER = 7 * 24 * 3600
LEFTOVER_AFTER = 3600
# A download waits this long for its model's lock before it reports the model busy: the
# tidy pass of ``models.list`` holds each lock for a moment, and another download for minutes.
HOLD_WAIT_S = 2.0
_HOLD_TRY_S = 0.05


class ModelBusy(ModelError):
    """Another download holds the model's folder."""


def lock_path(model_id: str, paths: Any) -> Path:
    """The lock of ``<home>/models/<id>/``: a download holds it exclusively from its first
    byte to its last file in place, and no other download writes in a held folder (the check
    record and the load record may be written there by any reader). It sits beside
    the folder, not in it, because an archive's install replaces the folder whole."""
    return paths.models_dir / f".{model_id}.lock"


# An archive is extracted into ``.<id>~<token>.staging`` beside the model's folder, and the
# folder it replaces is set aside as ``.<id>~<token>.old`` while the new one goes in.
STAGING, ASIDE = ".staging", ".old"


@contextmanager
def _locked(model_id: str, paths: Any):
    """The model's lock, taken without waiting: yields True when taken, False when another
    holds it. The lock file is opened without following a link."""
    fd = os.open(lock_path(model_id, paths), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


@contextmanager
def hold(item: dict, paths: Any):
    """Hold ``<home>/models/<id>/`` for one download; ``ModelBusy`` when another holds it
    for longer than ``HOLD_WAIT_S``.
    The folder is checked by PD-5's guard, refused when it, its lock or ``<home>/models``
    is a link, and made here. ``<home>/models`` is made only when nothing is at its name, so
    a link there is refused before anything is written."""
    from ..real_home_guard import refuse_real_home

    target = store.folder(item, paths)
    refuse_real_home(target, what="models folder")
    if not os.path.lexists(paths.models_dir):
        paths.models_dir.mkdir(parents=True, exist_ok=True)
    _refuse_link(paths, lock_path(item["id"], paths))
    deadline = time.monotonic() + HOLD_WAIT_S
    while True:
        with _locked(item["id"], paths) as held:
            if held:
                _refuse_link(paths, target)
                target.mkdir(exist_ok=True)
                yield target
                return
        if time.monotonic() >= deadline:
            raise ModelBusy(f"{item['id']} is already being downloaded")
        time.sleep(_HOLD_TRY_S)


@contextmanager
def partial(job, item: dict, paths: Any):
    """The partial file of ``item`` in its held folder, open for reading and writing, to be
    filled from where it stopped (MOD-4). On cancel, or when it is still empty, it is
    removed: there is nothing to resume. A link in its place is refused, not followed."""
    path = store.partial_path(item, paths)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ModelError(f"{path} is a link, which the app does not follow; nothing was "
                             f"written") from None
        raise
    try:
        with os.fdopen(fd, "r+b") as stream:
            yield stream
    finally:
        if job.cancelled.is_set() or os.lstat(path).st_size == 0:
            path.unlink()


def _refuse_link(paths: Any, path: Path) -> None:
    link = store.link_below(paths.models_dir, path)
    if link is not None:
        raise ModelError(f"{link} is a link, which the app does not follow; nothing was written")


def reclaim(paths) -> None:
    """Remove what dead downloads left in folders no download holds (``ABANDONED_AFTER``,
    ``LEFTOVER_AFTER``), and the staging and set-aside folders of an install that died. A
    held folder is passed over whole; a link is never followed, and nothing is done when
    ``<home>/models`` is one. A failure to tidy is logged, never raised: listing the models
    matters more. A catalogue that cannot be read raises ``CatalogueError`` before anything
    is tidied, as the listing and the download that call this would raise next."""
    listed = {item["id"]: item["file"] + ".partial" for item in store.catalogue()["models"]}
    if os.path.islink(paths.models_dir):
        log.warning("%s is a link, which the app does not follow; nothing was tidied",
                    paths.models_dir)
        return
    try:
        names = sorted(os.listdir(paths.models_dir))
    except OSError:
        return
    now = time.time()
    for name in names:
        here = paths.models_dir / name
        leftover = name.startswith(".") and "~" in name and name.endswith((STAGING, ASIDE))
        if name.startswith(".") and not leftover:
            continue  # a lock file, or nothing of this module's
        try:
            if here.is_symlink() or not here.is_dir():
                continue
            with _locked(name[1:].split("~")[0] if leftover else name, paths) as held:
                if held and leftover:
                    if now - os.lstat(here).st_mtime > LEFTOVER_AFTER:
                        shutil.rmtree(here)
                        log.info("removed %s, left by an install that stopped", here)
                elif held:
                    _tidy(here, listed.get(name), now)
        except OSError:
            log.warning("could not tidy %s", here, exc_info=True)


def _tidy(here: Path, partial_name, now: float) -> None:
    for found in os.scandir(here):
        if not found.is_file(follow_symlinks=False):
            continue
        age = now - found.stat(follow_symlinks=False).st_mtime
        if found.name.endswith(".partial"):
            abandoned = partial_name != found.name or age > ABANDONED_AFTER
        else:
            abandoned = found.name.startswith(".") and age > LEFTOVER_AFTER
        if abandoned:
            os.unlink(found.path)
            log.info("removed %s, left by a download that stopped", found.path)


def install(item: dict, here: Path, partial: Path, final: Path) -> None:
    """Check a finished download against the catalogue's sha256 and put it in place
    (MOD-4, MOD-5). One that fails its check is removed and ``ModelError`` says why."""
    from ..pipeline.publish import atomic_publish

    digest = check_record.sha256_of(partial)
    if digest != item["sha256"]:
        partial.unlink(missing_ok=True)
        raise ModelError(f"the download of {item['id']} failed its check: its sha256 differs from "
                         f"the catalogue's, so it was removed")
    atomic_publish(partial, final, overwrite=True)
    check_record.remember(final, digest, here)


def extract(item: dict, here: Path, archive: Path) -> None:
    """Extract the archive's listed files into a staging folder beside the model's folder
    ``here``, check each against the catalogue's list, and only then put them in place
    together, the staging folder renamed to ``here``, which removes the archive (MOD-7).
    Only listed members are read, each to a name the catalogue gives, so no name in the
    archive decides where a file goes. On any failure nothing of it is in place and the
    archive is kept for the next try."""
    staging = Path(tempfile.mkdtemp(prefix=f".{item['id']}~", suffix=STAGING, dir=here.parent))
    try:
        with tarfile.open(archive, "r:bz2") as tar:
            checked = [_extract_one(item, staging, tar, listed) for listed in item["extract"]["files"]]
        _replace_folder(staging, here)
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise ModelError(f"the archive of {item['id']} could not be extracted ({exc}); nothing of "
                         f"it was installed") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    for name, digest in checked:
        check_record.remember(here / name, digest, here)


def _replace_folder(staging: Path, here: Path) -> None:
    """Put ``staging`` in the place of ``here`` by two renames: the folder it replaces is set
    aside first (so ``here`` is absent between the two), put back if the second rename
    fails, and removed once it is done."""
    from ..fs_durability import Unsupported, fsync_directory

    aside = staging.with_name(staging.name[:-len(STAGING)] + ASIDE)
    # The staged files' names are made durable before the folder goes in and the old one,
    # with the archive, is removed. A folder swap has no one-file helper (``atomic_publish``),
    # so this sync is the one it would have made.
    fsync_directory(staging, on_unsupported=Unsupported.SKIP)
    os.rename(here, aside)
    try:
        os.rename(staging, here)
    except OSError:
        os.rename(aside, here)
        raise
    fsync_directory(here.parent, on_unsupported=Unsupported.SKIP)
    shutil.rmtree(aside, ignore_errors=True)


def _extract_one(item: dict, staging: Path, tar, listed: dict) -> tuple:
    """Extract one listed member to its catalogue name in ``staging`` and check it:
    ``(name, sha256)``. Written to a new file, never through a link, and synced."""
    name = listed["member"]
    try:
        member = tar.getmember(name)
    except KeyError:
        raise ModelError(f"the archive of {item['id']} has no {name}, which the catalogue "
                         f"lists; nothing of it was installed") from None
    if not member.isreg() or member.size != listed["size"]:
        raise ModelError(f"{name} in the archive of {item['id']} is not the file the catalogue "
                         f"lists; nothing of it was installed")
    base = name.rsplit("/", 1)[-1]
    fd = os.open(staging / base, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    digest = hashlib.sha256()  # hashed as it is written: the one hash outside check_record.sha256_of
    with os.fdopen(fd, "wb") as out, tar.extractfile(member) as source:
        while block := source.read(CHUNK):
            digest.update(block)
            out.write(block)
        out.flush()
        os.fsync(out.fileno())
    if digest.hexdigest() != listed["sha256"]:
        raise ModelError(f"{name} in the archive of {item['id']} failed its check: its sha256 "
                         f"differs from the catalogue's; nothing of it was installed")
    return base, digest.hexdigest()
