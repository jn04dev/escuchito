"""Device-sync (offline drain) tests -- the 2026-07-14 device-fill incident fix (FR-56).

Stdlib unittest only (pytest is not an approved dependency); no live device and no real BLE.
The orchestrator's policy is driven through its injectable seams: a FakeSync stands in for
StorageSync (LIST / pull / read_status / stop), a no-op rtc_fn stands in for the CON-4 guard,
and a real sqlite store (open_db over a temp dir) with a temp media/staging dir keeps publish
on the exact kind='offline' sessions/segments path.

The load-bearing assertions for the incident fix:
  - NO capture-defer path (grep-level source assertion PLUS behavioral: a drain completes with
    a live capture pinned on the whole time).
  - the drain runs CONCURRENTLY with live capture and THROTTLES but never stalls.
  - a capture start during an in-flight drain begins IMMEDIATELY (no stash/deferral).
  - the trigger fires on link-up AND files-present each vitals cycle.
"""

import asyncio
import inspect
import json
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from unittest import mock
from datetime import datetime
from pathlib import Path

from escuchito_core.db import open_db
from escuchito_core.capture.source import DeviceInfo
from escuchito_core.capture.device_sync import orchestrator as orch_mod
from escuchito_core.capture.device_sync import pipeline as pipeline_mod
from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture import rtc_evidence
from escuchito_core.pipeline import storage_guard
from escuchito_core.capture.device_sync.orchestrator import SyncOrchestrator
from escuchito_core.capture.device_sync.protocol import MAX_STORAGE_BYTES
from escuchito_core.capture.device_sync.pipeline import (
    STRANDED_PULL_EVENT,
    DrainSummary,
    ReconcileSummary,
    StalledReads,
    drain,
    list_stranded,
    publish_file,
    recover_stranded,
    reconcile,
    synced_file_ts_set,
)
from escuchito_core.capture.device_sync.manifest import (
    STRANDED,
    marker_path_for,
    read_pending_marker,
    write_pending_marker,
    write_pull_intent,
)
from escuchito_core.capture.device_sync.storage_sync import (
    FileEntry,
    ListError,
    ProtocolEraError,
    PullIncompleteError,
    PullResult,
    PullStalledError,
    PullStats,
    StorageNotReadyError,
    StorageSync,
    StrandedStagingRefused,
)
from escuchito_core.capture.opus_container import (
    OpusContainerWriter,
    read_frames,
    read_header,
)

CLIENT = object()  # opaque BLE-client stand-in; the fakes never dereference it


def _device() -> DeviceInfo:
    return DeviceInfo(
        name="stub", address="local-uuid", codec_id=21, codec_name="opus-fs320",
        firmware_revision="3.0.19", hardware_revision=None, model_number="Omi CV 1",
    )


def _frames(n: int) -> list[bytes]:
    # Opus frames are opaque, non-empty bytes; the container writer rejects empty ones.
    return [bytes([(i % 250) + 1]) * (10 + i) for i in range(n)]


def _encode_blocks(frames: list[bytes]) -> bytes:
    """Lay frames into 440B blocks with [len:u8][frame] framing, zero-padded per block -- the
    exact on-disk shape `pull_file` stages and `parse_block_file` reads back. Lets a FakeSync stage
    a REAL block file so the crash-recovery reconcile can parse and republish its frames."""
    out = bytearray()
    block = bytearray()
    for f in frames:
        if len(block) + 1 + len(f) > p.STORAGE_BLOCK:
            block.extend(b"\x00" * (p.STORAGE_BLOCK - len(block)))
            out.extend(block)
            block = bytearray()
        block.append(len(f))
        block.extend(f)
    if block:
        block.extend(b"\x00" * (p.STORAGE_BLOCK - len(block)))
        out.extend(block)
    return bytes(out)


def _pull_result(file_ts, frames, *, frames_ok=None, frames_bad=1,
                 bytes_received=0, staging_path=None) -> PullResult:
    stats = PullStats(frames_ok=len(frames) if frames_ok is None else frames_ok,
                      frames_bad=frames_bad, bytes_received=bytes_received,
                      seconds=1.0, kbps=42.0)
    return PullResult(file_ts=file_ts, frames=frames, stats=stats,
                      staging_path=staging_path or Path(f"/tmp/pull-default-{file_ts}.blocks"))


class FakeSync:
    """StorageSync surface for drain/orchestrator: LIST / pull / read_status / stop.

    Files are (file_ts, size, closed). A completed read of a `closed` file removes it
    (firmware auto-delete); an active (not closed) file survives every pull. `list_error`,
    if set, is raised on every list_files(). `on_pull` fires inside pull_file so a test can
    inject a mid-drain action at the should_continue boundary. When `staging_dir` is set,
    pull_file writes a real `pull-<ts>.blocks` file (as the real StorageSync does).

    A READ of a file in `stall_ts` stalls (PullStalledError; the file stays on the device), and
    so does a READ of any file listed at 0 bytes, as on firmware 3.0.19: it sends the ack and then
    no data and no end byte for such a file (storage.c:360-364, 677). `events` records, in order,
    each LIST (the file_ts it returned) and each READ (whether its recovery marker was on disk
    when the READ went out).
    """

    def __init__(self, files, *, frames_per_file=3, list_error=None, pull_error=None,
                 read_status_used=1000, on_pull=None, staging_dir=None,
                 stat_ok=5000, stat_bad=1, frames_by_ts=None,
                 list_error_on_call=None, on_list=None, real_staging=False, stall_ts=()):
        self._files = list(files)          # (file_ts, size, closed)
        self.stall_ts = set(stall_ts)
        self.events: list[tuple] = []
        self._frames_per_file = frames_per_file
        self._list_error = list_error
        # If set (1-indexed), list_error is raised only from this list_files() call onward, so a
        # pull can SUCCEED before the CONFIRMATION list fails (the stranded-bytes scenario).
        self._list_error_on_call = list_error_on_call
        # Fired inside list_files() with the running call count, so a test can assert on-disk state
        # (e.g. the pending marker) exactly during the confirmation-LIST window.
        self._on_list = on_list
        # When True, pull_file stages a REAL [len][frame] block file (not zero-fill), so the
        # crash-recovery reconcile can parse and republish the exact frames.
        self._real_staging = real_staging
        self._pull_error = pull_error
        self._read_status_used = read_status_used
        self._on_pull = on_pull
        self._staging_dir = Path(staging_dir) if staging_dir is not None else None
        self._stat_ok = stat_ok
        self._stat_bad = stat_bad
        # Per-file_ts frame payload override. A pull of a ts present here returns exactly these
        # frames (used to model an active file whose snapshot GROWS between drains).
        self.frames_by_ts = dict(frames_by_ts or {})
        self.pulled_ts: list[int] = []
        self.stop_called = 0
        self.list_calls = 0

    @property
    def staging_dir(self):
        # Part of the StorageSync duck-type the drain relies on: it enumerates staging to
        # learn which file_ts are held STRANDED and must not be re-pulled (FR-60).
        return self._staging_dir

    def add_file(self, file_ts, size, closed=True) -> None:
        self._files.append((file_ts, size, closed))

    def close_file(self, file_ts, *, size=None) -> None:
        """Flip a still-active file to CLOSED (so the next completed READ auto-deletes it), as
        happens when the device rotates to a new active file. Optionally update its listed size."""
        self._files = [
            (ts, (size if size is not None and ts == file_ts else s),
             (True if ts == file_ts else c))
            for ts, s, c in self._files
        ]

    def present_ts(self) -> set[int]:
        return {ts for ts, _s, _c in self._files}

    async def read_status(self):
        return (self._read_status_used, len(self._files))

    async def list_files(self):
        self.list_calls += 1
        if self._on_list is not None:
            self._on_list(self.list_calls)
        if self._list_error is not None and (
            self._list_error_on_call is None or self.list_calls >= self._list_error_on_call
        ):
            raise self._list_error
        self.events.append(("list", frozenset(self.present_ts())))
        return [FileEntry(index=i, file_ts=ts, size=size)
                for i, (ts, size, _c) in enumerate(self._files)]

    async def pull_file(self, entry, *, device_id="default", stall_timeout_s=10.0, before_read=None):
        frames = (self.frames_by_ts[entry.file_ts]
                  if entry.file_ts in self.frames_by_ts
                  else _frames(self._frames_per_file))
        staging_path = None
        if self._staging_dir is not None:
            staging_path = Path(self._staging_dir) / f"pull-{device_id}-{entry.file_ts}.blocks"
            staging_path.parent.mkdir(parents=True, exist_ok=True)
            staging_path.write_bytes(b"")
            if before_read is not None:
                before_read(staging_path)  # exact pre-CMD_READ intent boundary
        self.events.append(("read", entry.file_ts,
                            staging_path is not None and marker_path_for(staging_path).exists()))
        self.pulled_ts.append(entry.file_ts)
        if self._on_pull is not None:
            await _maybe_await(self._on_pull(entry))
        if entry.size == 0 or entry.file_ts in self.stall_ts:
            raise PullStalledError(
                f"no data notify for {stall_timeout_s:.0f}s pulling index {entry.index}; STOP sent")
        if staging_path is not None:
            # real_staging stages the exact on-disk block shape so reconcile can re-parse the
            # frames; otherwise a single zero block (parses to 0 frames) suffices for tests that
            # only assert staging presence/absence.
            staging_path.write_bytes(
                _encode_blocks(frames) if self._real_staging else b"\x00" * 440)
        if self._pull_error is not None:
            raise self._pull_error
        closed = next(c for ts, _s, c in self._files if ts == entry.file_ts)
        if closed:
            self._files = [f for f in self._files if f[0] != entry.file_ts]
        return _pull_result(entry.file_ts, frames,
                            frames_ok=self._stat_ok, frames_bad=self._stat_bad,
                            bytes_received=entry.size, staging_path=staging_path)

    async def stop(self):
        self.stop_called += 1


async def _maybe_await(v):
    if inspect.isawaitable(v):
        return await v
    return v


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.conn = open_db(str(root / "state.db"))
        self.media_dir = root / "media"
        self.staging_dir = root / "staging"
        self.media_dir.mkdir()
        self.staging_dir.mkdir()
        self.orch: SyncOrchestrator | None = None

    async def asyncTearDown(self):
        if self.orch is not None:
            self.orch.shutdown()
            await asyncio.gather(*list(self.orch._bg_tasks), return_exceptions=True)
        self.conn.close()
        self._tmp.cleanup()

    def _sessions(self):
        return self.conn.execute(
            "SELECT * FROM sessions ORDER BY id"
        ).fetchall()

    def _segments(self):
        return self.conn.execute(
            "SELECT * FROM segments ORDER BY id"
        ).fetchall()

    def _counts_by_status(self):
        rows = self.conn.execute(
            "SELECT status, COUNT(*) c FROM sessions GROUP BY status"
        ).fetchall()
        return {r["status"]: r["c"] for r in rows}

    def _make_orch(self, fake, **kw):
        async def noop_rtc(client):
            return False

        self.orch = SyncOrchestrator(
            self.conn, self.media_dir, self.staging_dir,
            storage_sync_factory=lambda client: fake,
            rtc_fn=noop_rtc,
            **kw,
        )
        return self.orch

    async def _connect(self, orch, *, device=None):
        earlier = set(orch._bg_tasks)              # e.g. a retry still waiting
        orch.set_client(CLIENT)
        orch.set_device(device or _device())
        task = next(t for t in orch._bg_tasks if t not in earlier)
        await asyncio.wait_for(task, timeout=5.0)
        return task


# ------------------------------------------------------------------------------------------
# 1. publish + drain replay -> correct offline session/segment rows
# ------------------------------------------------------------------------------------------

class PublishFileTest(_Base):
    async def test_publish_creates_ended_offline_session_and_captured_segment(self):
        file_ts = 1_783_111_681
        frames = _frames(4)
        sid = publish_file(self.conn, self.media_dir, _device(), frames, file_ts)
        self.assertIsNotNone(sid)

        sess = self.conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        self.assertEqual(sess["kind"], "offline")
        self.assertEqual(sess["status"], "ended")   # terminal state, never 'open'
        self.assertIsNone(sess["live_state"])
        self.assertEqual(sess["uuid"], f"offline-default-{file_ts}")  # device-namespaced key
        expected_start = datetime.fromtimestamp(file_ts).astimezone().isoformat()
        self.assertEqual(sess["started_at"], expected_start)

        segs = self.conn.execute(
            "SELECT * FROM segments WHERE session_id=?", (sid,)
        ).fetchall()
        self.assertEqual(len(segs), 1)
        seg = segs[0]
        self.assertEqual(seg["source"], "omi_offline")
        self.assertEqual(seg["status"], "captured")   # queued for transcription, never 'recording'
        self.assertEqual(seg["start_reason"], "offline_drain")
        self.assertEqual(seg["frame_count"], 4)
        self.assertEqual(seg["media_format"], "omiopus")

        # The container on disk holds exactly the recovered frames, losslessly.
        info, frame_iter = read_frames(Path(seg["media_path"]))
        self.assertEqual(info.codec_id, 21)
        self.assertEqual(list(frame_iter), frames)

    async def test_duplicate_file_ts_is_a_noop(self):
        file_ts = 1_783_111_681
        first = publish_file(self.conn, self.media_dir, _device(), _frames(3), file_ts)
        self.assertIsNotNone(first)
        again = publish_file(self.conn, self.media_dir, _device(), _frames(3), file_ts)
        self.assertIsNone(again)   # dedup no-op
        self.assertEqual(self._counts_by_status(), {"ended": 1})   # no second row

        # Downstream legitimately advances both statuses; the durable offline projection remains
        # complete and must dedup without being reset to ended/captured or re-transcribed.
        self.conn.execute("UPDATE segments SET status='transcribed' WHERE session_id=?", (first,))
        self.conn.execute("UPDATE sessions SET status='published' WHERE id=?", (first,))
        self.assertIsNone(
            publish_file(self.conn, self.media_dir, _device(), _frames(3), file_ts)
        )
        self.assertEqual(self._counts_by_status(), {"published": 1})
        status = self.conn.execute(
            "SELECT status FROM segments WHERE session_id=?", (first,)
        ).fetchone()["status"]
        self.assertEqual(status, "transcribed")

    async def test_synced_file_ts_set_reflects_published_offline_sessions(self):
        publish_file(self.conn, self.media_dir, _device(), _frames(2), 1_700_000_100)
        publish_file(self.conn, self.media_dir, _device(), _frames(2), 1_700_000_200)
        self.assertEqual(synced_file_ts_set(self.conn), {1_700_000_100, 1_700_000_200})

    def _container_for(self, file_ts, device_id="default"):
        return self.media_dir / f"offline-{device_id}-{file_ts}{pipeline_mod.SUFFIX}"

    async def test_transcribed_segment_stays_deduped_after_fr38_deletes_container(self):
        """FR-38 deletes the drained container; dedup MUST NOT depend on it surviving.

        The device does not always remove its own copy on read (FR-5 keeps the active
        file), so a file_ts that drops out of the dedup set gets re-pulled. Before this
        fix, completeness required the container to validate on disk, so deleting it
        after transcription silently un-deduped the recording and the next drain
        published the same conversation a second time.
        """
        file_ts = 1_700_000_300
        session_id = publish_file(
            self.conn, self.media_dir, _device(), _frames(3), file_ts
        )
        self.assertIsNotNone(session_id)
        container = self._container_for(file_ts)
        self.assertTrue(container.is_file())

        # The pipeline transcribes it, then FR-38 removes the source audio.
        self.conn.execute(
            "UPDATE segments SET status='transcribed' WHERE session_id=?", (session_id,)
        )
        container.unlink()

        self.assertIn(file_ts, synced_file_ts_set(self.conn))
        # ... and the drain path agrees: the same file offered again is a no-op, not a
        # second session.
        self.assertIsNone(
            publish_file(self.conn, self.media_dir, _device(), _frames(3), file_ts)
        )
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM segments WHERE session_id=?", (session_id,)
            ).fetchone()["status"],
            "transcribed",
        )

    async def test_missing_container_still_repairs_while_audio_is_unconsumed(self):
        """The relaxation is scoped to statuses that RELEASED the audio, nothing wider.

        'captured' (never transcribed) and 'failed' (FR-39 retains audio for retry) both
        still require a durable container, so a container lost to corruption in those
        states routes to repair exactly as before rather than reading as a dedup success.
        """
        for status in ("captured", "failed"):
            with self.subTest(status=status):
                file_ts = 1_700_000_400 + hash(status) % 1000
                session_id = publish_file(
                    self.conn, self.media_dir, _device(), _frames(3), file_ts
                )
                self.assertIsNotNone(session_id)
                self.conn.execute(
                    "UPDATE segments SET status=? WHERE session_id=?",
                    (status, session_id),
                )
                self._container_for(file_ts).unlink()
                self.assertNotIn(file_ts, synced_file_ts_set(self.conn))

    async def test_projection_snapshot_equality_covers_every_named_field(self):
        """The frozen, nested dataclasses remain an exact field-wise CAS token."""
        file_ts = 1_700_000_250
        publish_file(self.conn, self.media_dir, _device(), _frames(2), file_ts)
        file_uuid = f"offline-default-{file_ts}"

        _session_id, state = pipeline_mod._offline_projection_state(self.conn, file_uuid)
        _same_session_id, same_state = pipeline_mod._offline_projection_state(
            self.conn, file_uuid
        )
        self.assertIsNotNone(state)
        self.assertEqual(state, same_state)
        self.assertNotEqual(state, replace(state, session_kind="live"))

        segment = state.segments[0]
        changed_values = {
            "segment_id": segment.segment_id + 1,
            "seq": segment.seq + 1,
            "source": segment.source + "-changed",
            "media_path": str(segment.media_path) + ".changed",
            "media_format": str(segment.media_format) + "-changed",
            "start_reason": segment.start_reason + "-changed",
            "frame_count": segment.frame_count + 1,
        }
        for field_name, changed_value in changed_values.items():
            with self.subTest(field=field_name):
                changed_segment = replace(segment, **{field_name: changed_value})
                self.assertNotEqual(
                    state,
                    replace(state, segments=(changed_segment,)),
                )

    async def test_same_file_ts_on_two_devices_does_not_collide(self):
        """Multi-device data-loss guard: file_ts is a device-LOCAL epoch-second, so two
        different devices can stamp a file in the same wall-clock second. Without device_id in
        the dedup key the second device's file would be dedup-suppressed and its already-READ
        (auto-deleted) audio LOST. Namespacing by device makes both publish, and each device's
        dedup set sees only its own file_ts."""
        file_ts = 1_783_111_681   # identical epoch-second on both devices
        sid_a = publish_file(self.conn, self.media_dir, _device(), _frames(3), file_ts,
                             device_id="device-a")
        sid_b = publish_file(self.conn, self.media_dir, _device(), _frames(4), file_ts,
                             device_id="device-b")
        self.assertIsNotNone(sid_a)
        self.assertIsNotNone(sid_b)              # NOT dedup-suppressed: no collision
        self.assertNotEqual(sid_a, sid_b)
        self.assertEqual(self._counts_by_status(), {"ended": 2})   # both offline sessions exist

        sessions = self.conn.execute(
            "SELECT uuid FROM sessions ORDER BY id"
        ).fetchall()
        self.assertEqual(
            {s["uuid"] for s in sessions},
            {f"offline-device-a-{file_ts}", f"offline-device-b-{file_ts}"},
        )
        # Each device's dedup scan is scoped to that device only.
        self.assertEqual(synced_file_ts_set(self.conn, "device-a"), {file_ts})
        self.assertEqual(synced_file_ts_set(self.conn, "device-b"), {file_ts})
        # And a re-publish for either device IS still deduped (device-scoped idempotence holds).
        self.assertIsNone(
            publish_file(self.conn, self.media_dir, _device(), _frames(3), file_ts,
                         device_id="device-a")
        )


class DrainReplayTest(_Base):
    async def test_drain_replays_all_closed_files_into_offline_rows(self):
        files = [
            (1_783_100_100, 4900, True),    # smallest -> pulled first (L15 count-relief order)
            (1_783_100_200, 44100, True),
            (1_783_100_300, 9800, True),
        ]
        fake = FakeSync(files, staging_dir=self.staging_dir)

        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())

        self.assertEqual(summary.files_published, 3)
        self.assertEqual(summary.files_pulled, 3)
        # All three files are deletable, so pulling them empties the device: the final LIST
        # returns nothing and the run ends "empty" (an undeletable survivor would end
        # "no-progress" instead -- covered by the skip-already-synced test).
        self.assertEqual(summary.stopped_reason, "empty")
        self.assertEqual(sorted(fake.pulled_ts),
                         [1_783_100_100, 1_783_100_200, 1_783_100_300])
        # Three ended offline sessions, each with one captured omi_offline segment.
        self.assertEqual(self._counts_by_status(), {"ended": 3})
        segs = self._segments()
        self.assertEqual({s["source"] for s in segs}, {"omi_offline"})
        self.assertEqual({s["status"] for s in segs}, {"captured"})
        # Staging cleaned up on the success path (disk-growth fix).
        self.assertEqual(list(self.staging_dir.glob("*.blocks")), [])

    async def test_drain_skips_undeletable_active_file_and_stops_no_progress(self):
        """FR-5: the most-recent file is not auto-deleted on read, so it survives every pull;
        once already synced it must be skipped WITHOUT a pull (a pull is one-shot destructive)
        and must not keep the loop spinning. Mirrors V1's canonical drain-stops-on-active test."""
        active_ts = 1_783_150_000
        files = [
            (1_783_150_100, 4900, True),      # smallest closed -> pulled first (L15)
            (1_783_150_200, 44100, True),
            (active_ts, 30000, False),        # undeletable most-recent file, already synced
        ]
        publish_file(self.conn, self.media_dir, _device(), _frames(2), active_ts)  # prior-run sync
        fake = FakeSync(files, staging_dir=self.staging_dir)

        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())

        self.assertEqual(summary.files_published, 2)
        self.assertEqual(summary.files_skipped_dedup, 1)      # the active file
        self.assertEqual(summary.stopped_reason, "no-progress")
        self.assertNotIn(active_ts, fake.pulled_ts)           # never pulled (destructive)
        self.assertEqual(sorted(fake.pulled_ts), [1_783_150_100, 1_783_150_200])
        self.assertEqual(self._counts_by_status(), {"ended": 3})  # 2 new + the prior active

    async def test_drain_pulls_newest_first_to_rescue_the_recent_meeting(self):
        """Selection order, owner decision 2026-07-29: NEWEST first.

        The order has been all three of largest, smallest and newest in one day, so state what
        each was FOR. Largest-first (2026-07-06 spike) was a VALUE rule -- "meetings are the
        big ones" -- not a byte-throughput rule. Smallest-first (15a16ce) correctly identified
        that COUNT binds rather than bytes, and then optimised count-relief-per-SECOND, which
        inverted the value ordering: a drain cut short pulls the ambient junk (L2) and leaves
        the meetings. Recency satisfies both, which is why L15 named it first: count relief per
        pull is 1 under every ordering, so recency gives up nothing on the binding axis, and
        the newest file is the meeting that just happened.

        Asserted on the ORDER of pulled_ts, not the set. This is the only test whose SUBJECT is
        the ordering, but NOT the only order-sensitive coverage: the single-pull cancel tests
        assert `fake.pulled_ts == [<one ts>]` unsorted and therefore pin which file went first.
        They had to be flipped by 15a16ce and again here, which is the real lesson -- order
        coverage existed and encoded the wrong order as expected behaviour. Do not relax those
        single-element assertions to `sorted(...)` "for consistency".
        """
        files = [
            (1_783_300_100, 800_000, True),   # oldest -> 3rd
            (1_783_300_200, 4_900, True),     # 2nd
            (1_783_300_300, 40_000, True),    # newest -> 1st
        ]
        fake = FakeSync(files, staging_dir=self.staging_dir)

        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())

        self.assertEqual(summary.files_pulled, 3)
        self.assertEqual(
            fake.pulled_ts,
            [1_783_300_300, 1_783_300_200, 1_783_300_100],
            "drain must pull newest-first: an interrupted drain has to rescue the recording "
            "most likely to be the meeting that just happened",
        )

    async def test_size_descending_breaks_a_recency_tie(self):
        """`file_ts` is a device epoch-SECOND from a device with no hardware RTC, so equal
        stamps are ordinary rather than exotic, and L16 measured the clock 29.19 h off while
        being monotonic and self-consistent. Where recency cannot distinguish, prefer the
        meeting-shaped file -- the pre-15a16ce instinct, kept exactly where it still applies."""
        same_ts = 1_783_400_000
        files = [
            (same_ts, 4_900, True),
            (same_ts + 1, 900_000, True),   # newest wins outright, regardless of size
        ]
        fake = FakeSync(files, staging_dir=self.staging_dir)

        await drain(fake, self.conn, self.media_dir, _device(), stalled_reads=StalledReads())

        self.assertEqual(fake.pulled_ts, [same_ts + 1, same_ts])

    async def test_drain_skips_already_synced_without_pulling(self):
        synced_ts = 1_783_222_000
        publish_file(self.conn, self.media_dir, _device(), _frames(2), synced_ts)
        fake = FakeSync([(synced_ts, 4900, True)])

        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())

        self.assertEqual(fake.pulled_ts, [])            # never re-pulled (destructive)
        self.assertEqual(summary.files_published, 0)
        self.assertEqual(summary.files_skipped_dedup, 1)
        self.assertEqual(summary.stopped_reason, "no-progress")

    async def test_drain_empty_device(self):
        summary = await drain(FakeSync([]), self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())
        self.assertEqual(summary, DrainSummary(stopped_reason="empty"))

    async def test_incomplete_pull_does_not_publish_or_dedup(self):
        file_ts = 1_783_444_000
        fake = FakeSync(
            [(file_ts, 8800, True)],
            pull_error=PullIncompleteError(file_ts, bytes_received=880, expected=8800),
            staging_dir=self.staging_dir,
        )

        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())

        self.assertEqual(summary.stopped_reason, "incomplete")
        self.assertEqual(summary.files_published, 0)
        self.assertEqual(self._counts_by_status(), {})               # nothing published
        self.assertNotIn(file_ts, synced_file_ts_set(self.conn))     # NOT dedup-marked
        # RD-6: the staging file is the only copy on a failed pull; drain must NOT delete it.
        self.assertTrue((self.staging_dir / f"pull-default-{file_ts}.blocks").exists())

    async def test_active_file_not_dedup_suppressed_until_closed_then_full_content_published(self):
        """Fix 1 (the incident-class data-loss bug): the currently-ACTIVE, still-growing file must
        NEVER be dedup-suppressed from a partial snapshot. Old code pulled the active file, published
        that partial, and committed its dedup key -- so audio appended before rotation was lost and
        the file was never deleted (which re-filled the flash). Closure/deletion is the dedup commit
        point: the active file survives the READ, so its partial pull is DISCARDED (not published,
        not dedup-marked); once it rotates/closes a later drain re-pulls its COMPLETE content.

        Scenario: drain a device holding one active file A. Rotate (A closes with its FULL content,
        a new active file B appears). Verify A's COMPLETE bytes are published exactly once and A is
        deleted, while B (still active) is never prematurely dedup-suppressed."""
        active_a = 1_900_000_100
        active_b = 1_900_000_200
        partial_a = _frames(2)   # the snapshot visible while A is still growing (drain 1)
        full_a = _frames(6)      # A's COMPLETE content once it closes (drain 2) -- distinct payload

        # --- Drain 1: A is the active/most-recent file (survives a READ, FR-5). ---
        fake = FakeSync([(active_a, 4900, False)], staging_dir=self.staging_dir,
                        frames_by_ts={active_a: partial_a})
        summary1 = await drain(fake, self.conn, self.media_dir, _device(),
                               stalled_reads=StalledReads())

        self.assertEqual(summary1.files_deferred, 1)
        self.assertEqual(summary1.files_published, 0)                 # partial snapshot NOT published
        self.assertEqual(summary1.stopped_reason, "no-progress")
        self.assertEqual(self._counts_by_status(), {})               # nothing committed
        self.assertNotIn(active_a, synced_file_ts_set(self.conn))     # A NOT dedup-suppressed
        self.assertIn(active_a, fake.present_ts())                    # A still on the device (active)
        self.assertEqual(list(self.staging_dir.glob("*.blocks")), [])  # partial staging discarded

        # --- Rotation: A closes with its FULL content; B becomes the new active file. ---
        fake.close_file(active_a, size=14700)     # A now deletable on read, larger (fully written)
        fake.frames_by_ts[active_a] = full_a      # a re-pull now yields A's COMPLETE bytes
        fake.add_file(active_b, 3200, closed=False)

        # --- Drain 2: A is now closed -> pulled, deleted, and published with FULL content. ---
        summary2 = await drain(fake, self.conn, self.media_dir, _device(),
                               stalled_reads=StalledReads())

        self.assertEqual(summary2.files_published, 1)                 # exactly A
        self.assertNotIn(active_a, fake.present_ts())                 # A deleted from the device
        self.assertIn(active_b, fake.present_ts())                    # B survives (still active)
        self.assertNotIn(active_b, synced_file_ts_set(self.conn))     # B NOT prematurely suppressed
        self.assertEqual(synced_file_ts_set(self.conn), {active_a})   # only A committed

        # A is published EXACTLY once, and the container holds A's COMPLETE (full) frames, never the
        # earlier partial snapshot.
        sessions = self.conn.execute(
            "SELECT id, uuid FROM sessions WHERE uuid=?",
            (f"offline-default-{active_a}",),
        ).fetchall()
        self.assertEqual(len(sessions), 1)
        seg = self.conn.execute(
            "SELECT media_path, frame_count FROM segments WHERE session_id=?",
            (sessions[0]["id"],),
        ).fetchone()
        self.assertEqual(seg["frame_count"], len(full_a))
        _info, frame_iter = read_frames(Path(seg["media_path"]))
        self.assertEqual(list(frame_iter), full_a)                   # FULL content, not partial_a
        self.assertNotEqual(full_a, partial_a)                       # the payloads really differ


# ------------------------------------------------------------------------------------------
# 2. NO capture-defer path -- the incident fix (grep-level + behavioral)
# ------------------------------------------------------------------------------------------

class NoCaptureDeferTest(_Base):
    def test_orchestrator_source_has_no_capture_defer_tokens(self):
        """Grep-level assertion: the orchestrator source must not contain any of V1's
        capture-defer machinery. These identifiers were the STARVATION path; their absence is
        a structural guarantee the drain cannot stand down for capture."""
        src = Path(inspect.getsourcefile(orch_mod)).read_text()
        for forbidden in (
            "is_capturing",
            "capture_mode_fn",
            "_capture_blocks_drain",
            "request_capture_start",
            "_pending_capture_start",
            "_run_pending_capture_start",
        ):
            self.assertNotIn(
                forbidden, src,
                f"orchestrator still references removed capture-defer token {forbidden!r}",
            )

    def test_orchestrator_constructor_takes_no_capture_state_seam(self):
        """The two V1 capture-state callables are not constructor parameters at all."""
        params = set(inspect.signature(SyncOrchestrator.__init__).parameters)
        self.assertNotIn("is_capturing", params)
        self.assertNotIn("capture_mode_fn", params)

    async def test_drain_completes_with_capture_pinned_live_the_whole_time(self):
        """Behavioral: a live capture is 'on' for the entire drain (the ambient-Omi condition
        that caused the incident). V1 would have deferred forever; here the drain runs to
        completion. The throttle is invoked every round while live, proving live-priority
        pacing, yet never waits for capture to end."""
        capture_live = {"v": True}   # never turns off -- the starvation condition
        throttle_calls = {"n": 0}

        async def throttle():
            throttle_calls["n"] += 1
            if capture_live["v"]:
                await asyncio.sleep(0)  # BOUNDED yield (live-priority); never awaits capture-end

        files = [(1_800_000_100, 4900, True),
                 (1_800_000_200, 44100, True),
                 (1_800_000_300, 9800, True)]
        fake = FakeSync(files, staging_dir=self.staging_dir)
        orch = self._make_orch(fake, throttle=throttle)

        # asyncio.wait_for is the non-stall proof: if the drain deferred/stalled for the
        # pinned-live capture, the connect task would never finish and this would time out.
        await asyncio.wait_for(self._connect(orch), timeout=5.0)

        self.assertTrue(capture_live["v"])                    # capture was live throughout
        self.assertEqual(orch.sync_state, "idle")             # drain finished cleanly
        self.assertEqual(self._counts_by_status(), {"ended": 3})   # all 3 published
        self.assertGreater(throttle_calls["n"], 0)            # throttle DID pace the drain

    async def test_drain_completes_even_when_throttle_never_returns(self):
        """STRUCTURAL non-starvability (the one surviving seam). The throttle contract is
        'bounded delay then return', but that is CONVENTION -- a mis-wired throttle that awaited
        a capture-end signal would stall the drain forever, reintroducing the incident. Here we
        inject a throttle that NEVER returns (awaits forever). The bounded await (THROTTLE_CAP_S,
        asyncio.wait_for) must fire each round, log, and PROCEED, so the drain still publishes
        every file. Non-starvability holds even against a broken throttle, not just a good one."""
        throttle_calls = {"n": 0}
        never = asyncio.Event()   # never set -> the throttle can never complete

        async def broken_throttle():
            throttle_calls["n"] += 1
            await never.wait()    # STALLS forever: the failure mode the cap must survive

        files = [(1_805_000_100, 4900, True),
                 (1_805_000_200, 44100, True),
                 (1_805_000_300, 9800, True)]
        fake = FakeSync(files, staging_dir=self.staging_dir)

        # Shrink the cap so the test does not wait real seconds per round; the wrap reads the
        # module global at call time, so patching it here exercises the exact production path.
        original_cap = pipeline_mod.THROTTLE_CAP_S
        pipeline_mod.THROTTLE_CAP_S = 0.05
        try:
            summary = await asyncio.wait_for(
                drain(fake, self.conn, self.media_dir, _device(),
                      stalled_reads=StalledReads(), throttle=broken_throttle),
                timeout=5.0,   # if the cap failed to bound the throttle, this would time out
            )
        finally:
            pipeline_mod.THROTTLE_CAP_S = original_cap

        self.assertEqual(summary.files_published, 3)          # ALL files drained despite the stall
        self.assertEqual(summary.stopped_reason, "empty")     # ran to natural completion
        self.assertGreater(throttle_calls["n"], 0)            # the broken throttle WAS invoked
        self.assertEqual(self._counts_by_status(), {"ended": 3})


# ------------------------------------------------------------------------------------------
# 3. concurrency: drain + live audio interleave; drain never stops for capture
# ------------------------------------------------------------------------------------------

class ConcurrencyTest(_Base):
    async def test_drain_and_audio_consumer_make_progress_concurrently(self):
        """A fake audio consumer runs alongside the drain. The throttle yields the loop each
        round, so the audio consumer keeps ticking WHILE the drain pulls -- concurrent, with
        the drain ceding airtime. Both complete; the drain publishes everything."""
        audio_ticks = {"n": 0}
        stop_audio = asyncio.Event()

        async def audio_consumer():
            while not stop_audio.is_set():
                audio_ticks["n"] += 1
                await asyncio.sleep(0)

        async def throttle():
            await asyncio.sleep(0)   # cede a slice to the audio consumer between files

        files = [(1_800_100_100 + i, 4900, True) for i in range(5)]
        fake = FakeSync(files, staging_dir=self.staging_dir)
        orch = self._make_orch(fake, throttle=throttle)

        audio_task = asyncio.create_task(audio_consumer())
        try:
            await asyncio.wait_for(self._connect(orch), timeout=5.0)
        finally:
            stop_audio.set()
            await audio_task

        self.assertEqual(self._counts_by_status(), {"ended": 5})   # drain completed
        self.assertGreater(audio_ticks["n"], 0)                    # audio ran concurrently

    async def test_capture_start_during_in_flight_drain_begins_immediately(self):
        """A capture start arriving mid-drain is NOT stashed until the current file finishes
        (V1 deferred it). Here the drain holds its first file open on a gate; a start_capture
        coroutine dispatched at that moment runs to completion IMMEDIATELY, while the drain is
        still blocked. No stash, no deferral -- fully concurrent."""
        gate = asyncio.Event()
        entered = asyncio.Event()
        started = {"done": False, "while_draining": None}

        async def hold_first(entry):
            entered.set()
            await gate.wait()   # hold the first file open until the test releases it

        files = [(1_800_200_100, 44100, True), (1_800_200_200, 4900, True)]
        fake = FakeSync(files, on_pull=hold_first, staging_dir=self.staging_dir)
        orch = self._make_orch(fake)

        orch.set_client(CLIENT)
        orch.set_device(_device())
        connect_task = next(iter(orch._bg_tasks))   # spawns the connect+drain; will block on gate

        await asyncio.wait_for(entered.wait(), timeout=5.0)
        self.assertTrue(orch._draining)             # drain is genuinely in flight

        async def start_capture():
            # The daemon's real start action (subscribe audio, arm the live session). Here we
            # only need to prove it RUNS immediately rather than being stashed by the drain.
            started["while_draining"] = orch._draining
            await asyncio.sleep(0)
            started["done"] = True

        # Dispatched while the drain is blocked on its first file: it must complete now.
        await asyncio.wait_for(start_capture(), timeout=1.0)
        self.assertTrue(started["done"])                 # ran to completion immediately
        self.assertTrue(started["while_draining"])       # ... while the drain was still in flight

        gate.set()   # release the drain; it finishes the rest concurrently
        await asyncio.wait_for(connect_task, timeout=5.0)
        self.assertEqual(sorted(fake.pulled_ts), [1_800_200_100, 1_800_200_200])
        self.assertEqual(self._counts_by_status(), {"ended": 2})


# ------------------------------------------------------------------------------------------
# 4. triggers: reconnect, vitals-cycle (link-up AND files-present), manual
# ------------------------------------------------------------------------------------------

class TriggerTest(_Base):
    async def test_desktop_status_distinguishes_open_file_import_and_disconnect(self):
        fake = FakeSync([(1_800_600_100, 4900, False)], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        orch._client, orch._device, orch._sync = CLIENT, _device(), fake
        def status():
            return json.loads(self.conn.execute(
                "SELECT value FROM meta WHERE key='device.sync_status'").fetchone()[0])
        await orch.manual_drain()
        self.assertEqual(status()["state"], "idle")
        self.assertEqual(status()["files_deferred"], 1)
        self.assertEqual(status()["files_imported"], 0)
        self.assertEqual(status()["waiting_files"], 1)
        # A repeated transfer must retain the reason transcription is waiting.
        orch._draining = True
        orch._state = "syncing"
        orch._last_summary = None
        orch._transfer_progress(2097152)
        self.assertEqual(status()["bytes_received"], 2097152)
        self.assertEqual(status()["waiting_files"], 1)
        self.assertEqual(status()["state"], "syncing")
        orch._draining = False
        fake.close_file(1_800_600_100)
        # Same-size closure is not visible in LIST; reconnect must revalidate it.
        orch._reset_connection_policy()
        await orch.manual_drain()
        self.assertEqual(status()["files_deferred"], 0)
        self.assertEqual(status()["files_imported"], 1)
        self.assertEqual(status()["waiting_files"], 0)
        self.assertEqual(status()["bytes_received"], 0)
        orch._client = None
        await orch.manual_drain()
        self.assertEqual(status()["state"], "error")
        self.assertEqual(status()["error"], "no_device")

    async def test_unchanged_open_file_is_not_downloaded_on_every_check(self):
        ts = 1_800_700_100
        fake = FakeSync([(ts, 4900, False)], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        orch._client, orch._device, orch._sync = CLIENT, _device(), fake
        await orch.manual_drain()
        for _ in range(5):
            await orch.manual_drain()
        self.assertEqual(fake.pulled_ts, [ts])
        self.assertEqual(orch.last_summary.files_deferred, 1)
        self.assertEqual(orch.sync_state, "idle")
        self.assertEqual(self._counts_by_status(), {})
        self.assertIn(ts, fake.present_ts())

    async def test_open_file_cache_invalidates_on_growth_rotation_and_reconnect(self):
        ts, newer = 1_800_700_100, 1_800_700_200
        fake = FakeSync([(ts, 4900, False)], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        await self._connect(orch)
        # Growth permits another READ but must not publish a partial file.
        fake._files = [(ts, 9800, False)]
        await orch.manual_drain()
        self.assertEqual(fake.pulled_ts, [ts, ts])
        self.assertEqual(self._counts_by_status(), {})
        # A new file signals rotation even when the older file size is unchanged.
        fake.close_file(ts)
        fake.add_file(newer, 4900, closed=False)
        await orch.manual_drain()
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assertNotIn(ts, fake.present_ts())
        self.assertIn(newer, fake.present_ts())
        # Reconnect revalidates a same-timestamp, same-size file instead of trusting
        # the old connection's cache (RTC rewind/reboot can reuse that identity).
        fake.close_file(newer)
        orch.set_client(None)
        await self._connect(orch)
        self.assertEqual(self._counts_by_status(), {"ended": 2})
        self.assertEqual(fake.present_ts(), set())
        self.assertEqual(orch.last_summary.files_deferred, 0)

    async def test_metadata_check_keeps_waiting_status_and_list_errors_stay_visible(self):
        ts = 1_800_700_100
        fake = FakeSync([(ts, 4900, False)], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        await self._connect(orch)
        statuses = []
        def observe(_):
            statuses.append(json.loads(self.conn.execute(
                "SELECT value FROM meta WHERE key='device.sync_status'").fetchone()[0]))
        fake._on_list = observe
        await orch.manual_drain()
        self.assertTrue(statuses)
        self.assertTrue(all(s["state"] == "idle" and s["waiting_files"] == 1 for s in statuses))
        fake._list_error = ListError("test listing failed")
        await orch.manual_drain()
        self.assertEqual(orch.sync_state, "error")
        self.assertEqual(fake.pulled_ts, [ts])
        self.assertIn(ts, fake.present_ts())

    async def test_hourly_clock_check_and_retry_schedule_without_real_wait(self):
        fake = FakeSync([], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        calls = []
        async def check(client):
            calls.append(client)
            return orch_mod.rtc_mod.ClockCheck(checked_at=1, verified=True)
        orch._rtc_fn = check
        await self._connect(orch)
        self.assertEqual(len(calls), 1)
        self.assertAlmostEqual(orch._next_clock_check - orch_mod.time.monotonic(), 3600, delta=1)
        orch._last_vitals_t = 0
        await orch.on_vitals_cycle()
        self.assertEqual(len(calls), 1)
        orch._next_clock_check = 0
        orch._last_vitals_t = 0
        orch._draining = True
        await orch.on_vitals_cycle()
        self.assertEqual(len(calls), 1)
        orch._draining = False
        await orch.on_vitals_cycle()
        self.assertEqual(len(calls), 2)
        async def failure(client):
            return orch_mod.rtc_mod.ClockCheck(checked_at=1, error="read failed")
        orch._rtc_fn = failure
        orch._next_clock_check = 0
        orch._last_vitals_t = 0
        await orch.on_vitals_cycle()
        self.assertAlmostEqual(orch._next_clock_check - orch_mod.time.monotonic(), 60, delta=1)

    async def test_clock_correction_invalidates_epoch_before_write_but_keeps_frozen_evidence(self):
        from .test_rtc import ClockClient, NOW
        client = ClockClient(NOW-1000)
        orch = self._make_orch(FakeSync([], staging_dir=self.staging_dir))
        orch._client = client
        self.conn.execute("INSERT INTO meta(key,value) VALUES (?, '1')", (rtc_evidence.M_RTC_VALID,))
        self.conn.execute("INSERT INTO meta(key,value) VALUES ('standby.rtc_evidence.saved','original')")
        with mock.patch.object(orch_mod.rtc_mod.time, 'time', return_value=NOW):
            result = await orch._sync_clock(client)
        self.assertTrue(result.verified)
        self.assertEqual(self.conn.execute("SELECT value FROM meta WHERE key=?", (rtc_evidence.M_RTC_VALID,)).fetchone()[0], '0')
        self.assertEqual(self.conn.execute("SELECT value FROM meta WHERE key='standby.rtc_evidence.saved'").fetchone()[0], 'original')
        status = json.loads(self.conn.execute("SELECT value FROM meta WHERE key='device.clock_status'").fetchone()[0])
        self.assertTrue(status['verified'])

    async def test_manual_drain_waits_for_clock_check_to_finish(self):
        fake = FakeSync([], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        orch._client, orch._device, orch._sync = CLIENT, _device(), fake
        entered, release = asyncio.Event(), asyncio.Event()
        async def check(client):
            entered.set()
            await release.wait()
        orch._rtc_fn = check
        clock_task = asyncio.create_task(orch._check_clock(CLIENT))
        await entered.wait()
        drain_task = asyncio.create_task(orch.manual_drain())
        await asyncio.sleep(0)
        self.assertEqual(fake.list_calls, 0)
        release.set()
        await asyncio.gather(clock_task, drain_task)
        self.assertGreater(fake.list_calls, 0)

    async def test_reconnect_auto_drain_publishes_all(self):
        files = [(1_800_300_100, 4900, True),
                 (1_800_300_200, 44100, True),
                 (1_800_300_300, 9800, True)]
        fake = FakeSync(files, staging_dir=self.staging_dir)
        orch = self._make_orch(fake)

        await self._connect(orch)

        self.assertEqual(sorted(fake.pulled_ts),
                         [1_800_300_100, 1_800_300_200, 1_800_300_300])
        self.assertEqual(orch.sync_state, "idle")
        self.assertEqual(self._counts_by_status(), {"ended": 3})

    async def test_vitals_cycle_triggers_drain_on_link_up_and_files_present(self):
        """The periodic heartbeat drains a files-present device with NO capture gate. After the
        reconnect drain empties the device, a NEW file appearing is picked up on the next vitals
        cycle -- the property the incident violated (a files-present device is always drained)."""
        fake = FakeSync([(1_800_400_100, 4900, True)], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)

        await self._connect(orch)                       # reconnect drain empties the device
        self.assertEqual(self._counts_by_status(), {"ended": 1})

        # A new offline file lands on the device after the reconnect drain.
        fake.add_file(1_800_400_200, 8800, True)
        orch._last_vitals_t = 0.0                        # bypass the inter-read throttle
        await orch.on_vitals_cycle()                     # link-up AND files-present -> drain

        self.assertIn(1_800_400_200, fake.pulled_ts)
        self.assertEqual(self._counts_by_status(), {"ended": 2})

    async def test_vitals_cycle_does_not_drain_empty_device(self):
        """files-present is a real conjunct: an empty device is read for vitals but NOT drained."""
        fake = FakeSync([], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)

        await self._connect(orch)                        # nothing to drain (empty)
        orch._last_vitals_t = 0.0
        await orch.on_vitals_cycle()

        self.assertEqual(fake.pulled_ts, [])             # never pulled: no files present
        self.assertIn("storage_files", orch.vitals)      # but vitals WERE read (link-up)
        self.assertEqual(orch.vitals["storage_files"], 0)

    async def test_vitals_cycle_is_a_noop_with_no_link(self):
        fake = FakeSync([(1_800_500_100, 4900, True)], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        # No set_client: link is down.
        await orch.on_vitals_cycle()
        self.assertEqual(fake.pulled_ts, [])
        self.assertEqual(orch.sync_state, "idle")

    async def test_manual_drain_trigger(self):
        fake = FakeSync([(1_800_600_100, 4900, True)], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        # Wire the link WITHOUT the reconnect auto-drain: set state directly via the seams,
        # then call manual_drain (the sync_now surface).
        orch._client = CLIENT
        orch._device = _device()
        orch._sync = fake

        await orch.manual_drain()

        self.assertEqual(fake.pulled_ts, [1_800_600_100])
        self.assertEqual(self._counts_by_status(), {"ended": 1})


# ------------------------------------------------------------------------------------------
# 5. ported policy: cancel, ring-era unsupported, boot-GC preparing, dedup across a cancel
# ------------------------------------------------------------------------------------------

class PortedPolicyTest(_Base):
    async def test_cancel_stops_between_files_and_dedup_single_publish(self):
        files = [(1_800_700_100, 44100, True),
                 (1_800_700_200, 4900, True)]   # smallest -> pulled first (L15), then cancel

        def cancel_after_pull(_entry):
            self.orch.request_cancel()   # fires at the should_continue boundary

        fake = FakeSync(files, on_pull=cancel_after_pull, staging_dir=self.staging_dir)
        orch = self._make_orch(fake)

        await self._connect(orch)

        self.assertEqual(fake.pulled_ts, [1_800_700_200])   # larger file never consumed
        self.assertGreaterEqual(fake.stop_called, 1)        # STOP (0x03) sent on cancel
        self.assertEqual(orch.sync_state, "idle")
        self.assertEqual(self._counts_by_status(), {"ended": 1})

        # A fresh drain pulls the preserved file; dedup keeps the first from re-publishing.
        await orch.request_drain("manual")
        self.assertEqual(sorted(fake.pulled_ts), [1_800_700_100, 1_800_700_200])
        self.assertEqual(self._counts_by_status(), {"ended": 2})   # exactly one each

    async def test_ring_era_is_sticky_unsupported(self):
        fake = FakeSync([], list_error=ProtocolEraError("2-byte typed ack"))
        orch = self._make_orch(fake)

        await self._connect(orch)
        self.assertEqual(orch.sync_state, "unsupported")
        self.assertEqual(fake.list_calls, 1)

        await orch.request_drain("manual")   # sticky: must not touch the device again
        self.assertEqual(fake.list_calls, 1)
        self.assertEqual(orch.sync_state, "unsupported")

    async def test_not_ready_enters_preparing(self):
        fake = FakeSync([], list_error=StorageNotReadyError("SD worker busy"))
        orch = self._make_orch(fake, prepare_backoff_base_s=10.0)

        await self._connect(orch)
        self.assertEqual(orch.sync_state, "preparing")
        self.assertEqual(orch._prepare_attempt, 1)

    async def test_not_ready_is_reported_to_the_storage_guard(self):
        """Gate 1 B. Before this, the guard's four state recorders had ZERO production
        callers -- grep confirmed it -- so `health` was permanently HEALTHY, WEDGED was
        unreachable and sync suppression was dead code. The guard reads meta and never
        touches the device, so the drain layer is the only thing that can tell it what
        the device actually said.
        """
        fake = FakeSync([], list_error=StorageNotReadyError("SD worker busy"))
        orch = self._make_orch(fake, prepare_backoff_base_s=10.0)

        await self._connect(orch)

        document = json.loads(
            self.conn.execute(
                "SELECT value FROM meta WHERE key=?",
                (storage_guard.M_WEDGE_SUSPECT,),
            ).fetchone()["value"]
        )
        self.assertIn("storage_not_ready", document["signals"])

    async def test_a_drain_that_published_reports_success_to_the_guard(self):
        fake = FakeSync([(1_700_000_500, 4096, True)])
        orch = self._make_orch(fake)

        await self._connect(orch)

        self.assertEqual(orch.sync_state, "idle")
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT value FROM meta WHERE key=?",
                (storage_guard.M_LAST_DRAIN_OK_AT,),
            ).fetchone(),
            "a drain that published files is the authoritative drain-success signal",
        )

    async def test_a_drain_that_published_nothing_reports_no_success(self):
        """An empty run is not evidence that draining works, so it must not clear the
        alarm -- which is exactly the state the 2026-07-14 fill sat in for a week."""
        fake = FakeSync([])
        orch = self._make_orch(fake)

        await self._connect(orch)

        self.assertIsNone(
            self.conn.execute(
                "SELECT value FROM meta WHERE key=?",
                (storage_guard.M_LAST_DRAIN_OK_AT,),
            ).fetchone()
        )

    async def test_publish_freezes_this_connects_rtc_evidence_against_the_file(self):
        """The producer half of FR-57's evidence contract, which had NO test.

        Stubbing this writer out left all 792 tests green: every ambient test hand-wrote
        the evidence row itself, so nothing asserted that publish_file produces it, in
        that shape, in the publication transaction. A regression here would silently stop
        FR-57 firing in production while the suite stayed green.
        """
        from escuchito_core.capture.device_sync import pipeline as pipeline_mod

        for key, value in (
            ("standby.rtc_delta_s", "105000"),
            ("standby.device_rtc", "1700000000"),
            ("standby.rtc_valid", "1"),
        ):
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        file_ts = 1_700_000_900
        self.assertIsNotNone(
            publish_file(self.conn, self.media_dir, _device(), _frames(2), file_ts)
        )

        row = self.conn.execute(
            "SELECT value FROM meta WHERE key=?",
            (rtc_evidence.rtc_evidence_key(f"offline-default-{file_ts}"),),
        ).fetchone()
        self.assertIsNotNone(row, "publish must freeze evidence for the file it commits")
        self.assertEqual(
            json.loads(row["value"]),
            {"device_id": "default", "delta_s": 105000, "device_rtc": 1700000000},
        )

    async def test_publish_freezes_no_evidence_when_the_rtc_is_untrusted(self):
        """rtc_valid=0 must produce NO row, so FR-57 declines rather than guesses."""
        from escuchito_core.capture.device_sync import pipeline as pipeline_mod

        for key, value in (
            ("standby.rtc_delta_s", "105000"),
            ("standby.device_rtc", "5"),
            ("standby.rtc_valid", "0"),
        ):
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        file_ts = 1_700_000_950
        publish_file(self.conn, self.media_dir, _device(), _frames(2), file_ts)

        self.assertIsNone(
            self.conn.execute(
                "SELECT value FROM meta WHERE key=?",
                (rtc_evidence.rtc_evidence_key(f"offline-default-{file_ts}"),),
            ).fetchone()
        )

    async def test_a_retryable_stall_does_not_arm_the_terminal_timeout_latch(self):
        """A LIST stall must NOT latch the guard degraded. Pins a deliberate omission.

        An earlier fix wired `latch_command_timeout` to this handler, reasoning that a
        stall is the firmware in-flight-latch signature. But the PullStalledError that
        reaches the orchestrator is a LIST stall -- documented retryable, everyday cause
        being the user walking out of BLE range -- while the latch is terminal: it makes
        StorageGuard take the suppression branch, `record_drain_success` never clears it
        (it pops only storage_not_ready), and `clear_wedge_suspect_after_reboot` has no
        callers. One range-loss therefore killed the FR-56 forced drain for good, the
        device filled, and per L10 a full LittleFS wedges the SD worker so every
        recording on it becomes unrecoverable.

        Without this test the same wiring goes back in on the same plausible reasoning.
        """
        fake = FakeSync([], list_error=PullStalledError("no notify within 10s"))
        orch = self._make_orch(fake)

        await self._connect(orch)

        self.assertEqual(orch.sync_state, "error")
        self.assertIsNone(
            self.conn.execute(
                "SELECT value FROM meta WHERE key=?",
                (storage_guard.M_WEDGE_SUSPECT,),
            ).fetchone(),
            "a retryable stall must not arm an unclearable terminal latch",
        )
        # And the guard must still be willing to ask for a drain afterwards.
        set_meta = self.conn.execute
        set_meta(
            "INSERT INTO meta (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (storage_guard.M_STORAGE_FILES, "47"),
        )
        result = storage_guard.StorageGuard(self.conn).tick()
        self.assertEqual(result.health, storage_guard.HEALTHY)
        self.assertIsNotNone(
            result.sync_enqueued, "the pressure remedy must remain reachable"
        )

    async def test_cap_warning_when_nearly_full(self):
        fake = FakeSync([], read_status_used=int(0.95 * MAX_STORAGE_BYTES))
        orch = self._make_orch(fake)

        with self.assertLogs("escuchito_core.capture.device_sync.orchestrator", level="WARNING") as cm:
            await self._connect(orch)

        self.assertTrue(any("full" in line for line in cm.output))
        self.assertEqual(orch.sync_state, "idle")


# ------------------------------------------------------------------------------------------
# 6. storage_sync hardening: zero-notification hang (Fix 2) + firmware-error-as-empty (Fix 3)
# ------------------------------------------------------------------------------------------

class _SilentClient:
    """A connected client whose command writes SUCCEED but that NEVER notifies back. Models a
    firmware/link fault where the drain would otherwise hang forever waiting on the reply."""

    async def start_notify(self, char, cb):
        self._cb = cb

    async def write_gatt_char(self, char, data, response=True):
        return None   # accepts the command, delivers no notification

    async def stop_notify(self, char):
        return None

    async def read_gatt_char(self, char):
        return b"\x00" * 16


class _ScriptedClient:
    """A connected client that answers CMD_LIST with a single listed entry and CMD_READ with one
    bare firmware status byte (e.g. FILE_NOT_FOUND). Drives the real StorageSync/drain path."""

    def __init__(self, entries, read_status_byte):
        self._entries = entries               # list of (file_ts, size)
        self._read_status_byte = read_status_byte
        self._cb = None

    async def start_notify(self, char, cb):
        self._cb = cb

    async def write_gatt_char(self, char, data, response=True):
        cmd = data[0]
        if cmd == p.CMD_LIST:
            buf = bytearray([len(self._entries)])
            for ts, size in self._entries:
                buf += struct.pack(">II", ts, size)
            self._cb(char, bytearray(buf))
        elif cmd == p.CMD_READ:
            self._cb(char, bytearray([self._read_status_byte]))   # status-only, zero data blocks
        # CMD_STOP: accept silently.

    async def stop_notify(self, char):
        return None

    async def read_gatt_char(self, char):
        return b"\x00" * 16


class StorageSyncStallGuardTest(unittest.IsolatedAsyncioTestCase):
    """Fix 2: a READ or a LIST that never notifies must raise the typed retryable PullStalledError
    within the ABSOLUTE response deadline, not hang the drain (which would pin _draining forever)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.staging_dir = Path(self._tmp.name) / "staging"
        self.staging_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    async def test_read_with_zero_notifications_raises_pullstalled_within_deadline(self):
        sync = StorageSync(_SilentClient(), self.staging_dir, identity=_device, poll_interval_s=0.02)
        entry = FileEntry(index=0, file_ts=1_950_000_100, size=1000)

        t0 = time.monotonic()
        with self.assertRaises(PullStalledError):
            # Wrapped in an OUTER wait_for far larger than the internal deadline: if the internal
            # deadline failed to fire, this would raise TimeoutError (a different type) and the test
            # would fail, proving the typed error comes from the deadline, not the outer bound.
            await asyncio.wait_for(
                sync.pull_file(entry, stall_timeout_s=10.0, first_notify_deadline_s=0.1),
                timeout=3.0,
            )
        self.assertLess(time.monotonic() - t0, 1.0)   # fired on the 0.1s deadline, not the 3s bound
        # RD-6: the (empty) staging file is preserved for the retry, never silently dropped.
        self.assertTrue((self.staging_dir / f"pull-default-{entry.file_ts}.blocks").exists())

    async def test_list_with_zero_notifications_raises_pullstalled_within_deadline(self):
        sync = StorageSync(_SilentClient(), self.staging_dir, identity=_device, list_response_deadline_s=0.1)

        t0 = time.monotonic()
        with self.assertRaises(PullStalledError):
            await asyncio.wait_for(sync.list_files(), timeout=3.0)
        self.assertLess(time.monotonic() - t0, 1.0)   # fired on the 0.1s deadline, not the 3s bound


class StorageSyncFirmwareErrorTest(_Base):
    """Fix 3: a firmware error status on a READ is a FAILED pull, never a clean empty pull that
    gets published and dedup-marked (which would lose the audio)."""

    async def test_file_not_found_on_short_file_fails_and_is_not_dedup_marked(self):
        # A ~1000-byte listed file (deficit fits inside the 4 KB short-read slack) whose READ
        # returns FILE_NOT_FOUND. Old code logged the status and returned a zero-frame PullResult
        # that drain published + dedup-marked. Now it is a typed failed pull, staging preserved,
        # and the file_ts is left RETRYABLE.
        file_ts = 1_960_000_100
        client = _ScriptedClient([(file_ts, 1000)], read_status_byte=7)  # 7 == FILE_NOT_FOUND
        sync = StorageSync(client, self.staging_dir, identity=_device, poll_interval_s=0.02)

        summary = await drain(sync, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())

        self.assertEqual(summary.stopped_reason, "incomplete")
        self.assertEqual(summary.files_published, 0)
        self.assertEqual(self._counts_by_status(), {})                 # nothing published
        self.assertNotIn(file_ts, synced_file_ts_set(self.conn))       # NOT dedup-marked (retryable)
        self.assertTrue((self.staging_dir / f"pull-default-{file_ts}.blocks").exists())  # staging preserved

    async def test_direct_pull_file_not_found_raises_pullincomplete(self):
        # The unit-level assertion: pull_file itself raises the typed PullIncompleteError on a
        # status-only firmware error, BEFORE the size-slack tolerance can mask it.
        file_ts = 1_960_000_200
        client = _ScriptedClient([(file_ts, 1000)], read_status_byte=8)  # 8 == INDEX_OUT_OF_RANGE
        sync = StorageSync(client, self.staging_dir, identity=_device, poll_interval_s=0.02)
        entry = FileEntry(index=0, file_ts=file_ts, size=1000)

        with self.assertRaises(PullIncompleteError):
            await sync.pull_file(entry)
        self.assertTrue((self.staging_dir / f"pull-default-{file_ts}.blocks").exists())


# ------------------------------------------------------------------------------------------
# 7. LIST-error-as-empty-listing (re-gate Fix 1): a non-OK LIST must NOT read as an empty list
# ------------------------------------------------------------------------------------------

class _ListStatusClient:
    """Answers CMD_LIST with a single bare status byte (e.g. STATUS_OK or STATUS_LIST_ERROR)."""

    def __init__(self, status_byte):
        self._status = status_byte
        self._cb = None

    async def start_notify(self, char, cb):
        self._cb = cb

    async def write_gatt_char(self, char, data, response=True):
        if data[0] == p.CMD_LIST:
            self._cb(char, bytearray([self._status]))
        # CMD_STOP: accept silently.

    async def stop_notify(self, char):
        return None

    async def read_gatt_char(self, char):
        return b"\x00" * 16


class _ActiveThenListErrorClient:
    """CMD_LIST #1 returns one healthy entry; CMD_READ streams a valid one-block file + EOF (the
    pull SUCCEEDS); CMD_LIST #2 -- the drain's closure CONFIRMATION -- returns a bare 0xff
    STATUS_LIST_ERROR. Models the re-gate hole: the errored confirmation must NOT be read as
    'file closed and deleted' and publish the partial snapshot of a still-active file."""

    def __init__(self, file_ts, size, block):
        self._file_ts = file_ts
        self._size = size
        self._block = block
        self._list_calls = 0
        self._cb = None

    async def start_notify(self, char, cb):
        self._cb = cb

    async def write_gatt_char(self, char, data, response=True):
        cmd = data[0]
        if cmd == p.CMD_LIST:
            self._list_calls += 1
            if self._list_calls == 1:
                buf = bytearray([1]) + struct.pack(">II", self._file_ts, self._size)
                self._cb(char, bytearray(buf))
            else:
                self._cb(char, bytearray([p.STATUS_LIST_ERROR]))  # 0xff on the confirmation LIST
        elif cmd == p.CMD_READ:
            notify = struct.pack(">I", self._file_ts) + bytes(self._block)
            self._cb(char, bytearray(notify))       # one data notify (header + 440B block)
            self._cb(char, bytearray([p.EOF_MARKER]))  # then EOF -> a clean, complete pull
        # CMD_STOP: accept silently.

    async def stop_notify(self, char):
        return None

    async def read_gatt_char(self, char):
        return b"\x00" * 16


class StorageSyncListErrorTest(_Base):
    """Fix 1 (re-gate): list_files raises the typed retryable ListError on a non-OK LIST status;
    only STATUS_OK (count 0) is an authoritative empty listing."""

    async def test_list_files_raises_on_legacy_error_status(self):
        sync = StorageSync(_ListStatusClient(p.STATUS_LIST_ERROR), self.staging_dir, identity=_device)
        with self.assertRaises(ListError):
            await sync.list_files()

    async def test_list_files_ok_status_is_authoritative_empty(self):
        sync = StorageSync(_ListStatusClient(p.STATUS_OK), self.staging_dir, identity=_device)
        self.assertEqual(await sync.list_files(), [])   # OK == count 0 is the ONLY empty listing

    async def test_confirmation_list_error_does_not_publish_active_file(self):
        """The incident-class regression: an active READ that SUCCEEDS followed by a 0xff
        confirmation LIST must NOT publish, NOT dedup-mark, and NOT delete staging -- the file
        stays retryable. Old behaviour flattened 0xff into [], read the absence as deletion, and
        published + dedup-keyed the partial snapshot of the still-active file (the 2026-07-14 fill)."""
        file_ts = 1_970_000_100
        block = bytearray(440)
        block[0] = 3
        block[1:4] = b"abc"     # frame 1
        block[4] = 2
        block[5:7] = b"de"      # frame 2; remainder zero-padded
        client = _ActiveThenListErrorClient(file_ts, 440, block)
        sync = StorageSync(client, self.staging_dir, identity=_device, poll_interval_s=0.02)

        with self.assertRaises(ListError):
            await drain(sync, self.conn, self.media_dir, _device(), stalled_reads=StalledReads())

        self.assertEqual(self._counts_by_status(), {})                 # NOTHING published
        self.assertNotIn(file_ts, synced_file_ts_set(self.conn))       # NOT dedup-marked (retryable)
        self.assertTrue((self.staging_dir / f"pull-default-{file_ts}.blocks").exists())  # staging kept
        self.assertEqual(client._list_calls, 2)                        # initial + confirmation


# ------------------------------------------------------------------------------------------
# 8. cleanup-hang guard (re-gate Fix 3): a hung STOP / stop_notify never delays PullStalledError
# ------------------------------------------------------------------------------------------

class _StopHangsClient:
    """A READ that NEVER notifies (forces the stall path); the post-stall CMD_STOP write then HANGS
    forever. The bounded per-op timeout must still let PullStalledError surface promptly."""

    async def start_notify(self, char, cb):
        self._cb = cb

    async def write_gatt_char(self, char, data, response=True):
        if data[0] == p.CMD_STOP:
            await asyncio.Event().wait()   # never set -> hangs; cancellable by the per-op timeout
        return None                        # CMD_READ accepted, delivers no notification

    async def stop_notify(self, char):
        return None

    async def read_gatt_char(self, char):
        return b"\x00" * 16


class _StopNotifyHangsClient:
    """A READ that never notifies; CMD_STOP returns fine; the UNSUBSCRIBE (stop_notify) HANGS
    forever. Independently exercises the second cleanup op's bound."""

    async def start_notify(self, char, cb):
        self._cb = cb

    async def write_gatt_char(self, char, data, response=True):
        return None

    async def stop_notify(self, char):
        await asyncio.Event().wait()   # never set -> hangs; cancellable by the per-op timeout

    async def read_gatt_char(self, char):
        return b"\x00" * 16


class StorageSyncCleanupTimeoutTest(unittest.IsolatedAsyncioTestCase):
    """Fix 3 (re-gate): after a response-deadline stall, a hung CMD_STOP or stop_notify during
    cleanup must NOT delay surfacing the typed PullStalledError. Each BLE op is bounded, so the
    error fires within a small, per-op-bounded time -- NOT the large outer wait_for bound (which
    would prove the drain hung and pinned _draining forever)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.staging_dir = Path(self._tmp.name) / "staging"
        self.staging_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    async def test_hung_stop_write_still_surfaces_pullstalled_promptly(self):
        sync = StorageSync(_StopHangsClient(), self.staging_dir, identity=_device,
                           poll_interval_s=0.02, ble_op_timeout_s=0.05)
        entry = FileEntry(index=0, file_ts=1_951_000_100, size=1000)

        t0 = time.monotonic()
        with self.assertRaises(PullStalledError):
            await asyncio.wait_for(
                sync.pull_file(entry, stall_timeout_s=10.0, first_notify_deadline_s=0.1),
                timeout=3.0,   # far larger than the internal bounds: elapsed << this proves the fix
            )
        self.assertLess(time.monotonic() - t0, 1.0)   # bounded per-op cleanup, not the 3s outer bound
        self.assertTrue((self.staging_dir / f"pull-default-{entry.file_ts}.blocks").exists())

    async def test_hung_stop_notify_still_surfaces_pullstalled_promptly(self):
        sync = StorageSync(_StopNotifyHangsClient(), self.staging_dir, identity=_device,
                           poll_interval_s=0.02, ble_op_timeout_s=0.05)
        entry = FileEntry(index=0, file_ts=1_951_000_200, size=1000)

        t0 = time.monotonic()
        with self.assertRaises(PullStalledError):
            await asyncio.wait_for(
                sync.pull_file(entry, stall_timeout_s=10.0, first_notify_deadline_s=0.1),
                timeout=3.0,
            )
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertTrue((self.staging_dir / f"pull-default-{entry.file_ts}.blocks").exists())


# ------------------------------------------------------------------------------------------
# 9. crash-recovery: the durable unresolved-pull manifest + reconcile (re-gate finding #2)
# ------------------------------------------------------------------------------------------

class ReconcileRecoveryTest(_Base):
    """The stranded-bytes hole the round-2 fix left open: a destructive READ completes, then the
    confirmation LIST (or the publish) FAILS. The round-2 fix correctly does not publish -- but the
    pulled bytes are then stranded (the device no longer lists the file). The durable marker +
    reconcile recover them with no data loss, and never double-publish or publish a partial."""

    def _paths(self, file_ts):
        staged = self.staging_dir / f"pull-default-{file_ts}.blocks"
        return staged, marker_path_for(staged)

    async def _strand(self, file_ts, frames, *, size=440):
        """Drive a real drain whose CONFIRMATION list fails after a successful destructive READ,
        leaving the staged bytes + marker on disk (nothing published/dedup-marked)."""
        fake = FakeSync(
            [(file_ts, size, True)], staging_dir=self.staging_dir, real_staging=True,
            frames_by_ts={file_ts: frames},
            list_error=ListError("0xff on confirmation"), list_error_on_call=2,
        )
        with self.assertRaises(ListError):
            await drain(fake, self.conn, self.media_dir, _device(), stalled_reads=StalledReads())
        return fake

    async def test_confirmation_list_failure_strands_then_reconcile_recovers(self):
        file_ts = 2_000_000_100
        frames = _frames(4)
        staged, marker = self._paths(file_ts)

        await self._strand(file_ts, frames)

        # Round-2 behaviour holds: nothing published/dedup-marked, but the bytes + marker persist.
        self.assertEqual(self._counts_by_status(), {})
        self.assertNotIn(file_ts, synced_file_ts_set(self.conn))
        self.assertTrue(staged.exists())
        self.assertTrue(marker.exists())

        # A LATER reconcile whose authoritative LIST shows the file GONE recovers the stranded bytes.
        recon_sync = FakeSync([], staging_dir=self.staging_dir)   # device lists nothing -> absent
        summary = await reconcile(
            recon_sync, self.conn, self.media_dir, self.staging_dir, _device())

        self.assertIsInstance(summary, ReconcileSummary)
        self.assertEqual(summary.recovered, 1)
        self.assertEqual(self._counts_by_status(), {"ended": 1})     # recovered as an offline session
        self.assertIn(file_ts, synced_file_ts_set(self.conn))        # now dedup-marked
        self.assertFalse(staged.exists())                            # staged cleaned
        self.assertFalse(marker.exists())                            # marker cleared
        # The published container holds EXACTLY the stranded frames (no data loss, no truncation).
        seg = self.conn.execute(
            "SELECT media_path, frame_count FROM segments").fetchone()
        self.assertEqual(seg["frame_count"], len(frames))
        _info, frame_iter = read_frames(Path(seg["media_path"]))
        self.assertEqual(list(frame_iter), frames)

    async def test_crash_after_read_before_marker_finalize_recovers_from_pull_intent(self):
        """A crash after destructive READ but before size/hash finalization must leave the
        pre-READ intent marker, so reconcile can use authoritative device absence to recover
        the completed staging file instead of stranding its only copy."""
        file_ts = 2_000_000_150
        frames = _frames(4)
        staged, marker = self._paths(file_ts)
        fake = FakeSync(
            [(file_ts, 440, True)], staging_dir=self.staging_dir, real_staging=True,
            frames_by_ts={file_ts: frames},
        )

        with mock.patch.object(
            pipeline_mod, "write_pending_marker",
            side_effect=RuntimeError("simulated crash before marker finalize"),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                await drain(fake, self.conn, self.media_dir, _device(),
                            stalled_reads=StalledReads())

        self.assertNotIn(file_ts, fake.present_ts())                 # READ consumed device copy
        self.assertTrue(staged.exists())                            # only audio copy survived
        self.assertTrue(marker.exists())                            # pre-READ intent is discoverable
        payload = json.loads(marker.read_text(encoding="utf-8"))
        self.assertEqual(payload["state"], "intent")                # not falsely finalized
        self.assertEqual(self._counts_by_status(), {})              # publish never ran

        summary = await reconcile(
            FakeSync([], staging_dir=self.staging_dir),
            self.conn, self.media_dir, self.staging_dir, _device(),
        )

        self.assertEqual(summary.recovered, 1)
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assertFalse(staged.exists())
        self.assertFalse(marker.exists())
        seg = self.conn.execute(
            "SELECT media_path, frame_count FROM segments"
        ).fetchone()
        self.assertEqual(seg["frame_count"], len(frames))
        _info, frame_iter = read_frames(Path(seg["media_path"]))
        self.assertEqual(list(frame_iter), frames)

    async def test_publish_crash_rolls_back_pair_and_repairs_legacy_orphan(self):
        """Abort the segment INSERT after the session INSERT. The explicit transaction must
        roll both back and leave staged recovery material. A pre-fix orphan session is then
        seeded to prove the UUID precheck repairs it instead of falsely dedup-suppressing it."""
        file_ts = 2_000_000_175
        frames = _frames(4)
        staged, marker = self._paths(file_ts)
        staged.write_bytes(_encode_blocks(frames))
        write_pending_marker(staged, device_id="default", file_ts=file_ts)
        self.conn.execute(
            "CREATE TRIGGER simulate_segment_insert_crash "
            "BEFORE INSERT ON segments WHEN NEW.source='omi_offline' "
            "BEGIN SELECT RAISE(ABORT, 'simulated crash between inserts'); END"
        )

        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated crash"):
            await reconcile(
                FakeSync([], staging_dir=self.staging_dir),
                self.conn, self.media_dir, self.staging_dir, _device(),
            )

        file_uuid = f"offline-default-{file_ts}"
        self.assertIsNone(
            self.conn.execute("SELECT id FROM sessions WHERE uuid=?", (file_uuid,)).fetchone()
        )                                                               # session INSERT rolled back
        self.assertTrue(staged.exists() and marker.exists())             # recovery not discarded
        self.conn.execute("DROP TRIGGER simulate_segment_insert_crash")

        # Model a database produced by the old autocommit code: the deterministic session UUID
        # survived a crash, but its segment did not. The precheck must repair this projection.
        now_iso = datetime.now().astimezone().isoformat()
        started_iso = datetime.fromtimestamp(file_ts).astimezone().isoformat()
        cur = self.conn.execute(
            "INSERT INTO sessions "
            "(uuid, kind, status, live_state, started_at, ended_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (file_uuid, "offline", "ended", None, started_iso, started_iso, now_iso, now_iso),
        )
        orphan_session_id = int(cur.lastrowid)

        summary = await reconcile(
            FakeSync([], staging_dir=self.staging_dir),
            self.conn, self.media_dir, self.staging_dir, _device(),
        )

        self.assertEqual(summary.recovered, 1)                          # repair, not dedup no-op
        segments = self.conn.execute(
            "SELECT media_path FROM segments WHERE session_id=?", (orphan_session_id,)
        ).fetchall()
        self.assertEqual(len(segments), 1)
        self.assertTrue(Path(segments[0]["media_path"]).is_file())      # complete durable projection
        self.assertFalse(staged.exists())                               # cleanup only after repair
        self.assertFalse(marker.exists())

    async def test_reconcile_discards_staged_when_file_still_present(self):
        """The staged copy is of a file that was actually STILL ACTIVE (not deleted). Reconcile
        must DISCARD staged + marker and NEVER publish a partial -- the complete file is re-pulled
        once it closes."""
        file_ts = 2_000_000_200
        frames = _frames(3)
        staged, marker = self._paths(file_ts)

        await self._strand(file_ts, frames)
        self.assertTrue(staged.exists() and marker.exists())

        # Reconcile's authoritative LIST shows the file STILL PRESENT (it was active all along).
        recon_sync = FakeSync([(file_ts, 440, False)], staging_dir=self.staging_dir)
        summary = await reconcile(
            recon_sync, self.conn, self.media_dir, self.staging_dir, _device())

        self.assertEqual(summary.discarded, 1)
        self.assertEqual(summary.recovered, 0)
        self.assertEqual(self._counts_by_status(), {})               # NO phantom publish
        self.assertNotIn(file_ts, synced_file_ts_set(self.conn))     # never dedup-marked
        self.assertFalse(staged.exists())                            # partial discarded
        self.assertFalse(marker.exists())

    async def test_successful_pull_writes_then_clears_marker_no_residue(self):
        """A normal successful drain writes the marker DURING the confirm window, then clears it on
        publish -- leaving no staged/marker/tmp residue behind."""
        file_ts = 2_000_000_300
        staged, marker = self._paths(file_ts)
        seen = {}

        def check(call_n):
            # call 1 = drain's initial LIST; call 2 = the confirmation LIST (after pull + marker).
            if call_n == 2:
                seen["marker_present_at_confirm"] = marker.exists()

        fake = FakeSync([(file_ts, 440, True)], staging_dir=self.staging_dir,
                        real_staging=True, on_list=check)
        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())

        self.assertEqual(summary.files_published, 1)
        self.assertTrue(seen.get("marker_present_at_confirm"))       # marker existed pre-confirm
        self.assertFalse(staged.exists())                            # cleared on success
        self.assertFalse(marker.exists())
        self.assertEqual(list(self.staging_dir.glob("*.blocks")), [])
        self.assertEqual(list(self.staging_dir.glob("*.pending.json")), [])
        self.assertEqual(list(self.staging_dir.glob("*.tmp")), [])

    async def test_reconcile_twice_does_not_double_publish(self):
        """Idempotency: after recovery, a crash that LEFT the marker + staged in place (resolve
        interrupted before cleanup) must re-resolve via dedup, never creating a second session."""
        file_ts = 2_000_000_400
        frames = _frames(5)
        staged, marker = self._paths(file_ts)

        await self._strand(file_ts, frames)
        recon_sync = FakeSync([], staging_dir=self.staging_dir)

        first = await reconcile(
            recon_sync, self.conn, self.media_dir, self.staging_dir, _device())
        self.assertEqual(first.recovered, 1)
        self.assertEqual(self._counts_by_status(), {"ended": 1})

        # Simulate a crash mid-cleanup: the publish committed (autocommit) but the marker + staged
        # were not removed. Re-create them for the SAME already-published file_ts.
        staged.write_bytes(_encode_blocks(frames))
        write_pending_marker(staged, device_id="default", file_ts=file_ts)

        second = await reconcile(
            recon_sync, self.conn, self.media_dir, self.staging_dir, _device())
        self.assertEqual(second.recovered, 0)                        # nothing new recovered
        self.assertEqual(second.already_resolved, 1)                 # publish_file dedup no-op
        self.assertEqual(self._counts_by_status(), {"ended": 1})     # STILL exactly one session
        self.assertFalse(staged.exists())                            # cleaned after the dedup no-op
        self.assertFalse(marker.exists())

    async def test_reconcile_no_markers_does_not_touch_device(self):
        """With no markers, reconcile returns without a spurious device LIST (the common-path
        no-op that keeps it free to call at every drain start)."""
        recon_sync = FakeSync([(2_000_000_500, 440, True)], staging_dir=self.staging_dir)
        summary = await reconcile(
            recon_sync, self.conn, self.media_dir, self.staging_dir, _device())
        self.assertEqual(summary.examined, 0)
        self.assertEqual(recon_sync.list_calls, 0)                   # device never listed

    async def test_reconcile_leaves_markers_when_list_unavailable(self):
        """A non-authoritative / stalled confirmation LIST during reconcile must LEAVE every marker
        (never guess a file's absence from an error) so the next pass retries."""
        file_ts = 2_000_000_600
        frames = _frames(3)
        staged, marker = self._paths(file_ts)
        await self._strand(file_ts, frames)

        recon_sync = FakeSync([], staging_dir=self.staging_dir,
                              list_error=ListError("still erroring"))
        summary = await reconcile(
            recon_sync, self.conn, self.media_dir, self.staging_dir, _device())

        self.assertTrue(summary.list_unavailable)
        self.assertEqual(summary.recovered, 0)
        self.assertTrue(staged.exists())                             # left for retry
        self.assertTrue(marker.exists())
        self.assertEqual(self._counts_by_status(), {})

    async def test_reconcile_skips_other_device_marker(self):
        """A marker owned by a DIFFERENT device_id is left untouched (only that device's
        authoritative LIST can confirm it) -- the multi-device correctness guard."""
        file_ts = 2_000_000_700
        staged = self.staging_dir / f"pull-default-{file_ts}.blocks"
        staged.write_bytes(_encode_blocks(_frames(3)))
        marker = write_pending_marker(staged, device_id="device-b", file_ts=file_ts)

        recon_sync = FakeSync([], staging_dir=self.staging_dir)
        summary = await reconcile(
            recon_sync, self.conn, self.media_dir, self.staging_dir, _device(),
            device_id="device-a")

        self.assertEqual(summary.skipped_other_device, 1)
        self.assertEqual(recon_sync.list_calls, 0)                   # no device LIST for a foreign marker
        self.assertTrue(staged.exists() and marker.exists())         # left for device-b


class OrchestratorReconcileWiringTest(_Base):
    """The orchestrator heals a stranded pull at DRAIN START (and exposes it as a startup hook)."""

    async def test_drain_start_reconciles_a_stranded_pull(self):
        # Pre-seed a stranded pull (staged bytes + marker) as a prior crashed drain would leave.
        file_ts = 2_100_000_100
        frames = _frames(4)
        staged = self.staging_dir / f"pull-default-{file_ts}.blocks"
        staged.write_bytes(_encode_blocks(frames))
        write_pending_marker(staged, device_id="default", file_ts=file_ts)

        # A fresh connection whose device no longer lists that file (it was deleted on the READ that
        # stranded it). The reconnect drain runs reconcile FIRST -> the stranded bytes are recovered.
        fake = FakeSync([], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        await self._connect(orch)

        self.assertEqual(self._counts_by_status(), {"ended": 1})     # recovered at drain start
        self.assertIn(file_ts, synced_file_ts_set(self.conn))
        self.assertFalse(staged.exists())
        self.assertFalse(marker_path_for(staged).exists())
        self.assertEqual(orch.sync_state, "idle")

    async def test_reconcile_pending_startup_hook_is_noop_without_link(self):
        fake = FakeSync([], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        await orch.reconcile_pending()                               # no client set -> safe no-op
        self.assertEqual(fake.list_calls, 0)


class DurabilityRegateTest(_Base):
    """Regressions for the 4th (durability) re-gate: power-loss truncation must never be published,
    existence-only dedup must never delete the last good copy, media encoding must not span the
    writer lock, and a lost UUID-insert race must degrade to a clean dedup no-op."""

    def _paths(self, file_ts):
        staged = self.staging_dir / f"pull-default-{file_ts}.blocks"
        return staged, marker_path_for(staged)

    async def test_materially_short_intent_is_left_invalid_not_published(self):
        """Finding 1: a crash-recovery INTENT whose staged bytes are more than a SINGLE frame short
        of the device-listed size is a truncation. Reconcile must LEAVE it invalid (never finalize +
        publish it using the whole-block transport slack). FAILS ON REVERT: with the 4096 B slack
        this 1000 B-short-but-parseable staging would be promoted and RECOVERED instead of invalid."""
        file_ts = 2_000_001_100
        frames = _frames(20)
        staged, marker = self._paths(file_ts)
        staged.write_bytes(_encode_blocks(frames))                   # real, parseable block file
        short_by = 1000                                             # > FRAME_SIZE_SLACK (256), < 4096
        expected = staged.stat().st_size + short_by
        write_pull_intent(staged, device_id="default", file_ts=file_ts,
                          expected_size_bytes=expected)             # device listed 1000 B more
        self.assertTrue(0 < short_by)

        # Device absent -> the destructive READ crossed its completion point, so the intent is the
        # only copy. It is still materially short of the listed size, so it must NOT be published.
        recon_sync = FakeSync([], staging_dir=self.staging_dir)
        summary = await reconcile(
            recon_sync, self.conn, self.media_dir, self.staging_dir, _device())

        # FR-60: the verdict is now a durable STATE, not a log line. `invalid` is reserved
        # for material a human must inspect by hand; a short pull has a defined disposition.
        self.assertEqual(summary.stranded, 1)
        self.assertEqual(summary.invalid, 0)
        self.assertEqual(summary.recovered, 0)
        self.assertEqual(self._counts_by_status(), {})               # nothing published
        self.assertNotIn(file_ts, synced_file_ts_set(self.conn))     # never dedup-marked
        self.assertTrue(staged.exists() and marker.exists())         # left in place for a human
        self.assertEqual(read_pending_marker(marker).state, STRANDED)

    async def test_sub_frame_short_intent_is_left_invalid_not_published(self):
        """Finding A (5th re-gate): a lost FINAL transport block can leave a LIST-size deficit BELOW
        the one-frame FRAME_SIZE_SLACK (256) tolerance, because the complete final block is
        padding-heavy and its listed content is small. Such a truncation must STILL be left invalid.
        FAILS ON REVERT: with the one-frame (>256) tolerance a 200 B-short staging is under the gate,
        so it would be finalized + RECOVERED as complete instead of left invalid -- silently
        publishing truncated audio missing its final block."""
        file_ts = 2_000_001_150
        frames = _frames(20)
        staged, marker = self._paths(file_ts)
        staged.write_bytes(_encode_blocks(frames))                   # real, parseable block file
        short_by = 200                                              # < FRAME_SIZE_SLACK (256): a lost
        expected = staged.stat().st_size + short_by                 # final block's small listed content
        write_pull_intent(staged, device_id="default", file_ts=file_ts,
                          expected_size_bytes=expected)
        self.assertTrue(0 < short_by < 256)                        # inside the old tolerance hole

        recon_sync = FakeSync([], staging_dir=self.staging_dir)
        summary = await reconcile(
            recon_sync, self.conn, self.media_dir, self.staging_dir, _device())

        self.assertEqual(summary.stranded, 1)                      # strict-zero gate catches it
        self.assertEqual(summary.invalid, 0)
        self.assertEqual(summary.recovered, 0)
        self.assertEqual(self._counts_by_status(), {})             # nothing published
        self.assertNotIn(file_ts, synced_file_ts_set(self.conn))   # never dedup-marked
        self.assertTrue(staged.exists() and marker.exists())       # left in place for a human
        self.assertEqual(read_pending_marker(marker).state, STRANDED)

    async def test_staging_path_is_device_scoped_no_cross_device_collision(self):
        """6th re-gate (HIGH): staging + its derived .pending.json marker must be namespaced by
        device_id, not file_ts alone. Two devices sharing a staging dir can stamp the SAME
        device-local epoch-second; a bare pull-<file_ts>.blocks lets one device truncate/overwrite
        the other's only recovery copy, and because READ is destructive that audio is lost. FAILS ON
        REVERT: with file_ts-only naming both pulls resolve to ONE path, so only a single staging
        file survives and the assertion of two distinct files fails."""
        file_ts = 2_000_001_900
        entry = FileEntry(index=0, file_ts=file_ts, size=1000)
        fake = FakeSync([(file_ts, 1000, False)], staging_dir=self.staging_dir)
        ra = await fake.pull_file(entry, device_id="device-a")
        rb = await fake.pull_file(entry, device_id="device-b")
        self.assertNotEqual(ra.staging_path, rb.staging_path)      # distinct on-disk identities
        self.assertTrue(ra.staging_path.exists() and rb.staging_path.exists())
        self.assertEqual(
            sorted(p.name for p in self.staging_dir.glob("*.blocks")),
            [f"pull-device-a-{file_ts}.blocks", f"pull-device-b-{file_ts}.blocks"])

    async def test_zero_byte_existing_container_is_repaired_not_dedup_suppressed(self):
        """Finding 2: a zero-byte media container passes is_file() but holds no audio. A re-publish
        must NOT dedup-suppress (which would leave the empty file as the only copy and let the caller
        delete the recovery staging) -- it must REPAIR from the frames. FAILS ON REVERT: the
        existence-only check treats the zero-byte file as complete and returns a None dedup no-op."""
        file_ts = 2_000_001_200
        frames = _frames(4)
        sid = publish_file(self.conn, self.media_dir, _device(), frames, file_ts)
        self.assertIsNotNone(sid)
        media = Path(self.conn.execute(
            "SELECT media_path FROM segments WHERE session_id=?", (sid,)).fetchone()["media_path"])

        media.write_bytes(b"")                                       # truncated/legacy zero-byte copy

        again = publish_file(self.conn, self.media_dir, _device(), frames, file_ts)
        self.assertIsNotNone(again)                                 # NOT a dedup no-op
        self.assertEqual(again, sid)                               # same session repaired in place
        self.assertGreater(media.stat().st_size, 0)               # container rebuilt
        _info, frame_iter = read_frames(media)
        self.assertEqual(list(frame_iter), frames)                # exact frames restored
        # Once whole again, a further publish DOES dedup (the projection is verified complete).
        self.assertIsNone(publish_file(self.conn, self.media_dir, _device(), frames, file_ts))

    async def test_frame_count_mismatch_container_is_repaired_not_dedup_suppressed(self):
        """Finding 2: a container with a VALID header but fewer frames than the segment row records
        is truncated audio. Dedup must validate the frame count exactly, not just the header, and
        REPAIR the short container. FAILS ON REVERT: existence-only dedup returns a None no-op."""
        file_ts = 2_000_001_250
        frames = _frames(6)
        sid = publish_file(self.conn, self.media_dir, _device(), frames, file_ts)
        seg = self.conn.execute(
            "SELECT media_path, frame_count FROM segments WHERE session_id=?", (sid,)).fetchone()
        self.assertEqual(seg["frame_count"], 6)
        media = Path(seg["media_path"])

        # Rewrite with a well-formed header but only 2 of the 6 frames (a truncated legacy copy).
        writer = OpusContainerWriter(media, codec_id=21)
        for f in frames[:2]:
            writer.add_frame(f)
        writer.close()
        self.assertEqual(sum(1 for _ in read_frames(media)[1]), 2)

        again = publish_file(self.conn, self.media_dir, _device(), frames, file_ts)
        self.assertEqual(again, sid)                               # repaired, not suppressed
        _info, frame_iter = read_frames(media)
        self.assertEqual(list(frame_iter), frames)                # all six frames restored

    async def test_media_is_encoded_outside_the_writer_lock(self):
        """Finding 4: the frame-encoding IO must run OUTSIDE the BEGIN IMMEDIATE writer lock, so a
        large/stalled encode never blocks other writers past the busy timeout. Proven by having a
        SECOND connection take BEGIN IMMEDIATE DURING the encode: it succeeds with the fix (no lock
        held yet), and would hit 'database is locked' if the encode ran inside the transaction.
        FAILS ON REVERT: the concurrent BEGIN IMMEDIATE raises sqlite3.OperationalError."""
        file_ts = 2_000_001_300
        frames = _frames(3)
        probe: dict = {}
        other = open_db(str(Path(self._tmp.name) / "state.db"))     # 2nd conn on the same DB file
        other.execute("PRAGMA busy_timeout = 0")                    # do not wait: fail fast if locked
        real_add = OpusContainerWriter.add_frame

        def probing_add(writer_self, payload):
            if "attempted" not in probe:
                probe["attempted"] = True
                try:
                    other.execute("BEGIN IMMEDIATE")               # can another writer get the lock?
                    other.execute("COMMIT")
                    probe["acquired"] = True
                except sqlite3.OperationalError as e:
                    probe["acquired"] = False
                    probe["error"] = str(e)
            return real_add(writer_self, payload)

        try:
            with mock.patch.object(OpusContainerWriter, "add_frame", probing_add):
                sid = publish_file(self.conn, self.media_dir, _device(), frames, file_ts)
        finally:
            other.close()

        self.assertIsNotNone(sid)
        self.assertTrue(probe.get("attempted"))                    # the probe actually ran mid-encode
        self.assertTrue(probe.get("acquired"),
                        f"writer lock was held during frame encode: {probe.get('error')}")

    async def test_existing_media_is_validated_outside_the_writer_lock(self):
        """A stalled durable-media validation must not hold SQLite's write lock.

        The validating publisher runs on its own connection/thread and pauses inside the REAL
        validation seam. While it is paused, a second connection gets one full (shortened) busy
        timeout to take BEGIN IMMEDIATE. The transaction must succeed: validation may stall on a
        File-Provider path, but that stall must happen before the publisher takes the writer lock.

        FAILS ON REVERT: validation runs after BEGIN IMMEDIATE, so the concurrent writer exhausts
        its busy timeout and raises sqlite3.OperationalError("database is locked").
        """
        file_ts = 2_000_001_350
        frames = _frames(3)
        self.assertIsNotNone(
            publish_file(self.conn, self.media_dir, _device(), frames, file_ts)
        )

        db_path = Path(self._tmp.name) / "state.db"
        other = open_db(str(db_path))
        other.execute("PRAGMA busy_timeout = 100")
        validation_entered = threading.Event()
        validation_release = threading.Event()
        publisher_result: dict = {}
        real_validate = pipeline_mod._validate_offline_media

        def stalled_validate(media_path, expected_frame_count):
            validation_entered.set()
            if not validation_release.wait(timeout=5.0):
                raise TimeoutError("test did not release stalled media validation")
            return real_validate(media_path, expected_frame_count)

        def republish():
            publisher = open_db(str(db_path))
            try:
                publisher_result["value"] = publish_file(
                    publisher, self.media_dir, _device(), frames, file_ts
                )
            except BaseException as exc:
                publisher_result["error"] = exc
            finally:
                publisher.close()

        thread = threading.Thread(target=republish, name="stalled-offline-validation")
        try:
            with mock.patch.object(
                pipeline_mod, "_validate_offline_media", side_effect=stalled_validate
            ):
                thread.start()
                self.assertTrue(
                    validation_entered.wait(timeout=5.0),
                    "republisher never entered media validation",
                )
                self.assertTrue(thread.is_alive(), "media validation did not actually stall")
                try:
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("COMMIT")
                except sqlite3.OperationalError as exc:
                    self.fail(f"concurrent writer starved past busy timeout: {exc}")
                finally:
                    validation_release.set()
                thread.join(timeout=5.0)
        finally:
            validation_release.set()
            thread.join(timeout=5.0)
            other.close()

        self.assertFalse(thread.is_alive(), "republisher did not finish after validation resumed")
        if "error" in publisher_result:
            raise publisher_result["error"]
        self.assertIn("value", publisher_result)
        self.assertIsNone(publisher_result["value"])              # verified dedup no-op

    async def test_projection_retry_is_bounded_and_logged(self):
        """A projection that changes across every CAS check must fail after four attempts.

        The side effect raises on a ninth state read so reverting to the old unbounded loop fails
        quickly instead of hanging the test process forever. A warning is required only for the
        three mismatches that actually lead to another attempt; the fourth raises the terminal
        error rather than claiming that another retry will happen.
        """
        file_ts = 2_000_001_375
        state_reads = 0

        def never_settles(_conn, _file_uuid):
            nonlocal state_reads
            state_reads += 1
            if state_reads > 8:
                raise AssertionError("offline projection retry exceeded four attempts")
            # Each unlocked observation misses, then its locked CAS read sees a different id.
            return (None, None) if state_reads % 2 else (1, None)

        with mock.patch.object(
            pipeline_mod, "_offline_projection_state", side_effect=never_settles
        ), self.assertLogs(
            "escuchito_core.capture.device_sync.pipeline", level="WARNING"
        ) as captured:
            with self.assertRaisesRegex(
                RuntimeError, r"offline projection .* did not settle after 4 attempts"
            ):
                publish_file(self.conn, self.media_dir, _device(), _frames(3), file_ts)

        self.assertEqual(state_reads, 8)                           # two reads per bounded attempt
        self.assertEqual(
            sum("retrying" in message for message in captured.output), 3
        )                                                         # only real retries are logged

    async def test_lost_uuid_insert_race_is_a_clean_dedup_noop(self):
        """Finding 5: if the sessions.uuid UNIQUE index is violated at INSERT (a lost race where a
        concurrent publisher committed the same deterministic uuid between our locked precheck and
        the INSERT), publish_file must degrade to a clean dedup no-op, not surface IntegrityError.
        FAILS ON REVERT: with the backstop removed the IntegrityError propagates out of publish_file."""
        file_ts = 2_000_001_400
        frames = _frames(3)
        sid = publish_file(self.conn, self.media_dir, _device(), frames, file_ts)
        self.assertIsNotNone(sid)

        # Force the precheck to MISS the existing row (models a concurrent publisher that committed
        # the uuid just after our locked read), so the fresh-INSERT branch collides on the index.
        with mock.patch.object(pipeline_mod, "_offline_projection_state", return_value=(None, None)):
            result = publish_file(self.conn, self.media_dir, _device(), frames, file_ts)

        self.assertIsNone(result)                                  # clean dedup no-op, no exception
        self.assertEqual(self._counts_by_status(), {"ended": 1})   # still exactly one session
        self.assertEqual(
            len(self.conn.execute("SELECT id FROM segments").fetchall()), 1)  # no duplicate segment

    async def test_new_media_dir_parent_chain_is_created_durably(self):
        """Finding 3: publishing into a not-yet-existing nested media dir must create the whole
        parent chain (each new level's parent fsync'd) and still write a complete projection. A
        smoke test that the durable-mkdir path produces a working, readable container."""
        file_ts = 2_000_001_500
        frames = _frames(4)
        nested = self.media_dir / "a" / "b" / "c"                  # several missing ancestors
        sid = publish_file(self.conn, nested, _device(), frames, file_ts)
        self.assertIsNotNone(sid)
        self.assertTrue(nested.is_dir())
        media = Path(self.conn.execute(
            "SELECT media_path FROM segments WHERE session_id=?", (sid,)).fetchone()["media_path"])
        self.assertTrue(media.is_file())
        _info, frame_iter = read_frames(media)
        self.assertEqual(list(frame_iter), frames)


if __name__ == "__main__":
    unittest.main()


# ===========================================================================
# FR-60: a stranded pull is a visible, durable, actionable artifact
# ===========================================================================


class StrandedPullTest(_Base):
    """The 2026-07-29 loss: a pull stopped at 96.7%, the bytes stayed in staging holding a
    real booking conversation, and the only record was a log line nobody read."""

    def _paths(self, file_ts):
        staged = self.staging_dir / f"pull-default-{file_ts}.blocks"
        return staged, marker_path_for(staged)

    def _strand(self, file_ts=2_000_002_000, frame_count=20, short_by=1000):
        """Stage a real, parseable block file whose intent claims more bytes than landed."""
        staged, marker = self._paths(file_ts)
        staged.write_bytes(_encode_blocks(_frames(frame_count)))
        expected = staged.stat().st_size + short_by
        write_pull_intent(staged, device_id="default", file_ts=file_ts,
                          expected_size_bytes=expected)
        return file_ts, staged, marker, expected

    async def _reconcile(self):
        return await reconcile(FakeSync([], staging_dir=self.staging_dir),
                               self.conn, self.media_dir, self.staging_dir, _device())

    def _events(self, kind=STRANDED_PULL_EVENT):
        return [json.loads(r["payload"]) for r in self.conn.execute(
            "SELECT payload FROM events WHERE kind=? ORDER BY id", (kind,)).fetchall()]

    # -- obligation 1: surface -------------------------------------------------

    async def test_stranding_emits_one_event_carrying_the_numbers(self):
        file_ts, staged, _marker, expected = self._strand()
        await self._reconcile()
        events = self._events()
        self.assertEqual(len(events), 1)
        payload = events[0]
        self.assertEqual(payload["file_ts"], file_ts)
        self.assertEqual(payload["expected_bytes"], expected)
        self.assertEqual(payload["staged_bytes"], staged.stat().st_size)
        self.assertEqual(payload["deficit_bytes"], 1000)
        # "almost all of a meeting is recoverable" is a different message from "a pull
        # failed", and it is the frame count that carries it.
        self.assertEqual(payload["parseable_frames"], 20)
        self.assertTrue(payload["recoverable"])
        self.assertEqual(payload["notification"], "must_notify")

    async def test_the_event_is_emitted_once_not_on_every_pass(self):
        # A notification that repeats every reconcile is a notification that gets muted,
        # and unlike the FR-56 pressure tiers this condition is not getting worse.
        self._strand()
        for _ in range(3):
            await self._reconcile()
        self.assertEqual(len(self._events()), 1)

    async def test_later_passes_recognise_the_state_and_leave_it_alone(self):
        _file_ts, staged, marker, _expected = self._strand()
        first = await self._reconcile()
        self.assertEqual((first.stranded, first.stranded_held), (1, 0))
        second = await self._reconcile()
        self.assertEqual((second.stranded, second.stranded_held), (0, 1))
        self.assertEqual(second.examined, 0)          # not re-decided
        self.assertEqual(second.invalid, 0)           # and not re-logged as a human problem
        self.assertTrue(staged.exists() and marker.exists())

    async def test_a_dir_of_only_stranded_markers_does_not_touch_the_device(self):
        # A device LIST for markers whose fate is already decided is a pointless BLE round
        # trip on a path that runs at every drain start.
        self._strand()
        await self._reconcile()
        fake = FakeSync([], staging_dir=self.staging_dir)
        summary = await reconcile(fake, self.conn, self.media_dir, self.staging_dir, _device())
        self.assertEqual(summary.stranded_held, 1)
        self.assertEqual(fake.list_calls, 0)

    async def test_listing_reports_the_deficit_without_a_device(self):
        file_ts, staged, _marker, expected = self._strand()
        await self._reconcile()
        held = list_stranded(self.staging_dir)
        self.assertEqual(len(held), 1)
        item = held[0]
        self.assertEqual(item.file_ts, file_ts)
        self.assertEqual(item.deficit_bytes, 1000)
        self.assertEqual(item.parseable_frames, 20)
        self.assertAlmostEqual(
            item.recovered_fraction, staged.stat().st_size / expected, places=6)

    async def test_listing_ignores_intents_and_finalized_markers(self):
        self._strand()                                        # becomes stranded below
        other, _m = self._paths(2_000_002_777)
        other.write_bytes(_encode_blocks(_frames(4)))
        write_pending_marker(other, device_id="default", file_ts=2_000_002_777)
        await self._reconcile()
        self.assertEqual([i.file_ts for i in list_stranded(self.staging_dir)],
                         [2_000_002_000])

    # -- obligation 3: recovery is offered, never taken ------------------------

    async def test_reconcile_never_publishes_a_stranded_pull_however_many_times_it_runs(self):
        file_ts, _staged, _marker, _expected = self._strand()
        for _ in range(3):
            await self._reconcile()
        self.assertEqual(self._counts_by_status(), {})
        self.assertNotIn(file_ts, synced_file_ts_set(self.conn))

    async def test_operator_recovery_publishes_the_surviving_frames_as_truncated(self):
        file_ts, staged, marker, expected = self._strand()
        await self._reconcile()
        session_id = recover_stranded(
            self.conn, self.media_dir, self.staging_dir, _device(), file_ts)
        self.assertIsNotNone(session_id)
        segs = self._segments()
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["frame_count"], 20)
        # The transcript must be able to say it is short, and by how much.
        # A TYPED column, not `error`: healthy segments already carry `error` values
        # (input_overflow, opus_decode_failed) that survive a successful transcription.
        self.assertIn("truncated pull recovered by operator", segs[0]["incomplete_reason"])
        self.assertIn(str(expected), segs[0]["incomplete_reason"])
        self.assertIsNone(segs[0]["error"])
        self.assertIn(file_ts, synced_file_ts_set(self.conn))
        # Recovery disk is released only after the row transaction commits.
        self.assertFalse(staged.exists())
        self.assertFalse(marker.exists())

    async def test_recovery_refuses_when_the_bytes_fail_their_own_evidence(self):
        file_ts, staged, marker, _expected = self._strand()
        await self._reconcile()
        staged.write_bytes(b"corrupted, and no longer the sha256 the marker recorded")
        with self.assertRaises(RuntimeError):
            recover_stranded(self.conn, self.media_dir, self.staging_dir, _device(), file_ts)
        # These bytes are the only copy in existence: a refusal must leave them alone.
        self.assertTrue(staged.exists() and marker.exists())
        self.assertEqual(self._counts_by_status(), {})

    async def test_recovery_refuses_an_unknown_file_ts(self):
        with self.assertRaises(ValueError):
            recover_stranded(self.conn, self.media_dir, self.staging_dir, _device(), 42)

    async def test_recovery_refuses_a_marker_that_is_not_stranded(self):
        # A FINALIZED marker is reconcile's to resolve. Letting the operator path publish
        # one would bypass the device-presence check that decides whether it is even safe.
        staged, _m = self._paths(2_000_002_500)
        staged.write_bytes(_encode_blocks(_frames(6)))
        write_pending_marker(staged, device_id="default", file_ts=2_000_002_500)
        with self.assertRaises(ValueError):
            recover_stranded(self.conn, self.media_dir, self.staging_dir, _device(),
                             2_000_002_500)

    async def test_recovery_is_scoped_to_the_device_that_owns_the_marker(self):
        file_ts, _staged, _marker, _expected = self._strand()
        await self._reconcile()
        with self.assertRaises(ValueError):
            recover_stranded(self.conn, self.media_dir, self.staging_dir, _device(),
                             file_ts, device_id="another-device")

    # -- obligation 4: the drain must not eat what FR-60 is holding -----------

    async def test_the_next_drain_never_re_pulls_a_stranded_file_ts(self):
        # THE GATE FINDING. Staging is named deterministically on file_ts and opened
        # TRUNCATING, and a stranded file_ts is in neither `synced` (never published) nor
        # `attempted_ts` (it stranded on an earlier run), so it was an ordinary candidate.
        # The CV1 clock is software-only and rewinds on every reboot (L16), so file_ts
        # values genuinely repeat and this is reachable, not theoretical.
        file_ts, staged, marker, _expected = self._strand()
        await self._reconcile()
        held = staged.read_bytes()

        fake = FakeSync([(file_ts, 1440, True)], staging_dir=self.staging_dir)
        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())

        self.assertEqual(fake.pulled_ts, [])                 # never attempted
        self.assertEqual(staged.read_bytes(), held)          # bytes untouched
        self.assertEqual(read_pending_marker(marker).state, STRANDED)
        self.assertEqual(summary.files_published, 0)

    async def test_a_pull_refuses_at_the_point_of_destruction_too(self):
        # Defence in depth: the drain filter is the ordinary path, but the truncating open
        # itself must refuse, so no other caller can reach it by another route.
        file_ts, staged, _marker, _expected = self._strand()
        await self._reconcile()
        held = staged.read_bytes()

        real = StorageSync(CLIENT, self.staging_dir, identity=_device)
        with self.assertRaises(StrandedStagingRefused):
            await real.pull_file(FileEntry(index=0, file_ts=file_ts, size=1440),
                                 device_id="default")
        self.assertEqual(staged.read_bytes(), held)

    # -- codec provenance -----------------------------------------------------

    async def test_recovery_uses_the_codec_the_device_actually_reported(self):
        # SUPPORTED_CODEC_IDS is {20, 21}, and publish_file writes the value into the
        # container header, so substituting one for the other durably mislabels the audio.
        # The marker records what the connected device said, because recovery happens long
        # after the device is gone.
        file_ts = 2_000_006_000
        staged, _marker = self._paths(file_ts)
        staged.write_bytes(_encode_blocks(_frames(20)))
        write_pull_intent(staged, device_id="default", file_ts=file_ts,
                          expected_size_bytes=staged.stat().st_size + 1000,
                          codec_id=20)
        await self._reconcile()
        self.assertEqual(list_stranded(self.staging_dir)[0].codec_id, 20)

        recover_stranded(self.conn, self.media_dir, self.staging_dir,
                         _device(), file_ts)
        row = self.conn.execute(
            "SELECT media_path, incomplete_reason FROM segments"
        ).fetchone()
        with open(row["media_path"], "rb") as handle:
            self.assertEqual(read_header(handle).codec_id, 20)
        self.assertNotIn("assumed", row["incomplete_reason"])

    async def test_a_marker_with_no_recorded_codec_says_so_in_the_transcript(self):
        # A marker written before the field existed cannot prove its codec. Refusing would
        # make every already-stranded pull unrecoverable, including the 2026-07-29 one, so
        # it falls back -- and puts the assumption where a reader sees it, rather than
        # asserting a codec nobody observed.
        file_ts, _staged, _marker, _expected = self._strand()
        await self._reconcile()
        recover_stranded(self.conn, self.media_dir, self.staging_dir, _device(), file_ts)
        reason = self.conn.execute(
            "SELECT incomplete_reason FROM segments"
        ).fetchone()["incomplete_reason"]
        self.assertIn("codec not recorded at pull time", reason)

    # -- crash windows (Codex adversarial review, 2026-08-31) -----------------

    async def test_a_crash_before_the_marker_lands_still_leaves_the_notification(self):
        # Marker-first would lose the notification permanently: the marker is terminal,
        # every later pass skips it, and the recording goes back to being visible only to
        # an operator who thinks to list staging. Event-first can only duplicate.
        self._strand()
        import escuchito_core.capture.device_sync.pipeline as pipe
        boom = RuntimeError("crash between the event and the marker")

        def explode(*a, **kw):
            raise boom

        real = pipe.write_stranded_marker
        pipe.write_stranded_marker = explode
        try:
            with self.assertRaises(RuntimeError):
                await self._reconcile()
        finally:
            pipe.write_stranded_marker = real
        self.assertEqual(len(self._events()), 1)     # the human was told

        # And the next pass converges rather than double-stranding: the marker is still
        # an INTENT, so it is decided again. A second event is the accepted cost.
        summary = await self._reconcile()
        self.assertEqual(summary.stranded, 1)
        self.assertEqual(len(self._events()), 2)

    async def test_a_crash_before_recovery_unlinks_staging_holds_rather_than_deletes(self):
        """The mirror crash window is HELD, not auto-resolved, and that is deliberate.

        An earlier fix asked "was this published?" first and then unlinked staging. That
        was a worse bug than the window it closed: `synced_file_ts_set` identifies a
        recording by (device_id, file_ts) alone, and the CV1 clock rewinds on every reboot
        so file_ts repeats. See the next test. Holding costs a spurious `list_stranded`
        entry until an operator acts; deleting the wrong recording is irreversible.
        """
        file_ts, staged, marker, _expected = self._strand()
        await self._reconcile()
        recover_stranded(self.conn, self.media_dir, self.staging_dir, _device(), file_ts)

        # Reconstruct the crash: publication committed, cleanup never unlinked.
        staged.write_bytes(_encode_blocks(_frames(20)))
        marker.write_text(json.dumps({
            "schema": 2, "state": "stranded", "device_id": "default",
            "file_ts": file_ts, "staged_path": str(staged),
            "expected_size_bytes": 1440, "size_bytes": 440,
            "sha256": "0" * 64, "created_at": "2026-08-31T00:00:00+00:00",
        }))
        summary = await self._reconcile()
        self.assertEqual(summary.stranded_held, 1)
        self.assertEqual(summary.already_resolved, 0)
        self.assertTrue(staged.exists())       # NOT deleted on a timestamp's say-so
        self.assertTrue(marker.exists())

    async def test_a_reused_file_ts_never_authorises_deleting_another_recording(self):
        """THE 4th-ROUND FINDING, and the reason the branch above holds instead of deleting.

        The device clock rewinds on reboot, so two DIFFERENT recordings can carry the same
        file_ts. If membership in the dedup set were treated as proof that THIS marker's
        bytes were published, an older same-timestamp session becoming complete would
        authorise deleting a newer stranded pull's only copy. The marker's size and sha256
        are never compared against the published projection, so membership proves only
        that something with that timestamp published.
        """
        file_ts = 2_000_005_000
        # An older recording with this timestamp publishes normally.
        publish_file(self.conn, self.media_dir, _device(), _frames(6), file_ts,
                     device_id="default")
        self.assertIn(file_ts, synced_file_ts_set(self.conn, "default"))

        # A LATER, different recording reuses the timestamp and strands at 96.7%.
        staged, marker = self._paths(file_ts)
        staged.write_bytes(_encode_blocks(_frames(20)))
        held = staged.read_bytes()
        write_pull_intent(staged, device_id="default", file_ts=file_ts,
                          expected_size_bytes=staged.stat().st_size + 1000)
        await self._reconcile()
        self.assertEqual(read_pending_marker(marker).state, STRANDED)

        summary = await self._reconcile()
        self.assertEqual(summary.already_resolved, 0)
        self.assertEqual(summary.stranded_held, 1)
        self.assertEqual(staged.read_bytes(), held)   # the newer recording survives
        self.assertTrue(marker.exists())

    async def test_an_unreadable_marker_refuses_the_truncating_open(self):
        """Fail CLOSED where the operation is destructive and marker state is unknown.

        Reconcile deliberately LEAVES an unreadable marker for a human, so the staging
        file beside it may be the evidence that human needs. The guard returned early on a
        parse failure, two lines before a truncating open, trading data for liveness in
        the one place that trade is wrong.
        """
        file_ts = 2_000_005_500
        staged, marker = self._paths(file_ts)
        staged.write_bytes(_encode_blocks(_frames(20)))
        held = staged.read_bytes()
        marker.write_text("{ this is not json")

        real = StorageSync(CLIENT, self.staging_dir, identity=_device)
        with self.assertRaises(StrandedStagingRefused):
            await real.pull_file(FileEntry(index=0, file_ts=file_ts, size=1440),
                                 device_id="default")
        self.assertEqual(staged.read_bytes(), held)

    async def test_a_crash_after_recovery_unlinks_staging_clears_the_orphan_marker(self):
        # recover_stranded publishes, unlinks staging, removes the marker. A crash between
        # the last two left a STRANDED marker with no staging that list_stranded reported
        # as held forever, while retrying recovery failed on the missing file.
        file_ts, staged, marker, _expected = self._strand()
        await self._reconcile()
        recover_stranded(self.conn, self.media_dir, self.staging_dir, _device(), file_ts)
        self.assertFalse(marker.exists())
        # Reconstruct the crash: the publish committed and staging is gone, but the
        # marker survived.
        marker.write_text(json.dumps({
            "schema": 2, "state": "stranded", "device_id": "default",
            "file_ts": file_ts, "staged_path": str(staged),
            "expected_size_bytes": 1440, "size_bytes": 440,
            "sha256": "0" * 64, "created_at": "2026-08-31T00:00:00+00:00",
        }))
        self.assertFalse(staged.exists())

        summary = await self._reconcile()
        self.assertEqual(summary.already_resolved, 1)
        self.assertEqual(summary.stranded_held, 0)
        self.assertFalse(marker.exists())
        self.assertEqual(list_stranded(self.staging_dir), [])

    async def test_a_wildcard_device_id_cannot_claim_another_devices_publication(self):
        # THE SECOND CODEX ROUND, and the reason it matters HERE: this branch made a false
        # dedup hit DESTRUCTIVE (reconcile deletes the stranded marker on its strength).
        # `_` is a single-character LIKE wildcard, so device "dev_" matched
        # offline-devX-<file_ts>; both prefixes being the same length, the slice then
        # parsed the FOREIGN timestamp cleanly and the existing non-integer-tail defence
        # could not see it.
        file_ts = 2_000_004_000
        publish_file(self.conn, self.media_dir, _device(), _frames(6), file_ts,
                     device_id="devX")
        self.assertIn(file_ts, synced_file_ts_set(self.conn, "devX"))
        self.assertNotIn(file_ts, synced_file_ts_set(self.conn, "dev_"))

        # End to end: "dev_"'s own stranded marker must survive, because "dev_" never
        # published anything.
        staged = self.staging_dir / "pull-dev_-2000004000.blocks"
        marker = marker_path_for(staged)
        marker.write_text(json.dumps({
            "schema": 2, "state": "stranded", "device_id": "dev_",
            "file_ts": file_ts, "staged_path": str(staged),
            "expected_size_bytes": 1440, "size_bytes": 440,
            "sha256": "0" * 64, "created_at": "2026-08-31T00:00:00+00:00",
        }))
        summary = await reconcile(FakeSync([], staging_dir=self.staging_dir), self.conn,
                                  self.media_dir, self.staging_dir, _device(),
                                  device_id="dev_")
        self.assertEqual(summary.already_resolved, 0)
        self.assertEqual(summary.invalid, 1)
        self.assertTrue(marker.exists())

    async def test_a_stranded_marker_with_no_staging_and_no_publish_is_left_for_a_human(self):
        # The other half of the same branch, and it must NOT quietly erase: absent both
        # the bytes and a published projection, something is wrong that a person decides.
        file_ts = 2_000_003_100
        staged, marker = self._paths(file_ts)
        marker.write_text(json.dumps({
            "schema": 2, "state": "stranded", "device_id": "default",
            "file_ts": file_ts, "staged_path": str(staged),
            "expected_size_bytes": 1440, "size_bytes": 440,
            "sha256": "0" * 64, "created_at": "2026-08-31T00:00:00+00:00",
        }))
        summary = await self._reconcile()
        self.assertEqual(summary.invalid, 1)
        self.assertEqual(summary.already_resolved, 0)
        self.assertTrue(marker.exists())

    # -- obligation 4: never silently discarded -------------------------------

    async def test_garbage_bytes_are_still_held_and_still_stranded(self):
        # Whatever the bytes turn out to be, they are kept and they are never published
        # automatically. That is the obligation; their quality is a separate question.
        staged, marker = self._paths(2_000_002_900)
        staged.write_bytes(b"\xff" * 900)
        write_pull_intent(staged, device_id="default", file_ts=2_000_002_900,
                          expected_size_bytes=2000)
        summary = await self._reconcile()
        self.assertEqual(summary.stranded, 1)
        self.assertEqual(self._counts_by_status(), {})
        self.assertTrue(staged.exists() and marker.exists())

    async def test_the_frame_count_is_structural_and_claims_nothing_about_the_audio(self):
        # parse_block_file reads a length-prefixed framing, so 0xff is simply a 255-byte
        # frame and arbitrary bytes yield a nonzero count. Pinned because the tempting
        # reading of this field -- "recoverable means the meeting survived" -- is false,
        # and a caller that believes it tells someone their audio is fine when it is not.
        staged, _marker = self._paths(2_000_002_900)
        staged.write_bytes(b"\xff" * 900)
        write_pull_intent(staged, device_id="default", file_ts=2_000_002_900,
                          expected_size_bytes=2000)
        await self._reconcile()
        payload = self._events()[0]
        self.assertTrue(payload["parseable_frames"])
        self.assertTrue(payload["recoverable"])

    async def test_the_real_guard_on_recovery_is_the_hash_not_the_parse(self):
        # Corollary of the test above: parseability cannot protect the recovery path, so
        # the sha256 evidence is what does. Tampered bytes are refused even though they
        # parse perfectly well.
        file_ts, staged, marker, _expected = self._strand()
        await self._reconcile()
        good = staged.read_bytes()
        staged.write_bytes(good[:-1] + bytes([good[-1] ^ 0xFF]))   # same length, one bit off
        with self.assertRaises(RuntimeError):
            recover_stranded(self.conn, self.media_dir, self.staging_dir, _device(), file_ts)
        self.assertTrue(staged.exists() and marker.exists())
        self.assertEqual(self._counts_by_status(), {})


class StrandedCliTests(_Base):
    """FR-60 obligation 3: the operator must be able to ASK for a recovery.

    Until `escuchito-core stranded` existed the requirement was half shipped. The
    notification told the reader, in two languages, that the audio "can be recovered as a
    truncated transcript", and no route existed to request it. A promise with no handle is
    worse than silence, because it reads as a feature that works.
    """

    def setUp(self):
        super().setUp()
        from escuchito_core.config import Paths

        self.vault = Path(self._tmp.name) / "vault"
        self.vault.mkdir(parents=True, exist_ok=True)
        self.paths = Paths(home=Path(self._tmp.name) / "clihome",
                           transcripts_dir=self.vault)
        self.paths.ensure_dirs()
        (self.paths.home / "audio").mkdir(parents=True, exist_ok=True)
        # The CLI opens its own connection from paths.store, so this suite's store must be
        # the one it finds. Point both at the same file rather than mocking the reader.
        self.conn.close()
        from escuchito_core.db import open_db
        self.conn = open_db(str(self.paths.store))
        self.staging_dir = self.paths.staging_dir
        self.media_dir = self.paths.home / "audio"

    def _run(self, argv):
        """Invoke the role and capture what an operator would see."""
        import io
        from contextlib import redirect_stdout, redirect_stderr
        from escuchito_core import cli, config

        out, err = io.StringIO(), io.StringIO()
        real_load = config.load
        config.load = lambda *a, **k: self.paths
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.run_stranded(argv)
        finally:
            config.load = real_load
        return code, out.getvalue(), err.getvalue()

    async def _strand_one(self, file_ts=1_784_768_010, frames=40, short_by=1000):
        staged = self.staging_dir / f"pull-default-{file_ts}.blocks"
        staged.write_bytes(_encode_blocks(_frames(frames)))
        write_pull_intent(staged, device_id="default", file_ts=file_ts,
                          expected_size_bytes=staged.stat().st_size + short_by)
        await reconcile(FakeSync([], staging_dir=self.staging_dir), self.conn,
                        self.media_dir, self.staging_dir, _device())
        return file_ts, staged

    async def test_the_role_is_reachable_through_the_dispatch_chain(self):
        """Goes through `_dispatch`, not `run_stranded`, and that is the point.

        Calling the function directly leaves the WIRING untested: ROLES lists the name and
        `_dispatch` raises AssertionError for a listed role with no branch, so removing the
        branch would break `escuchito-core stranded` while every other test here still
        passed. Mutation-verified: deleting the dispatch branch fails this and nothing else.
        """
        import io
        from contextlib import redirect_stdout
        from escuchito_core import cli, config

        self.assertIn("stranded", cli.ROLES)
        self.assertIn("stranded", cli.USAGE)
        real_load = config.load
        config.load = lambda *a, **k: self.paths
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli._dispatch("stranded", [])
        finally:
            config.load = real_load
        self.assertEqual(code, 0)
        self.assertIn("No stranded pulls", out.getvalue())

    async def test_listing_names_the_deficit_and_what_survives(self):
        file_ts, staged = await self._strand_one()
        code, out, _ = self._run([])
        self.assertEqual(code, 0)
        self.assertIn(str(file_ts), out)
        self.assertIn("40 frames", out)
        self.assertIn(f"{staged.stat().st_size} of", out)
        # It must also say that nothing happens on its own, because the whole design is
        # that the operator decides.
        self.assertIn("Nothing is published until you run one of those", out)
        # DEVICE-QUALIFIED. file_ts is namespaced by device because two devices can stamp
        # the same second, so a printed command that omits --device is one an operator can
        # copy to recover a DIFFERENT device's pull.
        self.assertIn(f"--recover {file_ts} --device default", out)

    async def test_an_empty_hold_says_so_rather_than_printing_nothing(self):
        code, out, _ = self._run([])
        self.assertEqual(code, 0)
        self.assertIn("No stranded pulls", out)

    async def test_recovering_publishes_and_clears_the_hold(self):
        file_ts, staged = await self._strand_one()
        code, out, _ = self._run(["--recover", str(file_ts)])
        self.assertEqual(code, 0)
        self.assertIn("Recovered", out)
        row = self.conn.execute(
            "SELECT status, incomplete_reason FROM segments"
        ).fetchone()
        self.assertIn("truncated pull recovered by operator", row["incomplete_reason"])
        self.assertFalse(staged.exists())
        _code, after, _ = self._run([])
        self.assertIn("No stranded pulls", after)

    async def test_an_unknown_file_ts_reports_and_exits_non_zero(self):
        code, _out, err = self._run(["--recover", "42"])
        self.assertEqual(code, 1)
        self.assertIn("cannot recover", err)

    async def test_corrupt_bytes_are_refused_and_left_untouched(self):
        # The recovery raises on failed integrity evidence; the CLI must report that as a
        # message and a non-zero exit, and must NOT destroy the only copy in existence.
        file_ts, staged = await self._strand_one()
        staged.write_bytes(b"corrupted, and no longer the sha256 the marker recorded")
        code, _out, err = self._run(["--recover", str(file_ts)])
        self.assertEqual(code, 1)
        self.assertIn("cannot recover", err)
        self.assertTrue(staged.exists())
        self.assertEqual(self._counts_by_status(), {})

    async def test_routine_argument_mistakes_report_usage_not_a_traceback(self):
        # The values were read with next(tokens) and converted with a bare int(), both
        # OUTSIDE the try, so the operator handle for a data-recovery path raised
        # StopIteration or ValueError on a typo.
        for argv in (["--recover"], ["--device"], ["--recover", "nope"],
                     ["--recover", "--device", "x"]):
            with self.subTest(argv=argv):
                code, _out, err = self._run(argv)
                self.assertEqual(code, 2)
                self.assertIn("usage:", err)

    async def test_an_ambiguous_file_ts_across_devices_refuses_to_guess(self):
        # THE REVIEW FINDING. Listing shows every device; recovery used to default to
        # "default", so a copied timestamp belonging to device B could publish and DELETE
        # default's stranded material if it held the same second.
        file_ts = 1_784_768_010
        for device in ("default", "second-omi"):
            staged = self.staging_dir / f"pull-{device}-{file_ts}.blocks"
            staged.write_bytes(_encode_blocks(_frames(20)))
            write_pull_intent(staged, device_id=device, file_ts=file_ts,
                              expected_size_bytes=staged.stat().st_size + 1000)
            await reconcile(FakeSync([], staging_dir=self.staging_dir), self.conn,
                            self.media_dir, self.staging_dir, _device(), device_id=device)

        code, _out, err = self._run(["--recover", str(file_ts)])
        self.assertEqual(code, 2)
        self.assertIn("more than one device", err)
        self.assertEqual(self._counts_by_status(), {})     # nothing published
        for device in ("default", "second-omi"):
            self.assertTrue((self.staging_dir / f"pull-{device}-{file_ts}.blocks").exists())

        # Naming the device resolves it, and touches only that one.
        code, out, _err = self._run(["--recover", str(file_ts), "--device", "second-omi"])
        self.assertEqual(code, 0)
        self.assertIn("Recovered", out)
        self.assertTrue((self.staging_dir / f"pull-default-{file_ts}.blocks").exists())

    async def test_listing_honours_the_device_filter(self):
        await self._strand_one(file_ts=1_784_768_010)
        staged = self.staging_dir / "pull-second-omi-1784768099.blocks"
        staged.write_bytes(_encode_blocks(_frames(20)))
        write_pull_intent(staged, device_id="second-omi", file_ts=1_784_768_099,
                          expected_size_bytes=staged.stat().st_size + 1000)
        await reconcile(FakeSync([], staging_dir=self.staging_dir), self.conn,
                        self.media_dir, self.staging_dir, _device(), device_id="second-omi")

        _code, both, _ = self._run([])
        self.assertIn("1784768010", both)
        self.assertIn("1784768099", both)
        _code, one, _ = self._run(["--device", "second-omi"])
        self.assertNotIn("1784768010", one)
        self.assertIn("1784768099", one)

    async def test_an_unknown_option_is_refused_rather_than_ignored(self):
        code, _out, err = self._run(["--purge"])
        self.assertEqual(code, 2)
        self.assertIn("unknown option", err)
