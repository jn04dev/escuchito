"""The values the real core gives the storage guard's three ``status`` fields and a recording's
``summary.reason``, unmeasured and measured, whose JSON types ``core_answers.py`` keeps as
``field_types`` (conformance-types.test.mjs compares the fake's with them).

Unmeasured is a scratch home the guard has not run on, and a recording whose summary is
ready. Measured is the same home after one tick of the real guard over the fake pendant's
readings (2 files, seen now), and a recording whose summary the core's own writer marked
unavailable (``summary_analysis.unavailable``). ``status`` is ``AppService._snapshot`` and the
recording the ``library.recording`` handler's answer.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "core"))

from escuchito_core import review, services, summary_analysis, summary_helper  # noqa: E402
from escuchito_core.app_service import AppService  # noqa: E402
from escuchito_core.library import service as library_service  # noqa: E402
from escuchito_core.pipeline import storage_guard as guard  # noqa: E402
from escuchito_core.settings import Settings  # noqa: E402

CLOCK = 1_774_252_800.0   # the guard's clock: the pendant is seen at this instant
STARTED = "2026-11-20T15:20:00-07:00"


def field_values(base: dict) -> dict:
    """``{"unmeasured": {...}, "measured": {...}}``, each field by its path in its answer."""
    with tempfile.TemporaryDirectory(prefix="l38-conformance-") as tmp:
        root = Path(tmp)
        app = AppService(home=root / "home", transcripts_dir=root / "out", settings=Settings(**base))
        ctx = services.ServiceContext(conn=app._conn, paths=lambda: app.paths, settings=lambda: app.settings,
                                      jobs=None, push=lambda *a: None, blocked_reason=lambda: None, stop=threading.Event())
        recording = library_service.handlers(ctx)["library.recording"]
        conn = app._conn()
        try:
            with conn:
                ident = conn.execute("INSERT INTO sessions(uuid, kind, status, started_at, ended_at, created_at, updated_at) "
                                     "VALUES ('conformance-types', 'live', 'published', ?, ?, ?, ?)",
                                     (STARTED, STARTED, STARTED, STARTED)).lastrowid

            def read(record: dict) -> dict:
                with conn:
                    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"{review.PREFIX}{ident}", json.dumps(record)))
                device = app._snapshot()["device"]
                return {**{f"device.{key}": device[key] for key in ("storage_pressure_tier", "storage_health", "storage_staleness")},
                        "summary.reason": recording({"id": ident})["summary"]["reason"]}

            unmeasured = read({"summary": "A short summary.", "analysis_status": "ready"})
            with conn:
                conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                                 [(guard.M_LAST_SEEN_AT, str(CLOCK)), (guard.M_STORAGE_FILES, "2")])
            guard.StorageGuard(conn, clock=lambda: CLOCK).tick()
            unavailable = summary_helper.Unavailable("modelNotReady", "Apple Intelligence is unavailable.")
            measured = read({"summary": "", **summary_analysis.unavailable(unavailable)})
        finally:
            conn.close()
    return {"unmeasured": unmeasured, "measured": measured}
