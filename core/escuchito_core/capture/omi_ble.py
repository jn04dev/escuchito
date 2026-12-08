"""Omi BLE CaptureSource (FR-1, FR-2).

SUPERSEDED BY ``capture/omi_link.py`` FOR THE PRODUCTION PATH (Slice B ownership
ruling, ratified 2026-07-27). ``events()`` is NOT wired into the daemon and must not
be: ``StandbyManager`` owns the single BleakClient for the whole daemon lifetime in
range, and this class's connect/reconnect/subscribe loop would be a second, competing
owner of the same link. Its load-bearing internals are reused rather than copied --
``protocol.py`` framing (L1-protected), the Opus decode path, the device-info + codec
reads, and the FR-1 priming idiom, which now lives in ``BleakOmiLink.start_notify``.
The class stays in-tree as the ported task-19 reference and for the spike/bench paths
until the Phase-2 cleanup task removes it. If you are here looking for where audio
enters the system, it is ``standby.StandbyManager`` -> ``frame_sink``.

Discovery is by advertised service UUID or device name at runtime; no MAC/UUID is
ever cached or persisted. Includes the cold-start workaround proven in the Phase-0
spike: a priming read of the audio characteristic plus subscribe retries until
notifications actually arrive.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Callable

from bleak import BleakClient, BleakScanner

from . import protocol
from ._log import get
from .source import CaptureEvent, CaptureSource, Connected, DeviceInfo, Disconnected, FrameReceived

log = get("capture.ble")


class UnsupportedCodecError(RuntimeError):
    """Device reports a codec we cannot decode; refusing to capture (FR-2)."""


class OmiBleSource(CaptureSource):
    def __init__(
        self,
        name_hints: tuple[str, ...] = ("omi", "friend"),
        scan_timeout: float = 15.0,
        first_frame_timeout: float = 5.0,
        prime_attempts: int = 5,
        reconnect_initial_s: float = 2.0,
        reconnect_max_s: float = 30.0,
        on_client: Callable[[object | None], None] | None = None,
    ):
        self._name_hints = tuple(h.lower() for h in name_hints)
        self._scan_timeout = scan_timeout
        self._first_frame_timeout = first_frame_timeout
        self._prime_attempts = prime_attempts
        self._reconnect_initial_s = reconnect_initial_s
        self._reconnect_max_s = reconnect_max_s
        # Away-capture sync surfaces the live connected client here (BleakClient or
        # None on teardown); typed loosely to avoid a bleak import in consumers.
        self._on_client = on_client
        self._stopped = asyncio.Event()

        # Mutable audio subscription (FR-2, Escuchito device control). `_audio_wanted` is the
        # DESIRED state and persists across reconnects: a reconnect while muted must come back
        # up idle, not capturing. `_audio_subscribed` tracks the ACTUAL subscription on the
        # live client and is reset per connection. The live client + the per-connection frame
        # queue / assembler / disconnected event are hoisted to instance state so the daemon's
        # unsubscribe_audio()/subscribe_audio() control methods (D-6) can act on the open link.
        self._audio_wanted = True   # V1 default: capture on connect (SAT-7 behaviour)
        self._audio_subscribed = False
        self._client: BleakClient | None = None
        self._frames: asyncio.Queue[tuple[bytes, float]] | None = None
        self._assembler: protocol.FrameAssembler | None = None
        self._disconnected: asyncio.Event | None = None

    async def stop(self) -> None:
        self._stopped.set()

    def _on_notify(self, _char, data: bytearray) -> None:
        # Hoisted from a per-connection closure to a bound method so subscribe_audio() can
        # re-register the SAME callback on the open client. Guarded against a stray callback
        # arriving between connections (queue/assembler swapped out).
        frames, assembler = self._frames, self._assembler
        if frames is None or assembler is None:
            return
        at = time.monotonic()
        for frame in assembler.feed(bytes(data)):
            frames.put_nowait((frame, at))

    async def unsubscribe_audio(self) -> bool:
        """Mute to connected-idle (FR-2): stop audio notifies, STAY connected.

        Sets the desired state to muted (so a reconnect stays idle) and, if a client is live
        and currently subscribed, stops the notify. Never disconnects and never re-fires the
        on_client announce (the sync layer keeps its client reference for idle-window drains).
        Idempotent: a no-op if already muted or no live client.
        """
        self._audio_wanted = False
        client = self._client
        if client is None or not self._audio_subscribed:
            return False
        try:
            await client.stop_notify(protocol.AUDIO_CHAR)
        except Exception as e:  # noqa: BLE001 - a failed unmute must not kill the daemon
            log.warning("unsubscribe_audio stop_notify failed: %s: %s", type(e).__name__, e)
            return False
        self._audio_subscribed = False
        log.info("audio unsubscribed (muted); staying connected")
        return True

    async def subscribe_audio(self) -> bool:
        """Start capture from connected-idle (FR-2): (re)subscribe audio on the open link.

        Sets the desired state to capturing and, if a client is live and not already
        subscribed, primes + starts the notify so frames resume flowing into the running
        events() loop. Does NOT re-fire the on_client announce. Unlike the cold-start connect,
        this does NOT run the frame-verification loop: that loop reads frames.empty() to detect
        flow, which would race the concurrently-running consumer in events() (the consumer
        could drain each frame before the check sees it, causing a false failure). On a warm,
        already-connected link a prime-read + start_notify is sufficient.
        """
        self._audio_wanted = True
        client = self._client
        if client is None or self._audio_subscribed:
            return False
        try:
            try:
                await client.read_gatt_char(protocol.AUDIO_CHAR)  # priming read (cold-start idiom)
            except Exception:
                pass
            await client.start_notify(protocol.AUDIO_CHAR, self._on_notify)
        except Exception as e:  # noqa: BLE001 - a failed start must not kill the daemon
            log.warning("subscribe_audio failed: %s: %s", type(e).__name__, e)
            return False
        self._audio_subscribed = True
        log.info("audio subscribed on the open link (start-from-idle)")
        return True

    async def events(self) -> AsyncIterator[CaptureEvent]:
        backoff = self._reconnect_initial_s
        while not self._stopped.is_set():
            device = await self._discover()
            if device is None:
                if self._stopped.is_set():
                    break
                log.info("device not found; retrying in %.0fs", backoff)
                await self._sleep(backoff)
                backoff = min(backoff * 2, self._reconnect_max_s)
                continue

            disconnected = asyncio.Event()
            frames: asyncio.Queue[tuple[bytes, float]] = asyncio.Queue()
            assembler = protocol.FrameAssembler()
            # Publish the per-connection state so the subscribe/unsubscribe control methods
            # (and the hoisted _on_notify) act on THIS connection's queue + assembler.
            self._frames = frames
            self._assembler = assembler
            self._disconnected = disconnected

            def on_disconnect(_client: BleakClient) -> None:
                disconnected.set()

            client_announced = False
            try:
                async with BleakClient(device, disconnected_callback=on_disconnect) as client:
                    # Expose the live client to the control methods for THIS connection; a
                    # fresh connection is never subscribed until the priming block below runs.
                    self._client = client
                    self._audio_subscribed = False
                    info = await self._read_device_info(client, device)
                    log.info(
                        "connected name=%r codec=%s firmware=%s hardware=%s",
                        info.name, info.codec_name, info.firmware_revision, info.hardware_revision,
                    )
                    if info.codec_id not in protocol.SUPPORTED_CODEC_IDS:
                        log.error(
                            "unsupported codec %s (id=%d); refusing to capture (FR-2)",
                            info.codec_name, info.codec_id,
                        )
                        raise UnsupportedCodecError(info.codec_name)

                    yield Connected(info)

                    # Subscribe audio only if capture is WANTED. A reconnect while muted
                    # (_audio_wanted False, set by unsubscribe_audio) comes up connected-idle:
                    # no audio subscription, no frames, exactly the state FR-2 requires. The
                    # cold-start priming loop runs here (no concurrent consumer yet), unlike
                    # the warm resubscribe in subscribe_audio().
                    if self._audio_wanted:
                        streaming = await self._subscribe_with_priming(
                            client, self._on_notify, frames, disconnected)
                        if not streaming:
                            yield Disconnected("no audio notifications after priming retries")
                            continue
                        self._audio_subscribed = True

                    # Surface the live client to the sync layer once we have SETTLED into a
                    # steady state: after audio priming when capturing, or immediately when
                    # idle (there is no audio stream to starve, and the sync layer needs the
                    # client to run idle-window drains, FR-8). Announcing a CAPTURING connection
                    # before priming lets the sync layer start a large storage READ that
                    # saturates the link, so priming never sees audio, gives up after ~30s, and
                    # tears the connection down mid-pull — a 30s connect/disconnect loop (B2).
                    # A capturing connection whose priming failed above skips this announce (and
                    # so the finally's on_client(None)) via client_announced, keeping exactly-
                    # once [client, None] per connection. Mute/resubscribe on an already-
                    # announced link never re-fire this.
                    if self._on_client is not None:
                        client_announced = True
                        try:
                            self._on_client(client)
                        except Exception as e:  # noqa: BLE001 - callback must never kill capture
                            log.warning("on_client(client) raised: %s: %s", type(e).__name__, e)

                    backoff = self._reconnect_initial_s  # healthy stream resets backoff
                    while not self._stopped.is_set() and not disconnected.is_set():
                        try:
                            frame, at = await asyncio.wait_for(frames.get(), timeout=0.5)
                        except TimeoutError:
                            continue
                        yield FrameReceived(frame, at)

                    # Drain anything the callback queued before we noticed the exit condition,
                    # then recover the final in-flight frame (already-captured data is never lost).
                    while not frames.empty():
                        frame, at = frames.get_nowait()
                        yield FrameReceived(frame, at)
                    tail = assembler.flush()
                    if tail:
                        yield FrameReceived(tail, time.monotonic())

                    reason = "stopped" if self._stopped.is_set() else "ble disconnect"
                    yield Disconnected(reason)

            except UnsupportedCodecError:
                raise
            except Exception as e:  # noqa: BLE001 - any BLE failure means reconnect
                log.warning("connection error: %s: %s", type(e).__name__, e)
                tail = assembler.flush()
                if tail:
                    yield FrameReceived(tail, time.monotonic())
                yield Disconnected(f"{type(e).__name__}: {e}")
                await self._sleep(backoff)
                backoff = min(backoff * 2, self._reconnect_max_s)
            finally:
                # Drop the per-connection references first, so a control method (unsubscribe/
                # subscribe) racing the teardown sees no live client and safely no-ops. Note
                # _audio_wanted is intentionally NOT reset: it is the desired state and must
                # survive the reconnect so a muted link comes back idle.
                self._client = None
                self._audio_subscribed = False
                self._frames = None
                self._assembler = None
                self._disconnected = None
                # Fires once on every teardown of a connection we announced (normal exit,
                # no-audio continue, or exception path), never when the client was never
                # surfaced (e.g. UnsupportedCodecError before the announce above).
                if client_announced and self._on_client is not None:
                    try:
                        self._on_client(None)
                    except Exception as e:  # noqa: BLE001 - callback must never kill capture
                        log.warning("on_client(None) raised: %s: %s", type(e).__name__, e)

    async def _discover(self):
        log.info("scanning up to %.0fs for Omi (service %s)", self._scan_timeout, protocol.SERVICE_UUID)
        self._last_rssi = None  # advertisement RSSI of the matched device (best-effort)

        def matcher(dev, adv) -> bool:
            uuids = [u.lower() for u in (adv.service_uuids or [])]
            name = (dev.name or adv.local_name or "").lower()
            if protocol.SERVICE_UUID in uuids or any(h in name for h in self._name_hints):
                self._last_rssi = getattr(adv, "rssi", None)
                return True
            return False

        try:
            return await BleakScanner.find_device_by_filter(matcher, timeout=self._scan_timeout)
        except Exception as e:  # scan failure is usually a permissions problem
            log.error(
                "BLE scan failed: %s: %s (if this is a permission error, grant the "
                "terminal app Bluetooth access and restart it)", type(e).__name__, e,
            )
            return None

    async def _read_device_info(self, client: BleakClient, device) -> DeviceInfo:
        codec_raw = await client.read_gatt_char(protocol.CODEC_CHAR)
        codec_id = codec_raw[0] if codec_raw else -1
        firmware = await self._read_optional_str(client, protocol.FIRMWARE_REV_CHAR)
        hardware = await self._read_optional_str(client, protocol.HARDWARE_REV_CHAR)
        return DeviceInfo(
            name=device.name or "?",
            address=str(device.address),
            codec_id=codec_id,
            codec_name=protocol.codec_name(codec_id),
            firmware_revision=firmware,
            hardware_revision=hardware,
            rssi=getattr(self, "_last_rssi", None),
        )

    @staticmethod
    async def _read_optional_str(client: BleakClient, char: str) -> str | None:
        try:
            raw = await client.read_gatt_char(char)
            return raw.decode("utf-8", "replace").strip("\x00").strip() or None
        except Exception:
            return None

    async def _subscribe_with_priming(self, client, on_notify, frames, disconnected) -> bool:
        """FR-1 cold-start workaround: prime-read the audio char, subscribe, and verify
        packets actually flow; retry the cycle if they do not."""
        for attempt in range(1, self._prime_attempts + 1):
            try:
                await client.read_gatt_char(protocol.AUDIO_CHAR)  # priming read
            except Exception:
                pass
            try:
                await client.start_notify(protocol.AUDIO_CHAR, on_notify)
            except Exception as e:
                log.warning("start_notify failed (attempt %d): %s", attempt, e)
                await asyncio.sleep(0.5)
                continue

            deadline = time.monotonic() + self._first_frame_timeout
            while time.monotonic() < deadline:
                if not frames.empty():
                    log.info("audio streaming (attempt %d)", attempt)
                    return True
                if disconnected.is_set() or self._stopped.is_set():
                    return False
                await asyncio.sleep(0.25)

            log.info("no audio after %.1fs (attempt %d/%d); re-priming",
                     self._first_frame_timeout, attempt, self._prime_attempts)
            try:
                await client.stop_notify(protocol.AUDIO_CHAR)
            except Exception:
                pass
        return False

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stopped.wait(), timeout=seconds)
        except TimeoutError:
            pass
