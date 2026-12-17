"""The service list: every RPC method the app process serves (LIB-8, spec appendix B).

``app_service`` keeps the methods it served in 0.2.10 (appendix B's kept and changed
methods) and registers them here with every service module's handlers; new methods live
in the modules of ``MODULES``, in the pattern of ``recognition_service`` and
``empty_service``, so ``app_service.py`` does not grow (plan 6.2).

THE CONTRACT. ``collect`` builds the one table of handlers and refuses, with
``ServiceListError``:

* a name outside appendix B (``APPENDIX_B``): a removed method (``jev.*``, ``summary.*``,
  ``transcripts.list`` and the rest) can never come back by accident;
* a name served twice;
* a name its module was not given in plan 6.2 (``MODULES``): two lanes never fill one
  method, and the app never serves a new method itself.

``ServiceContext`` is what a module's ``handlers(ctx)`` gets. ``paths`` and ``settings`` are
getters, because a settings change replaces both while the app runs; ``conn`` opens a new
connection each call (close it); ``jobs`` runs a long call off the read loop
(``jobs.JobRunner``); ``push`` sends one of ``PUSHES``; ``blocked_reason`` is the refusal
check the device services use (``recognition_service.guarded_handlers``); ``stop`` is set
when the app shuts down, and ends the app tasks (``app_tasks``) that take the same ``ctx``.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from . import export_service, pendant_service, storage_service, summary_service, usb_service, worker_restart_service
from .asr import retry_service
from .library import service as library_service
from .models import service as models_service
from .speakers import people_service, service as speakers_service
from .updater import service as updater_service

KEPT = frozenset({
    "ping", "status", "settings.get", "settings.set", "command", "command.result",
    "device.claim", "device.rename",
    "device.recognise.scan", "device.recognise.check", "device.recognise.forget",
    "device.recognise.dismiss",
    "device.empty.start", "device.empty.prepare", "device.empty.confirm",
    "device.empty.cancel", "device.empty.dismiss",
    "transcripts.empty_deleted", "transcripts.batch", "transcripts.review", "shutdown",
})
CHANGED = frozenset({"health"})

# Plan 6.2: the module that fills each new method. A module returns {} until its lane.
MODULES = (
    (library_service, frozenset({"library.days", "library.calendar", "library.search",
                                 "library.recording"})),
    (storage_service, frozenset({"library.audio", "storage.usage", "models.remove_obsolete"})),
    (summary_service, frozenset({"library.retry_summary"})),
    (retry_service, frozenset({"library.retry_part"})),
    (speakers_service, frozenset({"speakers.queue", "speakers.name", "speakers.unname",
                                  "speakers.merge", "speakers.move_turn", "speakers.undo",
                                  "speakers.suggestion", "speakers.auto", "speakers.dismiss", "speakers.retry"})),
    (people_service, frozenset({"people.list", "people.rename", "people.delete",
                                "people.delete_voiceprints"})),
    (export_service, frozenset({"export.write"})),
    (models_service, frozenset({"models.list", "models.download", "models.cancel"})),
    (worker_restart_service, frozenset({"processes.restart_worker"})),
    (usb_service, frozenset({"usb.resolve_volume", "usb.status", "usb.eject"})),
    (pendant_service, frozenset({"device.pendants.list", "device.pendants.switch",
                                 "device.pendants.forget", "device.claim.confirm"})),
    (updater_service, frozenset({"updater.status", "updater.check",
                                 "updater.install", "updater.cancel"})),
)
NEW = frozenset().union(*(names for _module, names in MODULES))
APPENDIX_B = KEPT | CHANGED | NEW

# Every push the app sends: the four of 0.2.10 and appendix B's two new ones.
PUSHES = frozenset({"status", "event", "command_result", "claim_progress",
                    "library_changed", "job_progress"})


class ServiceListError(ValueError):
    """The handlers break the contract above; the message names the method and module."""


@dataclass(frozen=True)
class ServiceContext:
    conn: Callable[[], Any]
    paths: Callable[[], Any]
    settings: Callable[[], Any]
    jobs: Any
    push: Callable[[str, Optional[dict]], None]
    blocked_reason: Callable[[], Optional[str]]
    stop: threading.Event


def collect(app_handlers: Mapping[str, Callable], ctx: ServiceContext) -> dict:
    """The app's own handlers plus every module's, checked against the contract."""
    table: dict = {}

    def add(owner: str, allowed: frozenset, served: Mapping[str, Callable]) -> None:
        for name, handler in served.items():
            if name not in APPENDIX_B:
                raise ServiceListError(f"{owner} serves {name!r}, which is not in spec appendix B")
            if name not in allowed:
                raise ServiceListError(f"{owner} serves {name!r}, which plan 6.2 gives to another module")
            if name in table:
                raise ServiceListError(f"{owner} serves {name!r}, which is already served")
            table[name] = handler

    add("app_service", KEPT | CHANGED, app_handlers)
    for module, names in MODULES:
        add(module.__name__, names, module.handlers(ctx))
    return table


def register(server: Any, app_handlers: Mapping[str, Callable], ctx: ServiceContext) -> dict:
    """Collect the table and register every handler on ``server``; returns the table."""
    table = collect(app_handlers, ctx)
    for name, handler in table.items():
        server.register(name, handler)
    return table
