"""The summary loop: titles and summaries for published recordings (app task).

Moved out of ``app_service.py`` by lane L03 without change of behaviour: the body is
``AppService._analysis_loop`` of 0.2.10 (``app_service.py:544-591`` at ``5a743e6``), with
``self._stop``, ``self.settings``, ``self._conn()`` and ``self.paths`` read through the
``services.ServiceContext`` (``ctx.stop``, ``ctx.settings()``, ``ctx.conn()``,
``ctx.paths()``). The settings and paths are read where the old body read them, so a
change made while the app runs reaches the loop as it did. The completion's write also
bumps the library's change mark, in the same transaction (lane L03's fix round 1, C4).

Lane L08: ``review.analyze`` calls Apple's model through the helper (SUM-1), and one pass
is ``Summariser.step``, so tests can drive it with their own clock, macOS version and
helper call. The states a recording's summary can be in, when it is due and what each
attempt writes are ``summary_analysis``'s; this module only runs them.
"""
from __future__ import annotations

import json
import platform
import time

from . import review, summary_analysis, summary_helper
from .library import change_mark


def macos_version():
    return platform.mac_ver()[0]


def run(ctx):
    # Local drafting is separate from capture.
    summariser = Summariser(ctx)
    while not ctx.stop.wait(2):
        if ctx.settings().consent_accepted:
            summariser.step()


class Summariser:
    """One recording per ``step``, newest first. ``invoke`` stands in for the helper call
    (``review.analyze``); ``clock`` gives epoch seconds; ``macos`` the macOS version."""

    def __init__(self, ctx, *, invoke=None, clock=time.time, macos=macos_version):
        self.ctx, self.invoke, self.clock, self.macos = ctx, invoke, clock, macos
        # The per-run set avoids busy retrying unavailable files/model failures.
        self.attempted = set()
        self.inspected = set()

    def step(self):
        """Summarise the first recording that is due; return its id, or None."""
        conn, macos, now = self.ctx.conn(), self.macos(), self.clock()
        try:
            candidates = conn.execute("SELECT id FROM sessions WHERE status='published' AND transcript_path IS NOT NULL ORDER BY id DESC").fetchall()
            for row in candidates:
                ident = row["id"]
                data = review.metadata(conn, ident)
                if not data.get("deleted") and ident not in self.inspected:
                    try:
                        text = review.transcript_path(conn, self.ctx.paths(), ident).read_text(encoding="utf-8")
                        data = review.refresh_analysis_input(conn, ident, text)
                        self.inspected.add(ident)
                    except (OSError, ValueError):
                        pass
                due = summary_analysis.due(data, now=now, macos=macos, tried_this_run=ident in self.attempted)
                if due is None:
                    continue
                self.attempted.add(ident)
                self._summarise(conn, ident, data, due, now=now, macos=macos)
                return ident
        except Exception:
            conn.rollback()
        finally:
            conn.close()
        return None

    def _summarise(self, conn, ident, data, due, *, now, macos):
        try:
            text = review.transcript_path(conn, self.ctx.paths(), ident).read_text(encoding="utf-8")
            review.update(conn, ident, summary_analysis.started(due, now=now, macos=macos))
            if not review.conversation_text(text).strip():
                result = summary_analysis.no_conversation()
            else:
                try:
                    result = review.analyze(text, self.ctx.settings().language, invoke=self.invoke,
                                            previous=data.get("analysis_pieces") or (), resend=due.resend)
                except summary_helper.Unavailable as exc:
                    result = summary_analysis.unavailable(exc)
            # A human correction made during inference always wins.
            conn.execute("BEGIN IMMEDIATE")
            current = review.metadata(conn, ident)
            if not current.get("edited"):
                current.update(result)
                conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (review.PREFIX + str(ident), json.dumps(current, ensure_ascii=False)))
                change_mark.bump(conn)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            review.update(conn, ident, summary_analysis.failed(exc))
