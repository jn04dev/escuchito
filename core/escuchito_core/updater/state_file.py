"""The updater's small persisted record, ``<home>/updater.json``.

Two facts must outlive the process:

* ``installing``: ``{"from": <version>, "to": <version>, "at": <iso>}``, written right before
  the swap helper is spawned. At the next start the updater compares it with the running
  version: equal to ``to`` means the swap landed ("Updated to version X"); anything else means
  it did not (the helper rolled back or never ran), which is logged and shown quietly.
* ``rejected``: ``{"version", "sha256", "reason", "at"}``, the last version whose archive
  failed verification. The auto-updater never retries that exact archive; a newer manifest
  (or a re-published archive with a different digest) is tried as usual.

Writes go through a same-folder temporary file and ``os.replace``, as ``settings.py`` does,
under the real-home guard. A missing, unreadable or malformed file reads as empty: losing
this record costs at most one notice or one extra verification attempt, never a weaker check.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

FILENAME = "updater.json"
_LOCK = threading.Lock()


def path_for(home: Any) -> Path:
    return Path(home).expanduser() / FILENAME


def read(path: Optional[Path]) -> dict[str, Any]:
    """The record at ``path``; ``{}`` when there is none or it cannot be read."""
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        log.warning("updater record %s unreadable, treated as empty: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def update(path: Optional[Path], **changes: Any) -> bool:
    """Merge ``changes`` into the record (a value of None removes its key). False on failure."""
    if path is None:
        return False
    from ..real_home_guard import refuse_real_home

    target = Path(path)
    with _LOCK:
        try:
            refuse_real_home(target.parent, what="updater record folder")
            refuse_real_home(target, what="updater record")
            data = read(target)
            for key, value in changes.items():
                if value is None:
                    data.pop(key, None)
                else:
                    data[key] = value
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, target)
            finally:
                try:
                    os.unlink(name)
                except FileNotFoundError:
                    pass
            return True
        except Exception as exc:  # noqa: BLE001 - the record is advisory; never block an update on it
            log.warning("updater record %s not written: %s", target, exc)
            return False
