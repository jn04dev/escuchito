"""Button event classifier + debounce FSM (FR-1).

Faithful port from omi-scribe V1 (`omi_scribe/device_control/buttons.py`). The ONLY change
from V1 is the intra-package logging import (`from ..log import get` -> `from .._log import
get`), mirroring how task 19 rehomed the BLE modules. The classifier logic, the debounce
window, and the actionable-tap mapping are byte-for-byte identical to V1.

The Omi firmware (3.0.19) does its OWN tap classification: a crisp double tap arrives
as a single DOUBLE_TAP(2) notification, and two taps ~450-480ms apart arrive as two
separate SINGLE_TAP(1) notifications (C-3, proven in `device_control_probe_run3.log`).
So this FSM does NOT synthesise a double from two singles -- doing so would collapse the
two-marker gesture SAT-8 requires. Its jobs are narrower and exactly what the probe log
warrants:

  1. Parse + classify the raw payload (via protocol.parse_event / classify).
  2. Drop the RELEASE(5) trailer that follows every tap by 30-255ms, and the never-fired
     PRESS(4) / dead LONG_TAP(3) codes: none is actionable (FR-1, C-2).
  3. Debounce a *duplicate of the same actionable tap* arriving within a short window --
     defence against a stray re-notification of the same value (e.g. a stack re-delivering
     the characteristic's current value on (re)subscribe). The window sits BELOW the closest
     real two-tap gap the probe log shows (450ms) so legitimate consecutive taps always pass,
     and ABOVE the RELEASE trailer window (which is code-filtered anyway). Do not tighten the
     default below what the probe log shows.

`feed()` returns a `Tap` for an actionable, non-debounced tap, or `None` for everything the
consumer should ignore (trailers, dead codes, debounced repeats). The consumer routes a
`Tap.DOUBLE` to the capture toggle and a `Tap.SINGLE` to the moment-marker path.
"""

from enum import Enum

from .._log import get
from . import protocol

log = get("device_control.buttons")

# Default debounce window: 300ms. The closest two intentional taps in the probe log are
# 450ms apart (a real two-SINGLE gesture that MUST survive, SAT-8); the firmware only emits
# two SINGLEs when they are too far apart to be a DOUBLE (a crisp double needs <~400ms), so
# genuine consecutive SINGLEs are always >~400ms apart. 300ms therefore swallows only stray
# duplicates, never a real gesture. RELEASE trailers (<=255ms) are already dropped by code.
_DEFAULT_DEBOUNCE_S = 0.3


class Tap(Enum):
    """An actionable button gesture surfaced to the daemon."""

    SINGLE = "single"
    DOUBLE = "double"


_ACTIONABLE = {
    protocol.ButtonEvent.SINGLE_TAP: Tap.SINGLE,
    protocol.ButtonEvent.DOUBLE_TAP: Tap.DOUBLE,
}


class ButtonClassifier:
    """Stateful classifier over the raw button-notification byte stream.

    Single-central, single-threaded: `feed` is called from the daemon's one notification
    path, so no locking is needed. Carries only the last actionable tap + its timestamp for
    the debounce; there is no cross-event assembly (the firmware already emits whole taps).
    """

    def __init__(self, debounce_window_s: float = _DEFAULT_DEBOUNCE_S) -> None:
        self._debounce_s = debounce_window_s
        self._last_tap: Tap | None = None
        self._last_tap_at: float | None = None

    def feed(self, data: bytes, now: float) -> Tap | None:
        """Classify one notification payload.

        `now` is a monotonic timestamp (seconds). Returns the actionable Tap, or None for a
        trailer / dead code / debounced duplicate. Never raises on a short or garbled payload.
        """
        event = protocol.classify(protocol.parse_event(data))
        tap = _ACTIONABLE.get(event)
        if tap is None:
            # RELEASE trailer, never-fired PRESS, dead LONG_TAP, or UNKNOWN: log + ignore.
            log.debug("button event ignored: %s raw=%s", event.name, bytes(data).hex())
            return None

        if (
            self._last_tap == tap
            and self._last_tap_at is not None
            and (now - self._last_tap_at) < self._debounce_s
        ):
            log.debug("button %s debounced (%.3fs since last)", tap.value, now - self._last_tap_at)
            return None

        self._last_tap = tap
        self._last_tap_at = now
        return tap
