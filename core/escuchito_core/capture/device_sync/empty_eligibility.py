"""Whether "Empty pendant" may start for one device, as one pure function (ruling 5).

The status snapshot calls it to enable or disable each device's button, and each route
calls it before it starts, each with the facts it can see: the app process knows whether
the supervisor runs, a claim or a recognise scan is in progress and what count the
snapshot shows; the orchestrator knows its own link (a drain, the storage back-off, the
connect sequence, the clock check, a refusal). The orchestrator publishes its answer for
the link, and the snapshot passes it through as ``link_blocked``, so the button and a real
start give the same reason.

It answers with a reason code or None, nothing else: it builds no confirmation and
nothing that could authorise a delete. Each code has one line in English and Spanish in
the app.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

REASONS = (
    "supervisor_down",       # the capture process is not running
    "claiming",              # a pairing is in progress
    "run_active",            # one run at a time, across both routes
    "busy",                  # a recognise scan or check holds the radio
    "not_connected",         # the paired device's link is not up
    "refused_firmware",      # the link was refused by the firmware gate (or is the ring era)
    "refused_shape",         # the link was refused by the LIST shape check
    "identity_unread",       # the firmware gate refused: the identity was not read (M2DFG2CR-01)
    "firmware_unsupported",  # a recognised device whose last check fails the gate
    "importing",             # a drain (or the reconcile before one) runs
    "preparing",             # storage not ready, the connect sequence or the clock check
    "count_unknown",         # the count the confirmation would name was not read
    "count_zero",            # nothing is stored
)


@dataclass(frozen=True)
class EmptyFacts:
    supervisor_up: bool = True
    claiming: bool = False
    run_active: bool = False
    busy: bool = False
    connected: bool = True
    refused: Optional[str] = None        # the connection's refusal error code, if refused
    firmware_ok: bool = True
    importing: bool = False
    preparing: bool = False
    link_blocked: Optional[str] = None   # the paired link's own reason, as last published
    needs_count: bool = True             # False for a recognised row: prepare reads it
    count: Optional[int] = None


def empty_refusal(facts: EmptyFacts) -> Optional[str]:
    """The first reason ``facts`` give not to start, or None when it may start."""
    if not facts.supervisor_up:
        return "supervisor_down"
    if facts.claiming:
        return "claiming"
    if facts.run_active:
        return "run_active"
    if facts.busy:
        return "busy"
    if not facts.connected:
        return "not_connected"
    if facts.refused == "list_shape_refused":
        return "refused_shape"
    if facts.refused == "identity_unread":
        return "identity_unread"
    if facts.refused is not None:
        return "refused_firmware"
    if not facts.firmware_ok:
        return "firmware_unsupported"
    if facts.importing:
        return "importing"
    if facts.preparing:
        return "preparing"
    if facts.link_blocked in REASONS:
        return facts.link_blocked
    if facts.needs_count:
        if facts.count is None:
            return "count_unknown"
        if facts.count <= 0:
            return "count_zero"
    return None
