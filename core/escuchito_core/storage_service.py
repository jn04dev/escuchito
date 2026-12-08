"""``library.audio``, ``storage.usage`` and ``models.remove_obsolete`` (AUD-3, AUD-8; spec appendix B).

A service module of the service list (``services.py``, plan 6.2), filled by lane L09.
``services.py`` refuses any name this module returns that the plan did not give it, and
any name served twice. Each handler takes the request's params and raises
``ValueError`` for bad ones, which the server answers as an error.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import threading
from dataclasses import dataclass
from pathlib import Path

from .audio_store import playback, states
from .models import store

GB = 1_000_000_000
# A Hugging Face repository id, ``<org>/<name>``: the only shape a removal target is built from.
_REPO_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class ObsoleteRefused(ValueError):
    """``models.remove_obsolete`` stopped before removing anything; the message says why."""


def _session_id(params) -> int:
    value = params.get("session_id") if isinstance(params, dict) else None
    if type(value) is not int or value < 1:
        raise ValueError("library.audio needs a session_id (a positive whole number)")
    return value


def handlers(ctx) -> dict:
    """Method name to handler, each taking the request's params. ``ctx`` is the
    ``services.ServiceContext``."""

    def library_audio(params) -> dict:
        session_id = _session_id(params)
        conn = ctx.conn()
        try:
            return playback.recording_audio(conn, ctx.paths(), session_id)
        finally:
            conn.close()

    def storage_usage(_params) -> dict:
        conn = ctx.conn()
        try:
            return usage(conn, ctx.paths(), ctx.settings())
        finally:
            conn.close()

    def models_remove_obsolete(params) -> dict:
        values = params if isinstance(params, dict) else {}
        confirm = values.get("confirm", False)
        if type(confirm) is not bool:
            raise ValueError("confirm must be true or false")
        root = cache_root()   # resolved once for the whole call
        if not confirm:
            return obsolete_plan(root)
        targets = values.get("targets")
        if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
            raise ValueError("a confirmed removal needs targets: the paths the confirm listed")
        return remove_obsolete(root, targets)

    return {"library.audio": library_audio, "storage.usage": storage_usage,
            "models.remove_obsolete": models_remove_obsolete}


def usage(conn, paths, settings) -> dict:
    """AUD-8's figures: the space kept audio and clips use, the audio 0.2.10 kept (shown
    apart, AUD-10: the ``legacy`` segments' files inside the home, each counted once),
    and the free disk space against ``disk_free_floor_gb`` (the warning stops nothing)."""
    kept = _folder(paths.kept_dir, lambda name: states.KEPT_NAME.fullmatch(name) is not None)
    clips = _folder(paths.clips_dir, lambda name: not name.startswith("."))
    home = os.path.abspath(paths.home) + os.sep
    legacy = {os.path.abspath(path) for (path,) in conn.execute(
        f"SELECT DISTINCT media_path FROM segments WHERE {states.legacy()} "
        "AND media_path IS NOT NULL")}
    before = _sizes(path for path in sorted(legacy) if path.startswith(home))
    disk = shutil.disk_usage(paths.home)
    floor = settings.disk_free_floor_gb
    return {"kept": kept, "clips": clips, "before_upgrade": before,
            "disk": {"free_bytes": disk.free, "total_bytes": disk.total, "floor_gb": floor,
                     "low": disk.free < floor * GB}}


def _folder(folder, wanted) -> dict:
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    return _sizes(os.path.join(folder, name) for name in names if wanted(name))


def _sizes(paths) -> dict:
    """Bytes and count of the regular files among ``paths`` (links are not followed)."""
    total = files = 0
    for path in paths:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
            files += 1
    return {"bytes": total, "files": files}


# -- AUD-8: removing the models 0.2.10 downloaded into the shared cache (SAT-34) --------
#
# Agent lesson L21 (plan review W13): the root is resolved once per call; a target is only
# ``<root>/models--<org>--<name>`` built from ``models.store.obsolete_repos()`` (L03's stub
# until L06 backs it with the catalogue); every target's type is read with ``lstat``
# before anything is removed; a symlink is unlinked, never followed; the run stops,
# removing nothing, when the list cannot be read or the targets outnumber it. A voiceprint
# is never touched here (SPK-16).
#
# It runs only from the user's confirmed action, and removes only what the user was shown
# (A2). The confirm (``confirm`` false) records, in this app process, the cache root as
# given and as resolved, the resolved root's device and inode, and each target's type,
# device, inode and size. The action takes that record once (a second action, or one
# after a restart, lists again), reads all of it again, and refuses the whole action,
# removing nothing, on any difference: a root that now resolves elsewhere, a target
# replaced at the same path, a folder that became a link. It then removes each target by
# its name inside the recorded root, opened without following a link, so nothing outside
# that root can go.


@dataclass(frozen=True)
class _Target:
    repo: str
    path: Path
    kind: str   # "directory" or "symlink"
    bytes: int
    identity: tuple = None   # (device, inode, size) as ``lstat`` read it


@dataclass(frozen=True)
class _Listing:
    """What one confirm showed: the root as given, where it led, that folder's (device,
    inode) (None when there is no cache yet), and the targets found in it."""
    root: Path
    real: str
    root_identity: tuple
    targets: tuple


class _Shown:
    """The listing the user last confirmed in this app process; an action takes it once."""

    def __init__(self):
        self._lock = threading.Lock()
        self._listing = None

    def put(self, listing: _Listing) -> None:
        with self._lock:
            self._listing = listing

    def take(self):
        with self._lock:
            listing, self._listing = self._listing, None
        return listing


_SHOWN = _Shown()


def cache_root(environ=None, home=None) -> Path:
    """The shared Hugging Face cache as the model store resolves it
    (``models.store.shared_cache``, MOD-3), so the removal acts on the folder the store
    reads. A relative ``HF_HUB_CACHE`` is refused: nothing is removed from a folder that
    depends on where the core was started."""
    root = store.shared_cache(environ, home)
    if not root.is_absolute():
        raise ObsoleteRefused(f"HF_HUB_CACHE is not an absolute path: {str(root)!r}")
    return root


def obsolete_plan(root: Path) -> dict:
    """What the confirmed action would remove now, recorded as the confirm the user sees;
    removes nothing."""
    listing = _listing(root)
    _SHOWN.put(listing)
    return {"root": str(root),
            "targets": [{"repo": t.repo, "path": str(t.path), "kind": t.kind, "bytes": t.bytes}
                        for t in listing.targets],
            "total_bytes": sum(t.bytes for t in listing.targets)}


def remove_obsolete(root: Path, confirmed: list) -> dict:
    """Remove the entries the last confirm listed, when ``confirmed`` names exactly them
    and nothing about the root or any of them has changed since; otherwise refuse with
    nothing removed."""
    shown = _SHOWN.take()
    now = _listing(root)
    if shown is None:
        raise ObsoleteRefused("nothing was confirmed in this session; nothing was removed "
                              "(ask again and confirm the list)")
    if sorted(confirmed) != sorted(str(t.path) for t in shown.targets):
        raise ObsoleteRefused("the paths given are not the ones the confirm lists; nothing "
                              "was removed (ask again and confirm the new list)")
    if now != shown:
        raise ObsoleteRefused("the cache or an entry in it changed since the confirm; nothing "
                              "was removed (ask again and confirm the new list)")
    removed, freed = [], 0
    if not shown.targets:
        return {"root": str(root), "removed": removed, "freed_bytes": freed}
    folder = _open_root(shown)
    try:
        for target in shown.targets:   # every target checked before the first removal
            _require_unchanged(folder, target, removed)
        for target in shown.targets:
            _require_unchanged(folder, target, removed)
            name = target.path.name
            try:
                if target.kind == "symlink":
                    os.unlink(name, dir_fd=folder)
                else:   # descriptor-based: a link inside is removed, never followed
                    shutil.rmtree(name, dir_fd=folder)
            except OSError as exc:
                raise ObsoleteRefused(f"could not remove {target.path} ({exc}); removed so far: "
                                      f"{removed}") from exc
            removed.append(str(target.path))
            freed += target.bytes
    finally:
        os.close(folder)
    return {"root": str(root), "removed": removed, "freed_bytes": freed}


def _listing(root: Path) -> _Listing:
    """Everything a confirm shows and an action checks, read now."""
    real, identity = _root_identity(root)
    return _Listing(root, real, identity, tuple(_checked_targets(root)))


def _root_identity(root: Path):
    real = os.path.realpath(root)
    try:
        info = os.stat(real)
    except FileNotFoundError:
        return real, None
    if not stat.S_ISDIR(info.st_mode):
        raise ObsoleteRefused(f"the cache {root} is not a folder; nothing was removed")
    return real, (info.st_dev, info.st_ino)


def _open_root(shown: _Listing) -> int:
    """The recorded root, opened without following a link and checked to be the same
    folder the confirm read (a link on the way swapped since then is refused)."""
    try:
        folder = os.open(shown.real, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ObsoleteRefused(f"the cache {shown.root} changed since the confirm ({exc}); "
                              "nothing was removed") from exc
    info = os.fstat(folder)
    if (info.st_dev, info.st_ino) != shown.root_identity:
        os.close(folder)
        raise ObsoleteRefused(f"the cache {shown.root} changed since the confirm; nothing was removed")
    return folder


def _require_unchanged(folder: int, target: _Target, removed: list) -> None:
    if _entry(target.path.name, folder) != (target.kind, target.identity):
        raise ObsoleteRefused(f"{target.path} changed since the confirm; removed so far: {removed}")


def _repos() -> list:
    """The obsolete list, checked whole: anything unreadable stops the run, and so does an
    entry the catalogue still uses (a model it reads from the shared cache, the speech
    model's repository today), which a wrong list must never remove."""
    try:
        repos = store.obsolete_repos()
        used = {item["repository"] for item in store.catalogue()["models"] if item.get("shared_cache")}
    except Exception as exc:  # noqa: BLE001 - an unreadable list removes nothing
        raise ObsoleteRefused(f"the obsolete list could not be read: {exc}") from exc
    if not isinstance(repos, list):
        raise ObsoleteRefused("the obsolete list could not be read: it is not a list")
    for repo in repos:
        parts = repo.split("/") if isinstance(repo, str) else []
        if len(parts) != 2 or not all(_REPO_PART.fullmatch(p) and ".." not in p for p in parts):
            raise ObsoleteRefused(f"the obsolete list could not be read: {repo!r} is not <org>/<name>")
    in_use = sorted(set(repos) & used)
    if in_use:
        raise ObsoleteRefused(f"the obsolete list names {', '.join(in_use)}, which the catalogue still "
                              "uses; nothing was removed")
    return list(dict.fromkeys(repos))


def _targets(root: Path, repos: list) -> list:
    """The entries of ``repos`` present under ``root``, typed by ``lstat``."""
    found = []
    for repo in repos:
        org, name = repo.split("/")
        path = root / f"models--{org}--{name}"
        kind, identity = _entry(path)
        if kind is None:
            continue
        if kind not in ("directory", "symlink"):
            raise ObsoleteRefused(f"{path} is not a folder or a link; nothing was removed")
        found.append(_Target(repo, path, kind, _tree_bytes(path) if kind == "directory" else 0,
                             identity))
    return found


def _checked_targets(root: Path) -> list:
    repos = _repos()
    allowed = {root / f"models--{org}--{name}" for org, name in (r.split("/") for r in repos)}
    targets = _targets(root, repos)
    paths = [t.path for t in targets]
    if len(targets) > len(repos) or len(set(paths)) != len(paths) or not set(paths) <= allowed:
        raise ObsoleteRefused("the entries found do not match the obsolete list; nothing was removed")
    return targets


def _entry(path, folder=None):
    """``(kind, (device, inode, size))`` of ``path`` as ``lstat`` reads it (inside the open
    ``folder`` when given); ``(None, None)`` when nothing is there."""
    try:
        info = os.lstat(path, dir_fd=folder)
    except FileNotFoundError:
        return None, None
    if stat.S_ISLNK(info.st_mode):
        kind = "symlink"
    else:
        kind = "directory" if stat.S_ISDIR(info.st_mode) else "other"
    return kind, (info.st_dev, info.st_ino, info.st_size)


def _tree_bytes(folder: Path) -> int:
    """The regular files' bytes under ``folder``; links are counted as nothing."""
    total = 0
    for parent, _dirs, files in os.walk(folder):   # os.walk does not follow links
        for name in files:
            info = os.lstat(os.path.join(parent, name))
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total
