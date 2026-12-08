"""Device claim flow: bind ONE physical Omi to this installation (task 22, FR-7).

WHY A CLAIM EXISTS AT ALL. Discovery by service UUID or name hint is fine when there is
one wearable in the room, and wrong the moment there are two: a colleague's Omi
advertising the same service is indistinguishable, and an unclaimed daemon would happily
connect to it, drain its flash (destructively, since ``CMD_READ`` deletes the on-device
copy) and publish someone else's conversations into this vault. The claim is what makes
"my device" a fact the software holds rather than a coincidence of who is nearest.

WHAT IS PERSISTED, AND WHAT IS NOT. The claim stores the per-OS device identifier and the
advertised name in ``meta``. On macOS that identifier is CoreBluetooth's machine-local
UUID, NOT a MAC address: it is stable for this Mac and meaningless anywhere else, which is
exactly why it is stored as STATE (``meta``) rather than in config that might be synced or
copied to another machine. Nothing else about the device is retained, and the identifier
never leaves the local store.

CONFIRMATION IS PHYSICAL, BY DESIGN. Ranking candidates by RSSI is a hint, not proof --
signal strength through a pocket or a laptop lid is not reliable enough to bind a device
on. So the flow buzzes the candidate and waits for a SINGLE TAP on that device: the person
holding it confirms it. A tap cannot be produced by proximity, so the worst case of a bad
ranking is that the user taps nothing, the candidate is skipped, and the next one is
offered.

SINGLE BLE CENTRAL. Claiming connects, so it must not run while the supervisor holds the
link. The ``claim`` argv role takes the SUPERVISOR single-instance lock for exactly that
reason, and refuses with a plain message if the daemon is running rather than fighting it
for the radio.
"""
from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional

from . import protocol
from ._log import get
from .adapter import (
    DEFAULT_ADAPTER_ID,
    M_CLAIMED_ADAPTER,
    get_adapter,
    match_adapter,
    read_claimed_adapter,
)
from .device_control import BUTTON_CHAR, ButtonClassifier, HapticWriter, Tap

log = get("capture.claim")

# meta keys. `device.claimed_address` is what supervisor.build_device_side reads to
# filter discovery, so the name of this key is a contract with the daemon.
M_CLAIMED_ADDRESS = "device.claimed_address"
M_CLAIMED_NAME = "device.claimed_name"
M_CLAIMED_AT = "device.claimed_at"

# How long to wait for the confirming tap on one candidate before offering the next.
# Long enough to take the device out of a pocket, short enough that a wrong candidate
# does not stall the flow.
DEFAULT_CONFIRM_TIMEOUT_S = 30.0
DEFAULT_SCAN_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class Candidate:
    """One advertising wearable candidate."""

    address: str
    name: str
    rssi: Optional[int]
    device: Any = field(default=None, repr=False, compare=False)
    adapter_id: str = DEFAULT_ADAPTER_ID

    @property
    def sort_key(self):
        # Strongest signal first; a device advertising no RSSI sorts last rather than
        # first, because "unknown" must never outrank a measured reading.
        return (0 if self.rssi is None else 1, self.rssi if self.rssi is not None else 0)


class ClaimAborted(RuntimeError):
    """No device was claimed: nothing was found, or the user confirmed nothing."""


def is_omi(name: Optional[str], service_uuids, name_hints=("omi", "friend")) -> bool:
    """The same match rule the adapter uses while unclaimed, in one place."""
    uuids = [str(u).lower() for u in (service_uuids or [])]
    lowered = (name or "").lower()
    return protocol.SERVICE_UUID in uuids or any(h in lowered for h in name_hints)


async def scan_candidates(
    scanner: Optional[Callable[..., Any]] = None,
    *,
    timeout: float = DEFAULT_SCAN_TIMEOUT_S,
    name_hints=("omi", "friend"),
) -> List[Candidate]:
    """Every Omi-looking device in range, strongest signal first.

    Unlike the adapter's discovery this returns ALL matches rather than the first: the
    whole point of the claim is to disambiguate between them.
    """
    if scanner is None:
        from bleak import BleakScanner  # local import: no bleak at module import time

        discovered = await BleakScanner.discover(timeout=timeout, return_adv=True)
        items = list(discovered.values())
    else:
        items = await scanner(timeout=timeout)

    candidates = []
    for device, adv in items:
        name = getattr(device, "name", None) or getattr(adv, "local_name", None) or ""
        service_uuids = getattr(adv, "service_uuids", None) or []
        adapter = match_adapter(name, service_uuids)
        if adapter is None and not is_omi(name, service_uuids, name_hints):
            continue
        candidates.append(
            Candidate(
                address=str(getattr(device, "address", "")),
                name=name or "?",
                rssi=getattr(adv, "rssi", None),
                device=device,
                adapter_id=adapter.adapter_id if adapter is not None else DEFAULT_ADAPTER_ID,
            )
        )
    candidates.sort(key=lambda c: c.sort_key, reverse=True)
    log.info("claim scan found %d candidate(s)", len(candidates))
    return candidates


def _candidate_confirm_mode(candidate: Optional[Candidate], link: Any) -> str:
    """Resolve the confirmation mode declared by the candidate's adapter."""
    if candidate is None:
        return "button"
    adapter = get_adapter(candidate.adapter_id)
    info = getattr(link, "device_info", None)

    class _CandInfo:
        model_number = getattr(info, "model_number", None) if info is not None else None
        firmware_revision = getattr(info, "firmware_revision", None) if info is not None else None
        hardware_revision = getattr(info, "hardware_revision", None) if info is not None else None
        name = (getattr(info, "name", None) if info is not None else None) or candidate.name

    return adapter.capabilities_for(_CandInfo()).confirm_mode


async def confirm_candidate(
    link,
    *,
    haptics: Optional[HapticWriter] = None,
    classifier: Optional[ButtonClassifier] = None,
    timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S,
    now_fn: Callable[[], float] = time.monotonic,
    on_state: Optional[Callable[[dict], None]] = None,
    explicit_confirm: Optional[Callable[[float], Any]] = None,
    allow_explicit_confirm: bool = False,
    arm_explicit_confirm: Optional[Callable[[], str]] = None,
    clear_explicit_confirm: Optional[Callable[[], None]] = None,
) -> bool:
    """Buzz ``link``'s device and wait for a confirming SINGLE tap.

    Returns True on a single tap within the timeout, False on a timeout or a double tap
    (a double is read as "not this one", so a user can move the flow along deliberately
    rather than having to wait out the timeout).

    A DOUBLE TAP IS A DECLINE, NOT A CONFIRM. The two gestures are distinguished by the
    firmware itself, so treating any tap as confirmation would make it impossible to say
    no with the device in your hand.
    """
    haptics = haptics if haptics is not None else HapticWriter(getattr(link, "client", None))
    classifier = classifier if classifier is not None else ButtonClassifier()
    confirmed: asyncio.Future = asyncio.get_running_loop().create_future()

    def _on_button(_char: str, data: bytes) -> None:
        if confirmed.done():
            return
        try:
            tap = classifier.feed(bytes(data), now_fn())
        except Exception as e:  # noqa: BLE001 - a garbled payload is not a decision
            log.warning("claim button classify raised: %s: %s", type(e).__name__, e)
            return
        if tap is Tap.SINGLE:
            confirmed.set_result(True)
        elif tap is Tap.DOUBLE:
            confirmed.set_result(False)

    if allow_explicit_confirm:
        if explicit_confirm is None:
            log.error("claim requires explicit UI confirmation, but no confirmer was provided")
            return False
        log.info("claim adapter uses explicit_pick; requesting explicit UI confirmation directly")
        # Arm BEFORE emitting confirming_ui so an immediate UI click is never dropped
        # and carries a unique per-candidate confirm_token.
        token = arm_explicit_confirm() if arm_explicit_confirm is not None else None
        try:
            if on_state is not None:
                payload = {
                    "phase": "confirming_ui",
                    "confirm_mode": "explicit_pick",
                    "timeout_s": timeout_s,
                }
                if token:
                    payload["confirm_token"] = token
                try:
                    on_state(payload)
                except Exception as exc:  # noqa: BLE001
                    log.warning("claim UI-confirm state callback failed: %s: %s",
                                type(exc).__name__, exc)
            if asyncio.iscoroutinefunction(explicit_confirm):
                return bool(await explicit_confirm(timeout_s))
            res = await asyncio.to_thread(explicit_confirm, timeout_s)
            if asyncio.iscoroutine(res):
                return bool(await res)
            return bool(res)
        finally:
            if clear_explicit_confirm is not None:
                clear_explicit_confirm()

    try:
        await link.start_notify(BUTTON_CHAR, _on_button)
    except Exception as e:  # noqa: BLE001 - button-confirmed devices require BUTTON_CHAR
        log.error("claim cannot read button events from this device: %s: %s",
                  type(e).__name__, e)
        return False

    try:
        await haptics.capture_started()  # the "is it this one?" buzz
    except Exception as e:  # noqa: BLE001 - a silent device can still be tapped
        log.warning("claim buzz failed (the device may still be tapped): %s: %s",
                    type(e).__name__, e)

    # The instruction is ready only after the button subscription exists and the prompt
    # buzz has been attempted; announcing it earlier invites an unobservable tap.
    if on_state is not None:
        try:
            on_state({"phase": "confirming", "timeout_s": timeout_s})
        except Exception as exc:  # noqa: BLE001 - UI progress must not affect BLE cleanup
            log.warning("claim confirmation state callback failed: %s: %s",
                        type(exc).__name__, exc)

    try:
        return await asyncio.wait_for(confirmed, timeout=timeout_s)
    except (asyncio.TimeoutError, TimeoutError):
        log.info("no confirming tap within %.0fs", timeout_s)
        return False
    finally:
        try:
            await link.stop_notify(BUTTON_CHAR)
        except Exception:  # noqa: BLE001 - the link is about to be dropped anyway
            pass


def _build_link(link_factory: Callable[..., Any], address: str, adapter_id: str) -> Any:
    """Pass ``adapter_id`` only to factories declaring it (or ``**kwargs``/2 required positional args)."""
    try:
        sig = inspect.signature(link_factory)
        params = list(sig.parameters.values())
    except (TypeError, ValueError):
        return link_factory(address)
    if any(p.name == "adapter_id" for p in params) or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return link_factory(address, adapter_id=adapter_id)
    req_pos = sum(
        1
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and p.default is inspect.Parameter.empty
    )
    if req_pos >= 2:
        return link_factory(address, adapter_id)
    return link_factory(address)


async def claim_device(
    conn,
    link_factory: Callable[..., Any],
    *,
    scanner: Optional[Callable[..., Any]] = None,
    scan_timeout_s: float = DEFAULT_SCAN_TIMEOUT_S,
    confirm_timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S,
    haptics: Optional[HapticWriter] = None,
    on_progress: Optional[Callable[[str], None]] = None,
    on_state: Optional[Callable[[dict], None]] = None,
    explicit_confirm: Optional[Callable[[float], Any]] = None,
    arm_explicit_confirm: Optional[Callable[[], str]] = None,
    clear_explicit_confirm: Optional[Callable[[], None]] = None,
) -> Candidate:
    """Scan, offer each candidate for physical confirmation, persist the confirmed one.

    Candidates are offered strongest-signal-first, which is a convenience ordering only:
    every one of them still has to be confirmed by a tap, so a mis-ranked list costs the
    user one extra buzz rather than binding the wrong device.

    Raises ``ClaimAborted`` when nothing was found or nothing was confirmed. The store is
    written ONLY on a confirmed tap, so an aborted claim leaves any previous claim intact
    -- re-claiming and failing must not strand the user with no device at all.
    """
    say = on_progress or (lambda _m: None)

    def state(payload: dict) -> None:
        if on_state is None:
            return
        try:
            on_state(payload)
        except Exception as exc:  # noqa: BLE001 - UI progress must not break claiming
            log.warning("claim state callback failed: %s: %s", type(exc).__name__, exc)

    state({"phase": "scanning"})
    candidates = await scan_candidates(scanner, timeout=scan_timeout_s)
    if not candidates:
        state({"phase": "failed", "reason": "not_found"})
        raise ClaimAborted(
            "no Omi found in range. Wake the device, take it off the phone app "
            "(it accepts one connection at a time), and try again"
        )

    for index, candidate in enumerate(candidates, start=1):
        short_id = candidate.address[-6:] if len(candidate.address) >= 6 else candidate.address
        context = {
            "candidate_name": candidate.name,
            "candidate_address": candidate.address,
            "candidate_short_id": short_id,
            "adapter_id": candidate.adapter_id,
            "index": index,
            "total": len(candidates),
        }
        state({"phase": "connecting", **context})
        say(f"[{index}/{len(candidates)}] {candidate.name} ({short_id}) "
            f"({candidate.rssi if candidate.rssi is not None else '?'} dBm): "
            f"buzzing; tap ONCE to confirm, twice to skip")
        link = _build_link(link_factory, candidate.address, candidate.adapter_id)
        if candidate.device is not None and hasattr(link, "use_discovered"):
            link.use_discovered(candidate.device, rssi=candidate.rssi)
        try:
            if not await link.connect():
                say("  could not connect to that one; moving on")
                state({"phase": "not_confirmed", **context, "reason": "connection_failed"})
                continue
            allow_ui = _candidate_confirm_mode(candidate, link) == "explicit_pick"
            if await confirm_candidate(
                link,
                haptics=haptics,
                timeout_s=confirm_timeout_s,
                on_state=lambda payload: state({**context, **payload}),
                explicit_confirm=explicit_confirm,
                allow_explicit_confirm=allow_ui,
                arm_explicit_confirm=arm_explicit_confirm,
                clear_explicit_confirm=clear_explicit_confirm,
            ):
                persist_claim(conn, candidate, device_info=getattr(link, "device_info", None))
                say(f"  claimed {candidate.name}")
                state({"phase": "paired", "candidate_name": candidate.name, "adapter_id": candidate.adapter_id})
                return candidate
            say("  not confirmed; moving on")
            state({"phase": "not_confirmed", **context})
        finally:
            try:
                await link.disconnect()
            except Exception:  # noqa: BLE001 - claim must not fail on a teardown
                pass

    state({"phase": "failed", "reason": "not_confirmed"})
    raise ClaimAborted(
        "no device was confirmed. Nothing has changed; any previously claimed device "
        "is still claimed"
    )


def persist_claim(conn, candidate: Candidate, *, device_info: Any = None) -> None:
    """Record the claim and save the wearable in the multi-pendant registry atomically.

    Writing ``device.claimed_*`` and ``device.paired.*`` in one transaction guarantees
    that ``claimed_address`` and ``claimed_adapter`` can never be left mismatched on
    interruption, while keeping every previously paired wearable intact.
    """
    from contextlib import nullcontext

    from ..commands import has_pending_wearable_command
    from ..db.tx import immediate_transaction
    from .device_address import InvalidAddress
    from .pendant_registry import remember_paired

    adapter_id = candidate.adapter_id or DEFAULT_ADAPTER_ID
    tx = nullcontext() if getattr(conn, "in_transaction", False) else immediate_transaction(conn)
    with tx:
        prev = read_claim(conn)
        if prev is None or prev.address != candidate.address:
            if has_pending_wearable_command(conn):
                raise ClaimAborted("wait for pending wearable command to finish before switching wearables")
        if prev is not None and prev.address != candidate.address:
            try:
                remember_paired(conn, address=prev.address, name=prev.name, adapter_id=prev.adapter_id)
            except InvalidAddress:
                log.debug("skipping multi-pendant registry save for non-canonical address %r", prev.address)
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [
                (M_CLAIMED_ADDRESS, candidate.address),
                (M_CLAIMED_NAME, candidate.name),
                (M_CLAIMED_AT, str(int(time.time()))),
                (M_CLAIMED_ADAPTER, adapter_id),
            ],
        )
        try:
            remember_paired(
                conn,
                address=candidate.address,
                name=candidate.name,
                adapter_id=adapter_id,
                model_number=getattr(device_info, "model_number", None),
                firmware_revision=getattr(device_info, "firmware_revision", None),
            )
        except InvalidAddress:
            log.debug("skipping multi-pendant registry save for non-canonical address %r", candidate.address)
    log.info("claimed device %s (%s, adapter=%s)", candidate.name, candidate.address, adapter_id)


def read_claim(conn) -> Optional[Candidate]:
    """The currently claimed device, or None. RSSI is not persisted (it is a property of
    a moment, not of the device), so it reads back as None."""
    rows = dict(
        conn.execute(
            "SELECT key, value FROM meta WHERE key IN (?, ?, ?)",
            (M_CLAIMED_ADDRESS, M_CLAIMED_NAME, M_CLAIMED_ADAPTER),
        ).fetchall()
    )
    address = rows.get(M_CLAIMED_ADDRESS)
    if not address:
        return None
    raw_adapter = (rows.get(M_CLAIMED_ADAPTER) or "").strip() or DEFAULT_ADAPTER_ID
    return Candidate(
        address=address,
        name=rows.get(M_CLAIMED_NAME) or "?",
        rssi=None,
        adapter_id=get_adapter(raw_adapter).adapter_id,
    )


def clear_claim(conn) -> bool:
    """Forget the claimed device. Returns whether there was one.

    Deliberately does NOT touch drained audio, sessions or transcripts: releasing a
    device is a pairing decision, never a data decision.
    """
    had = read_claim(conn) is not None
    conn.execute(
        "DELETE FROM meta WHERE key IN (?, ?, ?, ?)",
        (M_CLAIMED_ADDRESS, M_CLAIMED_NAME, M_CLAIMED_AT, M_CLAIMED_ADAPTER),
    )
    return had
