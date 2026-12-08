"""Logging accessor for the ported capture modules.

Faithful rehome of V1's `omi_scribe.log.get` (NFR-5). V1 namespaced loggers under
`omi_scribe.<name>`; the port namespaces under `escuchito_core.capture.<name>`.
This is a logger-name change only and touches no capture/decode behaviour: the
ported code paths never read a logger name. The `setup()` half of V1's log module
(root handler wiring) is owned by the daemon runtime, not this port, so only the
`get` accessor is carried here.
"""

import logging


def get(name: str) -> logging.Logger:
    return logging.getLogger(f"escuchito_core.capture.{name}")
