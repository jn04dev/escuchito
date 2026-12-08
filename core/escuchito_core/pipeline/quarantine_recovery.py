"""Startup recovery for interrupted quarantine filesystem transitions."""
from __future__ import annotations

import logging
import os
import sqlite3
import stat
import uuid
from pathlib import Path
from typing import Optional, Union

from .quarantine import (
    PARTIAL_PREFIX,
    RESERVATION_PREFIX,
    QuarantineKind,
    _open_quarantine_dir,
)


log = logging.getLogger(__name__)

DELETE_SUFFIX = ".delete"


def delete_tombstone_name(original_name: str) -> str:
    """Mint the private name used while deleting one failed-audio file."""
    if Path(original_name).name != original_name or original_name in ("", ".", ".."):
        raise ValueError(f"invalid failed-audio name: {original_name!r}")
    return f".{original_name}.{uuid.uuid4().hex}{DELETE_SUFFIX}"


def _delete_tombstone_original(name: str) -> Optional[str]:
    """Decode names minted by ``delete_tombstone_name`` and reject lookalikes."""
    if not name.startswith(".") or not name.endswith(DELETE_SUFFIX):
        return None
    payload = name[1 : -len(DELETE_SUFFIX)]
    original, separator, nonce = payload.rpartition(".")
    if (
        not separator
        or not original
        or Path(original).name != original
        or original in (".", "..")
    ):
        return None
    try:
        parsed_nonce = uuid.UUID(hex=nonce)
    except ValueError:
        return None
    if parsed_nonce.hex != nonce:
        return None
    return original


def scavenge_abandoned_reservations(
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
    protected: set,
) -> list[Path]:
    """Reclaim ``.reserved-`` copies that no committed intent references.

    A reservation is created BEFORE its durable intent commits, so a crash in that window
    leaves a ``.reserved-`` file with nothing pointing at it: the partial scavenger skips
    it (different prefix -- that separation is deliberate, and is what stops a LIVE
    reservation being deleted mid-transition), intent reconciliation skips it (no intent
    to drive it), and ``purge_gated`` never touches ``failed/`` by contract. Without this
    it accumulates forever: the same permanent-orphan class the reservation scheme was
    introduced to fix, merely under a new name.

    ``protected`` holds the reservation basenames referenced by intents that DID commit.
    Those are mid-transition and belong to reconciliation; deleting one destroys the
    durable evidence its forward roll depends on. This takes the set explicitly rather
    than reading the store itself because a reservation is only abandoned RELATIVE to a
    complete view of the intents -- a partial view would delete live evidence.
    """
    scavenged: list[Path] = []
    for kind in (QuarantineKind.GATED, QuarantineKind.FAILED):
        with _open_quarantine_dir(
            app_support_root, kind, vault_root=vault_root, create=False
        ) as directory:
            if directory is None:
                continue
            directory.require_stable()
            with os.scandir(directory.descriptor) as entries:
                names = sorted(entry.name for entry in entries)
            removed = False
            for name in names:
                if not name.startswith(RESERVATION_PREFIX) or name in protected:
                    continue
                try:
                    info = os.stat(
                        name, dir_fd=directory.descriptor, follow_symlinks=False
                    )
                except FileNotFoundError:
                    continue
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                    continue
                directory.require_stable()
                try:
                    os.unlink(name, dir_fd=directory.descriptor)
                except FileNotFoundError:
                    continue
                directory.require_stable()
                scavenged.append(directory.path / name)
                removed = True
            if removed:
                os.fsync(directory.descriptor)
    if scavenged:
        log.info(
            "quarantine reclaimed %d abandoned reservation(s)", len(scavenged)
        )
    return scavenged


def scavenge_partial_copies(
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
) -> list[Path]:
    """Remove abandoned partial copies from both quarantines at startup."""
    scavenged: list[Path] = []
    for kind in (QuarantineKind.GATED, QuarantineKind.FAILED):
        with _open_quarantine_dir(
            app_support_root, kind, vault_root=vault_root, create=False
        ) as directory:
            if directory is None:
                continue
            directory.require_stable()
            with os.scandir(directory.descriptor) as entries:
                names = sorted(entry.name for entry in entries)
            removed = False
            for name in names:
                if not name.startswith(PARTIAL_PREFIX):
                    continue
                try:
                    info = os.stat(
                        name,
                        dir_fd=directory.descriptor,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    continue
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                    continue
                directory.require_stable()
                try:
                    os.unlink(name, dir_fd=directory.descriptor)
                except FileNotFoundError:
                    continue
                directory.require_stable()
                scavenged.append(directory.path / name)
                removed = True
            if removed:
                os.fsync(directory.descriptor)
    return scavenged


def reconcile_delete_tombstones(
    conn: sqlite3.Connection,
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
) -> list[Path]:
    """Restore or finish failed-audio deletes according to durable row state."""
    resolved: list[Path] = []
    with _open_quarantine_dir(
        app_support_root,
        QuarantineKind.FAILED,
        vault_root=vault_root,
        create=False,
    ) as directory:
        if directory is None:
            return resolved
        directory.require_stable()
        with os.scandir(directory.descriptor) as entries:
            names = sorted(entry.name for entry in entries)
        changed = False
        for name in names:
            original_name = _delete_tombstone_original(name)
            if original_name is None:
                continue
            try:
                info = os.stat(
                    name,
                    dir_fd=directory.descriptor,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                continue
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                continue
            original = directory.path / original_name
            referenced = conn.execute(
                "SELECT 1 FROM segments WHERE media_path=? LIMIT 1",
                (str(original),),
            ).fetchone()
            directory.require_stable()
            if referenced is not None:
                try:
                    os.stat(
                        original_name,
                        dir_fd=directory.descriptor,
                        follow_symlinks=False,
                    )
                except FileNotFoundError:
                    os.rename(
                        name,
                        original_name,
                        src_dir_fd=directory.descriptor,
                        dst_dir_fd=directory.descriptor,
                    )
                    action = "restore"
                else:
                    log.error(
                        "delete tombstone retained because referenced path is occupied "
                        "tombstone=%s original=%s",
                        directory.path / name,
                        original,
                    )
                    continue
            else:
                try:
                    os.unlink(name, dir_fd=directory.descriptor)
                except FileNotFoundError:
                    continue
                action = "finish"
            directory.require_stable()
            tombstone = directory.path / name
            resolved.append(tombstone)
            changed = True
            log.info(
                "delete tombstone reconciled action=%s tombstone=%s original=%s",
                action,
                tombstone,
                original,
            )
        if changed:
            os.fsync(directory.descriptor)
    return resolved
