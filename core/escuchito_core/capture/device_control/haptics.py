"""Haptic feedback writer + FR-4 vocabulary.

Faithful port from omi-scribe V1 (`omi_scribe/device_control/haptics.py`). The ONLY change
from V1 is the intra-package logging import (`from ..log import get` -> `from .._log import
get`). The haptic vocabulary, the injected-client model, and the MANDATORY response=True
write are byte-for-byte identical to V1.

The haptic motor is driven over char `cab1ab96` with a single preset byte (1/2/3 =
100/300/500ms, C-4). This writer maps the daemon's events to the fixed vocabulary:

    capture started  -> 500ms   (one long buzz, preset 3)
    capture stopped  -> 100ms x2 ~300ms apart  (two short buzzes, preset 1)
    marker ack       -> 100ms   (one short buzz, preset 1)
    muted no-op      -> silence  (no write at all; silence is the signal, FR-3)

L3 is why response=True is not merely passed but asserted in the tests: macOS/bleak
silently DROP a write-without-response to this characteristic, so every write here MUST
be write-with-response. The writer never opens its own connection -- it rides the daemon's
single BleakClient (NFR-4), injected here and refreshed per connection via set_client.
"""

import asyncio
from collections.abc import Awaitable, Callable

from .._log import get
from . import protocol

log = get("device_control.haptics")

# Gap between the two short buzzes of the "stopped" pattern. ~300ms reads as a distinct
# double-buzz rather than one long one; kept injectable so tests do not actually sleep.
_STOPPED_GAP_S = 0.3


class HapticWriter:
    """Write-with-response haptic acks on the daemon's live client (FR-4).

    `client` may be None (no live link): every method then no-ops with a debug line rather
    than raising, so a buzz can never kill the daemon. The daemon updates the client each
    connection via set_client.
    """

    def __init__(
        self,
        client=None,
        *,
        gap_s: float = _STOPPED_GAP_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._client = client
        self._gap_s = gap_s
        self._sleep = sleep

    def set_client(self, client) -> None:
        self._client = client

    async def _buzz(self, preset: int) -> bool:
        client = self._client
        if client is None:
            log.debug("haptic buzz (preset %d) skipped: no live client", preset)
            return False
        try:
            # response=True is MANDATORY (L3): a response=False write to cab1ab96 is silently
            # dropped by macOS/bleak, so the user would feel nothing.
            await client.write_gatt_char(protocol.HAPTIC_CHAR, bytes([preset]), response=True)
        except Exception as e:  # noqa: BLE001 - a failed buzz must never kill the daemon
            log.warning("haptic write (preset %d) failed: %s: %s", preset, type(e).__name__, e)
            return False
        return True

    async def capture_started(self) -> None:
        """500ms single buzz (preset 3): capture has actually started."""
        await self._buzz(protocol.HAPTIC_LONG)

    async def capture_stopped(self) -> None:
        """100ms x2 (~300ms apart, preset 1 twice): capture stopped / muted."""
        await self._buzz(protocol.HAPTIC_SHORT)
        await self._sleep(self._gap_s)
        await self._buzz(protocol.HAPTIC_SHORT)

    async def marker_ack(self) -> None:
        """100ms single buzz (preset 1): a moment marker was recorded."""
        await self._buzz(protocol.HAPTIC_SHORT)
