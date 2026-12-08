"""StorageSync: LIST / READ / STOP against the Omi CV1 storage service (FR-2, FR-6, RD-6).

Ported from V1 omi_scribe.device_sync.storage_sync. Two incident-class latent bugs that
defeat FR-56 non-starvability are fixed here (a DEVIATION from the verbatim V1 port, authorized
for the drain-hardening work):

  1. ZERO-NOTIFICATION HANG (Fix 2). Both a LIST and a READ could hang FOREVER if the command
     write succeeded but no notification ever arrived: ``_list_once`` awaited ``got.wait()`` with
     no deadline, and ``pull_file``'s stall check keyed off ``state['last']`` which the FIRST
     callback sets -- so with zero callbacks the stall never fired. While a drain hangs the
     orchestrator stays ``_draining`` and every vitals-triggered drain is suppressed, a direct
     non-starvability violation. Both paths now arm an ABSOLUTE response deadline at command
     ISSUE (before the first notification) and raise the typed retryable ``PullStalledError`` on
     expiry (STOP best-effort, unsubscribe).

  2. FIRMWARE-ERROR-AS-EMPTY-PULL (Fix 3). A non-OK terminal status (FILE_NOT_FOUND,
     INDEX_OUT_OF_RANGE, ...) was only LOGGED; the short-read guard then tolerates up to 4095
     missing bytes, so a status-only error on a SHORT recording returned a ZERO-frame PullResult
     that the drain published and dedup-marked -- the audio lost forever. A non-OK terminal
     status, a stream that never saw EOF, or a nonzero-listed file that yields no frames is now
     a FAILED pull (staging preserved, timestamp left RETRYABLE) BEFORE any size-slack tolerance.

  3. LIST-ERROR-AS-EMPTY-LISTING (re-gate fix). A non-OK LIST status (STATUS_LIST_ERROR 0xff, or
     any other bare non-OK status byte) was converted into an EMPTY SUCCESSFUL listing. The drain's
     closure-confirmation then read the pulled file's absence from that empty list as "closed and
     deleted", published the partial snapshot of a STILL-ACTIVE file and dedup-keyed it -- reopening
     the device-fill incident through the confirmation path. ``list_files`` now RAISES the typed
     retryable ``ListError`` on EVERY non-OK LIST status; ONLY STATUS_OK with zero entries is an
     AUTHORITATIVE empty listing.

  4. UNBOUNDED CLEANUP HANG (re-gate fix). The response deadline (bug 1) aborts a silent READ/LIST,
     but the cleanup that follows -- the CMD_STOP write and the ``stop_notify`` unsubscribe -- was
     itself awaited with NO timeout, and so was the command WRITE that arms the deadline. A hung
     GATT op in any of those still pinned the drain in _draining forever, the exact non-starvability
     violation the deadline exists to prevent. EVERY individual BLE op (command write, STOP,
     unsubscribe) is now bounded by an explicit per-op timeout; cleanup is best-effort and can never
     delay surfacing ``PullStalledError``.

  5. LIST REPLY SHAPE AND SETTLING (two-device lane). A multi-byte LIST reply is accepted only
     when it is exactly one 3.0.19 list, and it is judged once, after it has gone quiet: the
     31-byte INFO reply of firmware 3.0.20 and later starts with a complete two-file list when
     it arrives as 17 bytes then 14. See ``_list_once`` and ``_refuse_unrecognised_list``.
     Every fragment is kept until then; the settled reply of exactly two bytes is the ring
     era's acknowledgement, a two-byte fragment of a longer reply is not (M2DRG1C-02).

  6. EMPTY PENDANT (design rulings D52 and D58). ``delete_index_zero`` is the one place the
     DELETE bytes are built: index 0 only, through the firmware gate and ``_command`` like
     every storage command, and only while the person's confirmation of that run is live
     and names the device this sync is bound to. The run subscribes the command
     characteristic for itself (``subscribe_replies``). The drain never sends DELETE.

  7. ONE STATUS READ AT A TIME. Several readers share one link (standby's vitals poll, the
     orchestrator's cap-health and vitals-cycle reads, an Empty pendant run), each with
     its own ``StorageSync``. ``read_status`` holds one lock per client, so no two reads of
     the status characteristic are out together, whichever instance asks.

Everything else (protocol, framing, crash-safety, era detection) is unchanged from the
device-tested V1 read path.

Promoted from spike/stage3_storage_probe.py, which is proven device-tested logic. The
sync operates on an ALREADY-CONNECTED client (a BleakClient or any duck-type exposing
write_gatt_char / start_notify / stop_notify / read_gatt_char) and NEVER scans, connects,
or disconnects; connection lifecycle is the caller's concern.

Crash-safety (RD-6): a completed READ auto-deletes the file on the device, so the only
durable copy during a pull is the staging file. Each 440B block is raw-appended to
`<staging_dir>/pull-<device_id>-<file_ts>.blocks` and flushed to disk the instant it arrives, before
EOF. On EOF the staging file is parsed with the per-block-reset framing (FR-2), which is
the fix that took frame loss from ~47% to ~0.1%.

The firmware gate (Hub plan rules R1 and R5) is enforced HERE, at the command boundary. A
StorageSync is built with the identity its client was validated for, and ``_command`` is the
only place a byte is written to the command characteristic: it refuses, before the client is
touched, unless ``firmware_gate.storage_refusal`` passes that identity. A StorageSync built
without an identity can read the status characteristic and nothing else. A command added
later is gated by going through ``_command``; there is no second writer to forget.

Era detection (FR-6): the first ack's byte-length decides the firmware era. A bare 1-byte
status ack is the multi-file era we support; a 2-byte typed ack is the older ring-buffer
era whose framing differs, and we refuse to parse it (ProtocolEraError). The era is never
derived from the DIS version string.
"""

import asyncio
import os
import struct
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .._log import get
from ..device_address import same_address
from . import protocol as p
from .firmware_gate import storage_refusal
from .manifest import makedirs_durable

log = get("device_sync.storage")

ERA_MULTI_FILE = "multi-file"

# Short-read guard (RD-6). The LIST-reported file size and the summed 440B block payloads
# are NOT byte-exact: the spike (stage3_storage_probe.py:259) prints the pull as healthy while
# abs(streamed_bytes - listed_size) < 4096, i.e. it tolerates up to ~4 KB of slack (final-block
# zero padding plus the firmware's own size accounting). We mirror that demonstrated tolerance:
# a pull is INCOMPLETE only when it lands >= 4096 B short of the listed size — well beyond the
# legitimate slack, and the signature of a STOP/transport truncation we must never publish.
SIZE_SLACK_BYTES = 4096

# STRICT single-frame tolerance for the crash-recovery INTENT path (durability re-gate). A normal
# pull_file completion is trusted because it saw the EOF marker; a reconcile INTENT has NO EOF
# proof -- it is whatever bytes had landed when a crash hit -- so it must NOT be promoted using the
# whole-block SIZE_SLACK_BYTES transport slack (that would let reconcile finalize + publish a file
# up to 4095 B short as if complete). The block-reset framing encodes a frame as [len:u8][<=255 B],
# so one frame occupies at most 256 B; an intent staging file more than a SINGLE frame short of the
# device-listed size is a truncation, LEFT invalid for a human, never published as complete. On a
# COMPLETE pull the staged 440 B blocks are >= the listed byte count (padding only adds), so this
# strict bound never false-rejects a genuinely finished intent.
FRAME_SIZE_SLACK_BYTES = 256

# Absolute response deadlines (Fix 2, the non-starvability guard). Armed at command ISSUE, before
# any notification: a command whose write succeeds but that NEVER notifies must not hang the drain
# forever (which would pin the orchestrator in _draining and suppress every vitals-triggered
# drain). These bound only the pathological zero-notification case; a healthy LIST/READ notifies
# within a fraction of a second, and once data flows the per-notify stall timeout takes over.
LIST_RESPONSE_DEADLINE_S = 15.0
READ_FIRST_NOTIFY_DEADLINE_S = 15.0

# How long a READ waits after its ack for the first data notify (ruling C18, 2026-10-14). Longer
# than the firmware's own 15 s wait on a busy SD worker (sd_card.c:1892 in 3.0.19), so a READ
# sent during the start-up scan is answered STORAGE_NOT_READY (and the drain waits) before the
# app calls it a stall and holds the file back for the connection. Once data has begun, the
# wait between notifies is ``pull_file``'s ``stall_timeout_s``.
READ_FIRST_DATA_TIMEOUT_S = 20.0

# Per-op BLE deadline (Fix 4, the cleanup-hang guard). The response deadlines above abort a silent
# READ/LIST, but the ops around them -- the command WRITE that arms the deadline, and the CMD_STOP +
# stop_notify CLEANUP that follows a stall -- were unbounded, so a hung GATT call could still pin the
# drain in _draining forever. This bounds EVERY individual BLE op: the command write times out INTO
# the stall path, and each cleanup op is best-effort (timeout swallowed) so it can never delay
# surfacing PullStalledError. Injectable so tests can drive a hung STOP/unsubscribe with a tiny bound.
BLE_OP_TIMEOUT_S = 5.0

# The firmware caps one LIST reply at min(50, (MTU - 4) // 8) entries, so a first byte above
# 50 cannot be a 3.0.19 list (Hub plan rule R1).
MAX_LIST_ENTRIES = 50

# A LIST reply is read only after it has gone quiet (M2DADV-1). The 31-byte INFO reply of
# firmware 3.0.20 and later can arrive as 17 bytes then 14, and its first 17 bytes are exactly
# a two-file list, so "the declared length has arrived" does not mean the reply is over. The
# reply is copied once no notification has come for LIST_QUIET_S; the wait is bounded by
# LIST_SETTLE_CAP_S so a pendant that never goes quiet cannot pin the drain (its reply then
# carries extra bytes and is refused). Injectable so tests need not wait.
LIST_QUIET_S = 0.25
LIST_SETTLE_CAP_S = 2.0


# One status-read lock per client (rule 7), for the event loop it was made on.
_STATUS_LOCKS: "weakref.WeakKeyDictionary[Any, tuple]" = weakref.WeakKeyDictionary()
_STATUS_LOCKS_BY_ID: dict = {}   # for a client that cannot be weakly referenced (test stand-ins)


def _status_lock(client) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    try:
        held, store, key = _STATUS_LOCKS.get(client), _STATUS_LOCKS, client
    except TypeError:
        held, store, key = _STATUS_LOCKS_BY_ID.get(id(client)), _STATUS_LOCKS_BY_ID, id(client)
    if held is None or held[0]() is not loop:
        held = (weakref.ref(loop), asyncio.Lock())
        store[key] = held
    return held[1]


@dataclass(frozen=True)
class FileEntry:
    index: int
    file_ts: int  # device epoch seconds (u32 BE in the LIST reply)
    size: int     # bytes (u32 BE)


@dataclass
class PullStats:
    frames_ok: int
    frames_bad: int
    bytes_received: int
    seconds: float
    kbps: float  # block-payload throughput in KB/s (matches the spike's KB/s figure)


@dataclass
class PullResult:
    file_ts: int
    frames: list[bytes]   # recovered Opus frames, in order
    stats: PullStats
    staging_path: Path    # raw block bytes appended DURING the pull (crash-safe copy)


class ProtocolEraError(RuntimeError):
    """Ack shape is not the multi-file era (e.g. a 2-byte typed ack); refuse to sync (FR-6)."""


class ListShapeRefused(ProtocolEraError):
    """A multi-byte LIST reply that is not a 3.0.19 file list; refused, never parsed.

    Its own type so the orchestrator can report it under its own error code: the app
    shows the same "Import refused" text as for a firmware-gate refusal.
    """


class StorageRefusedError(RuntimeError):
    """The firmware gate refuses storage commands for this link; nothing was written.

    Raised before the client is touched, for a pendant that is not exactly 3.0.19 on
    ``Omi CV 1``, for one whose identity was never read, and for a link that is no longer
    the live one. The message is the gate's reason, written for a log line.
    """


class StorageNotReadyError(RuntimeError):
    """STORAGE_NOT_READY persisted past bounded retries (boot lfs_fs_gc); caller backs off (CON-3)."""


class PullStalledError(RuntimeError):
    """A READ went silent past its stall wait (see pull_file); STOP sent, file kept on device."""


class ListError(RuntimeError):
    """A LIST reply carried a non-OK terminal status (0xff STATUS_LIST_ERROR, or any other bare
    non-OK status byte). RETRYABLE, and CRUCIALLY NOT an empty listing.

    The device could not produce an authoritative file list, so a caller must NEVER read the
    ABSENCE of a file from this as "the file was deleted" -- doing so lets the drain's closure
    confirmation publish + dedup-mark a still-ACTIVE file from a partial snapshot (the 2026-07-14
    device-fill incident). ONLY STATUS_OK with zero entries is an AUTHORITATIVE empty listing;
    every other non-OK LIST status raises this instead, leaving the file_ts retryable.
    """


def _refuse_if_stranded(staging_path: Path, file_ts: int) -> None:
    """Raise if a STRANDED marker already claims ``staging_path`` (FR-60 obligation 4).

    Imported lazily to keep this module's import graph free of the manifest module, which
    is how the rest of the file already treats its sidecars: StorageSync writes staging and
    the CALLER writes markers. This one read is the exception, and it is a read.
    """
    from .manifest import STRANDED, marker_path_for, read_pending_marker

    marker = marker_path_for(staging_path)
    if not marker.exists():
        return
    try:
        state = read_pending_marker(marker).state
    except (OSError, ValueError, KeyError) as exc:
        # FAIL CLOSED. [Corrected 2026-08-31, 4th Codex round. This returned, on the
        # reasoning that refusing on a parse failure would let one corrupt sidecar block a
        # healthy drain forever. That traded DATA for LIVENESS two lines before a
        # truncating open, which is the wrong direction at the point of destruction:
        # reconcile deliberately LEAVES an unreadable marker for a human, so the staging
        # file beside it may be exactly the evidence that human needs, and the next drain
        # would erase it before they ever saw it. A stalled drain is visible and
        # recoverable; the bytes are not.]
        raise StrandedStagingRefused(
            f"refusing to re-pull file_ts {file_ts}: {marker.name} cannot be read "
            f"({type(exc).__name__}), so {staging_path.name} cannot be proven safe to "
            "truncate"
        ) from exc
    if state == STRANDED:
        raise StrandedStagingRefused(
            f"refusing to re-pull file_ts {file_ts}: {staging_path.name} holds a STRANDED "
            "pull whose bytes are the only surviving copy"
        )


class StrandedStagingRefused(RuntimeError):
    """A pull would have truncated a STRANDED pull's staging file (FR-60 obligation 4).

    Staging is named deterministically on ``file_ts`` and opened truncating, and the CV1's
    clock is software-only and rewinds on every reboot (lesson L16), so file_ts values DO
    repeat across power cycles. Without this guard, a device re-listing a stranded file_ts
    would have the drain overwrite the only surviving copy of that recording and replace
    its terminal marker with a fresh intent.

    Raised at the point of destruction rather than only filtered upstream, so no caller can
    reach the truncating open by another route. The drain also skips these file_ts before
    it gets here; that filter is the ordinary path and this is the backstop that makes the
    filter's absence a loud failure instead of a silent loss.
    """


class PullIncompleteError(RuntimeError):
    """A READ ended (EOF or error status) materially short of the LIST size (RD-6 short-read).

    Guards the silent-data-loss hole where firmware answers CMD_STOP with EOF, or the transport
    truncates: pull_file would otherwise return PARTIAL frames as a normal completion and drain
    would publish a truncated session AND dedup-mark the file_ts, skipping the STOP-preserved
    full file forever. On this error the staging file is KEPT (the only copy if the partial read
    still deleted on-device) and the caller must NOT publish or dedup-mark the file_ts.
    """

    def __init__(self, file_ts: int, bytes_received: int, expected: int):
        self.file_ts = file_ts
        self.bytes_received = bytes_received
        self.expected = expected
        super().__init__(
            f"pull of file {file_ts} ended {expected - bytes_received} B short "
            f"({bytes_received}/{expected} bytes); staging kept, not published"
        )


class ReadNotReadyError(PullIncompleteError):
    """A READ was answered STORAGE_NOT_READY (9): the pendant's SD worker is busy, not the file.

    The firmware sends it when the worker has not answered a read within 15 s, or while an
    earlier read still waits on it (sd_card.c:1859-1903, storage.c:221-228, 550-555, 696-704);
    the everyday cause is the start-up scan of the whole card after a power-on (10 to 50+ s with
    100 to 200 MB, by the firmware's own comment, sd_card.c:1241-1260). As a
    PullIncompleteError it keeps the staging file and the file_ts retryable wherever it is
    caught; the drain catches it first to wait before the next READ instead of retrying at once.
    """


class StorageSync:
    """Drive the Omi CV1 storage service over an already-connected client.

    The retry/backoff knobs are injectable so tests can drive NOT_READY paths with
    ~0 waits; their defaults mirror the spike (6 attempts, 10s * attempt backoff).
    """

    def __init__(
        self,
        client,
        staging_dir: Path,
        *,
        identity: Callable[[], Any] | None = None,
        on_progress=None,
        list_retries: int = 6,
        not_ready_backoff_s: float = 10.0,
        poll_interval_s: float = 2.0,
        list_response_deadline_s: float = LIST_RESPONSE_DEADLINE_S,
        ble_op_timeout_s: float = BLE_OP_TIMEOUT_S,
        list_quiet_s: float = LIST_QUIET_S,
        list_settle_cap_s: float = LIST_SETTLE_CAP_S,
    ):
        self._client = client
        # Returns the identity ``client`` was validated for (a ``DeviceInfo``), or None once
        # that no longer holds. Asked before every command, so the answer is never stale.
        self._identity = identity
        self._staging_dir = Path(staging_dir)
        self._on_progress = on_progress
        self._list_retries = list_retries
        self._not_ready_backoff_s = not_ready_backoff_s
        self._poll_interval_s = poll_interval_s
        # Absolute deadline for a single LIST reply (Fix 2 zero-notification guard). Injectable so
        # tests can drive the never-notifies path with a tiny deadline.
        self._list_response_deadline_s = list_response_deadline_s
        # Per-op BLE timeout (Fix 4 cleanup-hang guard). Bounds the command write and the
        # best-effort STOP/unsubscribe cleanup so a hung GATT op never delays PullStalledError.
        self._ble_op_timeout_s = ble_op_timeout_s
        self._list_quiet_s = list_quiet_s
        self._list_settle_cap_s = list_settle_cap_s
        self._era: str | None = None
        self._last_accepted_list: tuple[int, int] | None = None
        self._read_out: dict | None = None   # the READ written and still waiting, if any

    @property
    def staging_dir(self) -> Path:
        """Where this sync stages pulled blocks. Read-only: the drain enumerates it to
        learn which file_ts are already held as STRANDED and must not be re-pulled."""
        return self._staging_dir

    @property
    def era(self) -> str | None:
        """None until the first ack; then ERA_MULTI_FILE (ring-era pulls raise instead)."""
        return self._era

    # -- the command boundary -------------------------------------------------

    def _check_gate(self):
        """The identity storage commands may go to; ``StorageRefusedError`` if none may."""
        device = self._identity() if self._identity is not None else None
        if device is None:
            raise StorageRefusedError(
                "no validated device identity for this link; no storage command is sent")
        refusal = storage_refusal(device)
        if refusal is not None:
            raise StorageRefusedError(refusal)
        return device

    async def _command(self, payload: bytes) -> None:
        """Write one storage command. The ONLY writer to the command characteristic."""
        self._check_gate()
        await self._client.write_gatt_char(p.CMD_CHAR, payload, response=True)

    # -- bounded cleanup ------------------------------------------------------

    async def _cleanup_op(self, coro, what: str) -> None:
        """Await one best-effort cleanup BLE op under a hard per-op timeout (Fix 4).

        Cleanup after a stall (CMD_STOP, unsubscribe) must NEVER delay surfacing PullStalledError:
        a hung STOP or stop_notify would otherwise keep the drain pinned in _draining forever --
        exactly the non-starvability violation the response deadline exists to prevent. So every
        cleanup op is bounded by ``_ble_op_timeout_s`` and its timeout/error is swallowed at debug;
        the pull still fails RETRYABLE.
        """
        try:
            await asyncio.wait_for(coro, timeout=self._ble_op_timeout_s)
        except asyncio.TimeoutError:
            log.debug("%s did not return within %.1fs; abandoning (best-effort)",
                      what, self._ble_op_timeout_s)
        except Exception as e:  # noqa: BLE001 - dead link; cleanup is moot
            log.debug("%s failed: %s: %s", what, type(e).__name__, e)

    # -- status ---------------------------------------------------------------

    async def read_status(self) -> tuple[int, int]:
        """Read STATUS_CHAR: returns (used_bytes, file_count). free/flags are firmware stubs.

        Waits for any status read already out on this client, from any reader (rule 7).
        """
        async with _status_lock(self._client):
            raw = bytes(await self._client.read_gatt_char(p.STATUS_CHAR))
        used, count = struct.unpack_from("<II", raw.ljust(16, b"\x00"))
        return used, count

    # -- empty pendant (rule 6) -------------------------------------------------

    async def subscribe_replies(self, on_reply: Callable[[bytes], None]) -> None:
        """Hand every command-characteristic notification to an Empty pendant run.

        Gated first, so a refused pendant is not touched at all. Bounded like every op.
        """
        self._check_gate()

        def cb(_char, data: bytearray) -> None:
            on_reply(bytes(data))

        await asyncio.wait_for(self._client.start_notify(p.CMD_CHAR, cb),
                               timeout=self._ble_op_timeout_s)

    async def unsubscribe_replies(self) -> None:
        """End the run's subscription. Best-effort and bounded: the link may be gone."""
        await self._cleanup_op(self._client.stop_notify(p.CMD_CHAR), "stop_notify after an empty run")

    async def delete_index_zero(self, confirmation) -> None:
        """Send DELETE index 0 for an Empty pendant run. The only site that builds it.

        Refused (``StorageRefusedError``, nothing written) unless the firmware gate passes
        this sync's identity, ``confirmation`` is live, and it names that identity's
        address. The firmware refreshes its file list after each delete, so index 0 reaches
        every file; there is no index argument to get wrong.
        """
        device = self._check_gate()
        if confirmation is None or not confirmation.live:
            raise StorageRefusedError("no live Empty pendant confirmation; no delete is sent")
        if not same_address(confirmation.address, getattr(device, "address", None)):
            raise StorageRefusedError(
                "the confirmation names another device than this link's; no delete is sent")
        await asyncio.wait_for(self._command(bytes([p.CMD_DELETE, 0])),
                               timeout=self._ble_op_timeout_s)

    # -- list -----------------------------------------------------------------

    async def list_files(self) -> list[FileEntry]:
        """Send CMD_LIST and parse [count:u8] + count*([ts:u32 BE][size:u32 BE]).

        The reply is MTU-capped at min(50, (MTU-4)//8) entries, so the status char may
        report more files total than a single LIST returns. STORAGE_NOT_READY(9) is
        retried a bounded number of times (SD worker busy on a full LittleFS) before
        raising StorageNotReadyError.

        AUTHORITY (Fix 3, re-gate): the ONLY empty listing this returns is an AUTHORITATIVE one --
        a bare STATUS_OK byte (count == 0). Every OTHER bare non-OK status byte (STATUS_LIST_ERROR
        0xff, or any unexpected firmware status) raises the typed retryable ``ListError`` rather
        than being flattened into an empty list. A real (nonzero-count) listing is >= 9 bytes, so a
        single non-OK byte is never a truncated file list. This is load-bearing: the drain reads an
        absent file_ts from the listing as "the device deleted it (closed) -> publish + dedup", so
        an error MUST NOT masquerade as an empty listing.
        """
        for attempt in range(1, self._list_retries + 1):
            buf = await self._list_once()
            self._classify_era(buf)  # sets self._era or raises ProtocolEraError
            if len(buf) == 1 and buf[0] == p.STATUS_STORAGE_NOT_READY:
                if attempt < self._list_retries:
                    wait = self._not_ready_backoff_s * attempt
                    log.info("list attempt %d: STORAGE_NOT_READY; retrying in %.0fs", attempt, wait)
                    await asyncio.sleep(wait)
                continue
            if len(buf) == 1:
                if buf[0] == p.STATUS_OK:
                    self._log_accepted_list(0, len(buf))
                    return []  # AUTHORITATIVE empty listing: STATUS_OK == count 0
                # Any other bare status byte (0xff legacy list error, or an unexpected firmware
                # status) is a non-OK LIST result: RETRYABLE and NOT an empty listing. Raising here
                # stops the drain confirmation from reading it as "file closed and deleted".
                name = p.STATUS_NAMES.get(buf[0], hex(buf[0]))
                log.warning("list: non-OK status %s (0x%02x); raising ListError (not empty)",
                            name, buf[0])
                raise ListError(
                    f"LIST returned non-OK status {name} (0x{buf[0]:02x}); retryable, not empty"
                )
            self._refuse_unrecognised_list(buf)
            self._log_accepted_list(buf[0], len(buf))
            return self._parse_list(buf)
        raise StorageNotReadyError(
            f"STORAGE_NOT_READY after {self._list_retries} attempts (SD worker never ready)"
        )

    async def _list_once(self) -> bytes:
        """Send one CMD_LIST and return its notify reply, copied once after it went quiet.

        The copy is the whole answer: what arrives after it (while the unsubscribe is still
        in flight) is not looked at, and what arrived before the command was written is
        dropped, since it can only answer an earlier LIST (M2DCR-03).
        """
        self._check_gate()  # before the subscribe, so a refused pendant is not touched at all
        buf = bytearray()
        got = asyncio.Event()
        arrivals = [0]
        reply = b""

        def cb(_char, data: bytearray) -> None:
            arrivals[0] += 1
            # Every fragment is kept, and the reply is judged once it has settled
            # (M2DRG1C-02): a list whose last fragment is two bytes long is still a list.
            buf.extend(bytes(data))
            if len(buf) == 1 and buf[0] in (p.STATUS_OK, p.STATUS_STORAGE_NOT_READY, p.STATUS_LIST_ERROR):
                got.set()  # empty list / NOT_READY / legacy error: a bare status byte
            elif len(buf) == 2:
                got.set()  # perhaps the ring era's typed ack ([0x01, xx]); judged once settled
            elif len(buf) >= 1 + 8 * buf[0]:
                got.set()  # header count + all its 8B entries have arrived

        stalled = False
        try:
            # Fix 4: bound the subscribe AND the command write, not just the reply wait. A hung
            # start_notify / CMD_LIST write would otherwise never reach the deadline below, hanging
            # here forever and pinning the orchestrator in _draining. A timeout on either collapses
            # into the same RETRYABLE stall path.
            try:
                await asyncio.wait_for(
                    self._client.start_notify(p.CMD_CHAR, cb), timeout=self._ble_op_timeout_s)
                # Nothing received so far can answer a command that is not yet written.
                buf.clear()
                got.clear()
                await asyncio.wait_for(
                    self._command(bytes([p.CMD_LIST])), timeout=self._ble_op_timeout_s)
                # Fix 2: bound the reply wait by an ABSOLUTE deadline armed at command issue. Without
                # it, a LIST whose write succeeds but that NEVER notifies hangs here forever, pinning
                # the orchestrator in _draining and suppressing every subsequent (non-starvable) drain.
                await asyncio.wait_for(got.wait(), timeout=self._list_response_deadline_s)
                # The declared length has arrived; more may follow (M2DADV-1). Copy the reply
                # once, when no notification has come for the quiet interval.
                settle_by = time.monotonic() + self._list_settle_cap_s
                while True:
                    seen = arrivals[0]
                    await asyncio.sleep(self._list_quiet_s)
                    if arrivals[0] == seen or time.monotonic() >= settle_by:
                        break
                reply = bytes(buf)
            except asyncio.TimeoutError:
                stalled = True
        finally:
            if stalled:
                # Best-effort STOP so the device does not keep a half-open command context, then
                # surface a typed RETRYABLE stall (the next reconnect/vitals cycle re-drains). BOUNDED
                # (Fix 4): a hung STOP must not delay raising PullStalledError below.
                await self._cleanup_op(
                    self._command(bytes([p.CMD_STOP])), "STOP after LIST stall")
            # BOUNDED unsubscribe (Fix 4): a hung stop_notify must not pin the drain either.
            await self._cleanup_op(self._client.stop_notify(p.CMD_CHAR), "stop_notify after LIST")
        if stalled:
            raise PullStalledError(
                f"no LIST reply within {self._list_response_deadline_s:.1f}s; STOP sent"
            )
        return reply

    def _classify_era(self, ack: bytes) -> None:
        """Derive the firmware era from the first ack's byte-length (FR-6)."""
        if len(ack) == 2:
            raise ProtocolEraError(
                f"2-byte typed ack [{ack.hex()}] is the ring-buffer era; refusing to sync (FR-6)"
            )
        if self._era is None:
            self._era = ERA_MULTI_FILE
            # SAT-8: the era is proven by the ack SHAPE, never the DIS version string; log
            # the positive determination once so the sync log shows how it was decided.
            log.info("storage protocol era: multi-file (1-byte ack)")

    def _log_accepted_list(self, entries: int, length: int) -> None:
        """Log an accepted LIST reply: the first on this connection, then each change.

        A drain lists every few seconds while a file is open on the pendant, so the line
        is not repeated for an unchanged listing.
        """
        if self._last_accepted_list != (entries, length):
            self._last_accepted_list = (entries, length)
            log.info("list: accepted %d entries in a %d-byte reply", entries, length)

    @staticmethod
    def _whole_lists(buf: bytes) -> int:
        """How many complete 3.0.19 lists ``buf`` is made of, end to end; 0 if it is not that.

        A 3.0.19 list is 1 plus 8 times its first byte, with a first byte from 1 to
        ``MAX_LIST_ENTRIES``.
        """
        count = offset = 0
        while offset < len(buf):
            declared = buf[offset]
            if not 1 <= declared <= MAX_LIST_ENTRIES:
                return 0
            offset += 1 + 8 * declared
            count += 1
        return count if offset == len(buf) else 0

    @classmethod
    def _refuse_unrecognised_list(cls, buf: bytes) -> None:
        """Refuse any multi-byte reply that is not exactly one 3.0.19 file list.

        Firmware 3.0.20 and later answer the same 0x10 with a 31-byte INFO reply starting
        0x02, which the "at least 1 + 8n" completion rule in ``_list_once`` accepts; parsed
        as a list it names two files that do not exist, and a READ by index then goes to a
        protocol where that byte means something else (Hub plan P16 to P19). The shape is
        checked here, before any parse, so an unrecognised reply can only ever be refused.

        Two or more whole lists end to end are the one shape that is not a foreign
        protocol: the pendant answered an earlier, stalled LIST together with this one
        (M2DCR-03). Which list is current is unknown, so none is parsed; the error is the
        retryable ``ListError`` and the connection is not refused. The INFO reply can
        never take this branch: 31 bytes cannot be split into whole lists.
        """
        lists = cls._whole_lists(buf)
        if lists == 1:
            return
        declared = buf[0]
        if lists > 1:
            log.warning("list: %d-byte reply holds %d whole lists; not parsed, retryable",
                        len(buf), lists)
            raise ListError(
                f"LIST reply holds {lists} whole lists ({len(buf)} bytes); retryable, not parsed"
            )
        log.error("list: unrecognised %d-byte reply starting 0x%02x; refusing to sync",
                  len(buf), declared)
        raise ListShapeRefused(
            f"unrecognised {len(buf)}-byte LIST reply starting 0x{declared:02x} is not a "
            "3.0.19 file list; refusing to sync"
        )

    def _parse_list(self, buf: bytes) -> list[FileEntry]:
        declared = buf[0]
        count = min(declared, (len(buf) - 1) // 8)
        if count < declared:
            log.warning("list: header says %d entries, buffer holds %d complete", declared, count)
        entries = []
        for i in range(count):
            ts, size = struct.unpack_from(">II", buf, 1 + 8 * i)
            entries.append(FileEntry(index=i, file_ts=ts, size=size))
        return entries

    # -- pull -----------------------------------------------------------------

    async def pull_file(
        self,
        entry: FileEntry,
        *,
        device_id: str = "default",
        stall_timeout_s: float = 10.0,
        first_data_timeout_s: float = READ_FIRST_DATA_TIMEOUT_S,
        first_notify_deadline_s: float = READ_FIRST_NOTIFY_DEADLINE_S,
        before_read: Callable[[Path], None] | None = None,
    ) -> PullResult:
        """READ a stored file, staging every block to disk before EOF (RD-6).

        Sends CMD_READ [index:u8][offset:u32 BE=0]. Each data notify is
        [file_ts:u32 BE][440B block]; the 4B header is stripped and the block is appended
        to `<staging_dir>/pull-<file_ts>.blocks` and flushed immediately, so a crash mid-pull
        still leaves the received bytes on disk. On EOF the staging file is parsed with the
        per-block-reset framing and a PullResult is returned.

        Three stall guards, ALL raising the typed retryable PullStalledError (STOP sent, file
        preserved on device):
          - inter-notify stall: no notify for ``stall_timeout_s`` AFTER data began.
          - first-data wait: no data within ``first_data_timeout_s`` of the last status notify
            (the ack) when no data has come yet (READ_FIRST_DATA_TIMEOUT_S, ruling C18).
          - first-response deadline (Fix 2): no notify AT ALL within ``first_notify_deadline_s``
            of the CMD_READ write. The old inter-notify check keyed off the first callback's
            timestamp, so a READ that never notified hung forever and pinned the non-starvable
            drain; the absolute deadline closes that hole.
        A cancel's STOP (``stop``) ends the wait as soon as the pendant answers it, with the same
        PullStalledError and no second STOP, unless the end byte came as well.

        A non-OK terminal firmware status, a stream that ends without the EOF marker, or a
        nonzero-listed file that yields no frames is a FAILED pull (PullIncompleteError, staging
        kept, not dedup-marked) -- see the post-loop guards (Fix 3).

        ``before_read``, when provided, is called with the opened/truncated staging path BEFORE
        CMD_READ is issued. The drain uses this boundary to durably install its pull-intent marker;
        if marker creation fails, the exception escapes and no destructive command is sent.
        """
        # Before any side effect: the staging open below truncates, and ``before_read`` writes
        # the caller's intent marker. A refused pull must leave both untouched.
        self._check_gate()
        # Durable dir creation (durability re-gate): fsync each new parent so the staging dir's
        # own directory entry survives a power loss before we stage the only copy into it.
        makedirs_durable(self._staging_dir)
        # Staging + its derived .pending.json marker are namespaced by device_id, NOT file_ts alone.
        # file_ts is only a device-local epoch-SECOND, so two devices sharing a staging dir can stamp
        # the same second; a bare pull-<file_ts>.blocks would let one device truncate/overwrite the
        # other's staging and sidecar, and because READ is destructive that device's SOLE recovery
        # copy is irreversibly lost (6th re-gate, cross-device collision). The dedup UUID is already
        # device-scoped; the on-disk recovery path must match. "default" is the single-device sentinel
        # until task 22's claim flow supplies the persistent device_id.
        staging_path = self._staging_dir / f"pull-{device_id}-{entry.file_ts}.blocks"

        done = asyncio.Event()
        status_seen: list[int] = []
        # ``issued`` is the absolute t0 of the whole READ (armed at command issue, before the
        # first notify); ``eof`` records whether the stream terminated with the EOF marker.
        # ``stopping`` is set by ``stop`` before it writes a cancel's STOP; ``stopped`` once
        # the pendant has answered that STOP.
        state = {"t0": None, "last": None, "bytes": 0, "issued": None, "eof": False,
                 "stopping": False, "stopped": False}

        # FR-60 obligation 4, at the point of destruction. This open TRUNCATES, and the path
        # is deterministic on file_ts, so a repeated file_ts (the CV1 clock rewinds on every
        # reboot, L16) would silently destroy a stranded pull's only surviving copy.
        _refuse_if_stranded(staging_path, entry.file_ts)
        fh = open(staging_path, "wb")

        def cb(_char, data: bytearray) -> None:
            b = bytes(data)
            state["last"] = time.monotonic()
            if len(b) == 1:
                if b[0] == p.EOF_MARKER:
                    state["eof"] = True
                    done.set()
                else:
                    status_seen.append(b[0])
                    if b[0] != p.STATUS_OK:
                        done.set()  # error status ends the stream
                    elif state["stopping"] and status_seen.count(p.STATUS_OK) > 1:
                        # The READ's own ack is the first 0. A 0 after a cancel's STOP is the
                        # pendant's answer to that STOP (storage.c:459-461, 490-496), which it
                        # sends after every block it sent before the STOP. After it the pendant
                        # sends at most the one block it was already sending, and deletes
                        # nothing (storage.c:540-573, 691-695), so the wait can end now: the
                        # file stays on the pendant (DRNCR-04).
                        state["stopped"] = True
                        done.set()
                return
            if state["t0"] is None:
                state["t0"] = time.monotonic()
            block = b[p.NOTIFY_HEADER:]  # strip the constant 4B file-timestamp header
            fh.write(block)
            fh.flush()  # crash-safety: the block is on disk before EOF (RD-6)
            state["bytes"] += len(block)
            if self._on_progress is not None:
                self._on_progress(state["bytes"])

        stalled = False
        waited = stall_timeout_s    # named in the stall message
        try:
            # DESTRUCTIVE-READ COMMIT BARRIER: the caller's intent must be durable before even the
            # command write begins. The empty staging file may exist without an intent (no audio has
            # been consumed yet), but CMD_READ must never be issued without its recovery marker.
            if before_read is not None:
                before_read(staging_path)
            # Fix 4: bound the subscribe AND the command write. A hung start_notify / CMD_READ
            # write happens BEFORE the deadline loop below can arm, so an unbounded op there would
            # hang the drain forever (pinning _draining). A timeout on either is treated as a stall
            # and falls through to the bounded cleanup + typed PullStalledError.
            try:
                await asyncio.wait_for(
                    self._client.start_notify(p.CMD_CHAR, cb), timeout=self._ble_op_timeout_s)
                state["issued"] = time.monotonic()  # arm the absolute first-response deadline
                await asyncio.wait_for(
                    self._command(bytes([p.CMD_READ, entry.index, 0, 0, 0, 0])),
                    timeout=self._ble_op_timeout_s)
                self._read_out = state       # from here a cancel's STOP can end the wait
            except asyncio.TimeoutError:
                log.debug("start_notify/CMD_READ write did not return within %.1fs; treating as "
                          "stall (Fix 4)", self._ble_op_timeout_s)
                stalled = True
            while not stalled and not done.is_set():
                try:
                    await asyncio.wait_for(done.wait(), timeout=self._poll_interval_s)
                except asyncio.TimeoutError:
                    now = time.monotonic()
                    if state["last"] is None:
                        # No notification has arrived AT ALL. Fix 2: bound this by an absolute
                        # deadline from command issue so a zero-notification READ cannot hang the
                        # drain forever (which would pin the orchestrator in _draining).
                        if now - state["issued"] > first_notify_deadline_s:
                            waited = first_notify_deadline_s
                            stalled = True
                            break
                    else:
                        # Before the first data notify, the wait after the ack is the longer one.
                        waited = (stall_timeout_s if state["t0"] is not None
                                  else first_data_timeout_s)
                        if now - state["last"] > waited:
                            stalled = True
                            break
            self._read_out = None
            elapsed = (time.monotonic() - state["t0"]) if state["t0"] else 0.0
            if stalled:
                # Abort the device-side read; STOP preserves the file for a later retry. A stall
                # usually means the link already died, so the STOP write itself may hang or raise
                # (BleakError: "Service Discovery has not been performed yet"). BOUNDED + swallowed
                # (Fix 4): cleanup must never delay raising PullStalledError below (B1).
                await self._cleanup_op(
                    self._command(bytes([p.CMD_STOP])), "STOP write on READ stall")
            # BOUNDED unsubscribe (Fix 4): a hung stop_notify must not pin the drain either.
            await self._cleanup_op(self._client.stop_notify(p.CMD_CHAR), "stop_notify after READ")
        finally:
            self._read_out = None
            # DURABILITY (re-gate): the per-block flush() only reaches the kernel page cache, not
            # stable storage. The device READ is DESTRUCTIVE -- a completed READ auto-deletes the
            # file -- so the staging copy must be fsync'd to disk BEFORE this pull is ever treated
            # as complete (before EOF/return is acted on downstream). Without it a power loss after
            # the firmware deleted the file but before the pages hit disk loses the only copy. This
            # covers EVERY exit (success, short-read, stall): the staged bytes are always durable
            # for reconcile. fsync before close so the fd is still open.
            try:
                fh.flush()
                os.fsync(fh.fileno())
            finally:
                fh.close()

        if state["stopped"] and not state["eof"]:
            # Ended by a cancel's answered STOP, so no second STOP was sent. An end byte that
            # came anyway means the pendant finished the file first; that pull is checked below
            # like any other. Without one, the file stays on the pendant, retryable.
            raise PullStalledError(
                f"READ of index {entry.index} stopped by a cancel; the pendant answered the STOP")
        if stalled:
            raise PullStalledError(
                f"no data notify for {waited:.0f}s pulling index {entry.index}; STOP sent"
            )

        # Fix 3: a non-OK terminal firmware status (FILE_NOT_FOUND / INDEX_OUT_OF_RANGE / ...) is a
        # FAILED pull, decided BEFORE the size-slack tolerance. V1 only LOGGED it, so a status-only
        # error on a SHORT recording (deficit < 4 KB slack) slipped through as a clean zero-frame
        # pull that drain published and dedup-marked -- losing the audio forever. Refuse it, keep
        # the staging file, and leave the file_ts RETRYABLE (not dedup-marked).
        bad_status = [s for s in status_seen if s != p.STATUS_OK]
        if bad_status:
            log.error("pull index %d file %d FAILED: firmware status %s (staging kept at %s)",
                      entry.index, entry.file_ts,
                      [p.STATUS_NAMES.get(s, s) for s in bad_status], staging_path)
            failure = (ReadNotReadyError if p.STATUS_STORAGE_NOT_READY in bad_status
                       else PullIncompleteError)
            raise failure(entry.file_ts, state["bytes"], entry.size or state["bytes"])

        # A trustworthy READ terminates with the EOF marker. A stream that ended WITHOUT EOF and
        # without a firmware error (a silent truncation) is not a complete pull; refuse it rather
        # than publish whatever partial bytes landed. entry.size == 0 ("size unknown", e.g. a
        # caller that did not LIST) still requires EOF -- there is no legitimate no-EOF completion.
        if not state["eof"]:
            log.error("pull index %d file %d ended WITHOUT EOF: %d/%d bytes (staging kept at %s)",
                      entry.index, entry.file_ts, state["bytes"], entry.size, staging_path)
            raise PullIncompleteError(entry.file_ts, state["bytes"], entry.size or state["bytes"])

        # Short-read guard (RD-6): EOF arrived far below the listed size. Do NOT parse or
        # return — the block-reset parser would happily yield a truncated frame list that looks
        # like a clean pull. Keep the staging file (forensics + the only copy if the partial read
        # deleted on-device) and refuse, so drain never publishes/dedup-marks a truncated file.
        # entry.size == 0 means "size unknown" (e.g. a caller that did not LIST) and disables the
        # guard rather than false-positive. Over-reads (padding makes streamed > listed) never trip.
        if entry.size and (entry.size - state["bytes"]) >= SIZE_SLACK_BYTES:
            log.error("pull index %d file %d INCOMPLETE: %d/%d bytes (staging kept at %s)",
                      entry.index, entry.file_ts, state["bytes"], entry.size, staging_path)
            raise PullIncompleteError(entry.file_ts, state["bytes"], entry.size)

        raw = staging_path.read_bytes()
        frames, frames_bad = _parse_blocks(raw)

        # Fix 3 (final guard): a nonzero-listed file that decodes to ZERO frames is a failed pull,
        # not an empty recording. Publishing it would dedup-mark the file_ts and skip the real
        # audio forever. A size-unknown pull (entry.size == 0) that reached a clean EOF is allowed
        # to be empty (nothing was listed to lose).
        if entry.size and not frames:
            log.error("pull index %d file %d yielded 0 frames from %d listed bytes "
                      "(staging kept at %s)", entry.index, entry.file_ts, entry.size, staging_path)
            raise PullIncompleteError(entry.file_ts, state["bytes"], entry.size)
        kbps = (state["bytes"] / 1024 / elapsed) if elapsed > 0 else 0.0
        stats = PullStats(
            frames_ok=len(frames),
            frames_bad=frames_bad,
            bytes_received=state["bytes"],
            seconds=elapsed,
            kbps=kbps,
        )
        log.info("pull index %d: %d B in %.1fs = %.1f KB/s, %d frames (%d bad)",
                 entry.index, state["bytes"], elapsed, kbps, len(frames), frames_bad)
        return PullResult(file_ts=entry.file_ts, frames=frames, stats=stats, staging_path=staging_path)

    async def stop(self) -> None:
        """Send CMD_STOP if a READ is out: it aborts that READ and PRESERVES the file on the device.

        With no READ out nothing is sent (ruling C20). The pendant answers STOP with a bare 0
        at once, from its write handler, and a LIST later, from its storage thread
        (storage.c:407-409, 459-461, 490-496, 624-637). A STOP sent while a LIST waits would be
        read as that LIST's reply: an empty listing, which publishes a file the pendant still
        holds, or with the real reply behind it, a reply of unknown shape that refuses the
        pendant. The drain still stops between files on a cancel. A READ written after the
        cancel runs to its end and is confirmed like any other.

        Best-effort: a cancel often races a dying link, and writing STOP to a client whose
        services are gone raises BleakError. STOP is moot once the link is down (the read is
        already aborted), so a failure is logged at debug and swallowed rather than escaping (B1).
        A STOP the firmware gate refuses is not written at all.

        A READ waiting for data when the STOP goes out ends as soon as the pendant answers the
        STOP (see ``pull_file``), rather than after its own wait runs out (DRNCR-04).
        """
        read = self._read_out
        if read is None:
            log.info("CMD_STOP not sent: no READ is out")
            return
        read["stopping"] = True        # before the write, so its answer is known for what it is
        try:
            await self._command(bytes([p.CMD_STOP]))
        except StorageRefusedError as e:
            log.info("CMD_STOP not sent: %s", e)
        except Exception as e:  # noqa: BLE001 - dead link; STOP is moot
            log.debug("CMD_STOP write failed (link likely gone): %s: %s", type(e).__name__, e)


def parse_block_file(path) -> list[bytes]:
    """Public: parse a staged ``pull-<file_ts>.blocks`` file into its recovered Opus frames.

    The crash-recovery path (``pipeline.reconcile``) has only the staged block file on disk (the
    in-memory frames from the original pull are long gone), so it re-derives the frames the same
    way ``pull_file`` does -- through the block-reset parser. Frame-integrity accounting is a
    downstream concern; reconcile only needs the ordered frames to publish.
    """
    frames, _bad = _parse_blocks(Path(path).read_bytes())
    return frames


def _parse_blocks(raw: bytes) -> tuple[list[bytes], int]:
    """440B block-reset framing (FR-2): each block is [len:u8][frame]... zero-padded.

    Alignment resets at every 440B boundary; frames never straddle blocks. len==0 means
    the rest of the block is padding, and a len that would run past the block boundary is
    also block termination: we break to the next block WITHOUT counting a bad frame. A naive
    linear walk that carried misalignment across boundaries lost ~47% of frames; the reset
    drops that to ~0.1%.

    Device-validated 2026-07-06 (staged pulls in ~/Library/Application Support/omi-scribe/
    staging/): virtually EVERY 440B block ends with a few leftover tail bytes that look like a
    plausible frame len (71-113) but overrun the boundary. A libopus arbiter confirmed these
    are NOT frames (block-reset parse decodes 99.9%; treating the tail as a real short frame
    drops decode to 51%). So an overrun is normal block termination, not corruption — counting
    +1 bad per block inflated the ratio to a false ~21% and permanently tripped NFR-2. This
    parser therefore reports frames_bad from framing anomalies only (real pulls report 0);
    true decode-level integrity is measured downstream by the worker's decode_container stats.
    """
    frames: list[bytes] = []
    frames_bad = 0
    for base in range(0, len(raw), p.STORAGE_BLOCK):
        blk = raw[base:base + p.STORAGE_BLOCK]
        off = 0
        while off < len(blk):
            n = blk[off]
            off += 1
            if n == 0:
                break  # remainder of the block is padding
            if off + n > len(blk):
                break  # pseudo-frame tail bytes: normal block termination, not a bad frame
            frames.append(bytes(blk[off:off + n]))
            off += n
    return frames, frames_bad
