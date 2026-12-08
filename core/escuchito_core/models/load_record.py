"""The record of a speech model whose load failed, which ``health`` reads (MOD-6).

The worker loads the model and ``health`` runs in the app's process, so a load that raises
is written to ``load_failed.json`` beside the check record, in ``<home>/models/<id>/``.
While the file it names is unchanged, ``health`` says the model cannot be used and that
recordings wait, instead of ``ok``. A changed or replaced file is not the one that failed,
so its record is passed over; a load that succeeds removes it. Written and read as the
check record is: PD-5's guard first, never through a link, a failure logged and not raised.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Optional

from . import check_record

log = logging.getLogger(__name__)

RECORD = "load_failed.json"


def note(paths: Any, model_id: str, path: Path, error: BaseException) -> None:
    """Record that the file at ``path`` raised ``error`` when it was loaded."""
    try:
        info = os.stat(path)
    except OSError:
        return  # gone already: nothing to say about it
    check_record.write_beside(paths.models_dir / model_id, {
        "path": str(path), "fingerprint": check_record.fingerprint(info),
        "error": f"{type(error).__name__}: {error}"}, RECORD, "load record")


def clear(paths: Any, model_id: str) -> None:
    """Remove the record after a load that succeeded (left by this process or an earlier one)."""
    from ..real_home_guard import refuse_real_home
    from .store import link_below

    record = paths.models_dir / model_id / RECORD
    if not os.path.lexists(record):
        return
    refuse_real_home(record.parent, what="models folder")
    if link_below(paths.models_dir, record) is not None:
        log.warning("the model load record %s was not removed: it is reached through a link", record)
        return
    try:
        record.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        log.warning("the model load record %s could not be removed", record, exc_info=True)


def failure(paths: Any, model_id: str, path: Path) -> Optional[str]:
    """The error the file at ``path`` raised at its last load, while it is unchanged; else None."""
    record = check_record.read_beside(paths.models_dir / model_id, RECORD)
    if record.get("path") != str(path):
        return None
    try:
        info = os.stat(path)
    except OSError:
        return None
    if record.get("fingerprint") != check_record.fingerprint(info):
        return None
    return str(record.get("error") or "an unknown error")
