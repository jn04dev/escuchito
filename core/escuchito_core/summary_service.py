"""``library.retry_summary`` (SUM-5; spec appendix B).

A service module of the service list (``services.py``, plan 6.2), filled by lane L08.
``services.py`` refuses any name this module returns that the plan did not give it, and
any name served twice.

``library.retry_summary`` takes ``{"id": <session id>}`` and puts the recording's summary
back to ``pending``, which the summary loop takes on its next pass, sending again every
piece not summarised, filtered ones too (``summary_analysis.due``); the states it accepts
are ``summary_analysis.check_retry``'s. A short call: the summary itself is made on the
loop's thread, never on the read loop. The write moves the library's change mark, so the
front end hears ``library_changed``.
"""
from __future__ import annotations

from . import review, summary_analysis


def handlers(ctx) -> dict:
    """Method name to handler, each taking the request's params. ``ctx`` is the
    ``services.ServiceContext``."""

    def retry_summary(params):
        ident = params.get("id") if isinstance(params, dict) else None
        if type(ident) is not int:
            raise ValueError("library.retry_summary requires an integer id")
        conn = ctx.conn()
        try:
            fields = review.update(conn, ident, summary_analysis.retry_requested(), check=summary_analysis.check_retry)
            return {"id": ident, "analysis_status": str(fields["analysis_status"])}
        finally:
            conn.close()

    return {"library.retry_summary": retry_summary}
