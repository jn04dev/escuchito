"""``library.retry_part`` (ENG-7; spec appendix B): retry one failed part of a recording.

A service module of the service list (``services.py``, plan 6.2), filled by lane L04. The
front end retries a part only through this method. It sets the part's crash count
(``segments.asr_attempts``) to 0 and then enqueues today's ``retry_segment`` worker command
unchanged (``pipeline/worker_commands.py`` is frozen and touches no counter), both in one
transaction. Only a ``failed`` part is taken, the one state ``retry_segment`` retries: a
reset of a part still queued or running would forget a crash the worker has counted.

Params: ``{"segment_id": <int>}``. Returns ``{"command_id": <int>}``, which ``command.result``
and the ``command_result`` push report on, as for ``command``.
"""
from __future__ import annotations

from .. import commands
from ..db.tx import immediate_transaction
from . import attempts


def handlers(ctx) -> dict:
    """Method name to handler, each taking the request's params. ``ctx`` is the
    ``services.ServiceContext``."""

    def retry_part(params) -> dict:
        segment_id = _segment_id(params)
        conn = ctx.conn()
        try:
            with immediate_transaction(conn):
                row = conn.execute("SELECT status FROM segments WHERE id=?", (segment_id,)).fetchone()
                if row is None:
                    raise ValueError(f"no part {segment_id}")
                if row[0] != "failed":
                    raise ValueError(f"part {segment_id} is {row[0]}; only a failed part can be retried")
                attempts.reset(conn, "segment", segment_id)
                command_id = commands.enqueue(conn, "retry_segment", {"segment_id": segment_id})
        finally:
            conn.close()
        return {"command_id": command_id}

    return {"library.retry_part": retry_part}


def _segment_id(params) -> int:
    value = params.get("segment_id") if isinstance(params, dict) else None
    if type(value) is not int or value <= 0:
        raise ValueError("library.retry_part requires a positive integer segment_id")
    return value
