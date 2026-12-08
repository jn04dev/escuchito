"""Counts the library serves (LIB-3; spec appendix B).

``status`` carries the Deleted count. 0.2.10 derived it from ``status.recent`` (the whole
list, built for every status push, ``app_service.py:317`` at ``5a743e6``); with ``recent``
gone it comes from ``deleted_count``, one query with the same rule: a recording that is
listed (``published``, ``failed`` or ``ended``), whose ``review.<id>`` record says
``deleted``, and that is not yet in the Trash (no ``trashed_at``): the visibility rule
itself, ``visibility.view_of``, read through ``visibility.view_sql``. An unreadable record counts
as not deleted, as it never reached the old list's Deleted state either.
"""
from __future__ import annotations

from .visibility import register_view, view_sql

_DELETED = f"""
SELECT COUNT(*) FROM sessions s JOIN meta m ON m.key = 'review.' || s.id
WHERE s.status IN ('published', 'failed', 'ended') AND {view_sql('m.value')} = 'deleted'
"""


def deleted_count(conn) -> int:
    """How many recordings the Deleted view holds."""
    register_view(conn)
    return int(conn.execute(_DELETED).fetchone()[0])
