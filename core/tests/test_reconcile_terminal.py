"""Reconcile must decide each staged pull once, not on every pass (ruling C22).

Five staged files "parsed to 0 frames; LEAVING it for a human" kept 0.2.6 and 0.2.8 in a loop:
one extra device LIST and six log lines every 9.4 s while the pendant was connected, for days.
Each was the 0-byte copy of a file the pendant had listed at 0 bytes and then dropped
(diagnosis: reviews/2026-10-14/staged-diag in the vault). Two rules end it:

  - an intent for a file the pendant listed at 0 bytes, now absent from an authoritative LIST,
    whose staging copy is also 0 bytes, has nothing to lose: its staging and marker are removed;
  - a finalized pull whose staging parses to no frames is decided once and held, like STRANDED:
    later passes skip it, so it costs no ERROR line and no device LIST.

Seams: ``reconcile()`` with the shared ``FakeSync`` (LIST only); ``reconcile()`` and ``drain()``
over the real ``StorageSync`` talking to ``_Pendant``, which answers storage commands as firmware
3.0.19 does; and the orchestrator's drain, which reconciles first, over ``FakeSync``.
"""

import logging
import unittest

from escuchito_core.capture.device_sync.manifest import (
    marker_path_for,
    write_pending_marker,
    write_pull_intent,
)
from escuchito_core.capture.device_sync.pipeline import (
    StalledReads,
    drain,
    reconcile,
    synced_file_ts_set,
)
from escuchito_core.capture.device_sync.storage_sync import ListError

from tests.test_device_sync import FakeSync, _Base, _device, _encode_blocks, _frames
from tests.test_drain_empty_file import _Pendant, _sync

PIPELINE_LOG = "escuchito_core.capture.device_sync.pipeline"

# The last of the five from 2026-10-14: listed at 0 bytes, READ stalled, then dropped.
EMPTY_TS = 1_791_999_518


class ZeroByteIntentTest(_Base):
    """An intent whose file the pendant listed at 0 bytes, and whose staging holds 0 bytes."""

    def _paths(self, file_ts):
        staged = self.staging_dir / f"pull-default-{file_ts}.blocks"
        return staged, marker_path_for(staged)

    async def _reconcile(self, sync=None):
        sync = sync if sync is not None else FakeSync([], staging_dir=self.staging_dir)
        return await reconcile(sync, self.conn, self.media_dir, self.staging_dir, _device())

    async def test_a_0_byte_intent_for_a_file_now_gone_is_cleared_at_info(self):
        staged, marker = self._paths(EMPTY_TS)
        staged.write_bytes(b"")
        write_pull_intent(staged, device_id="default", file_ts=EMPTY_TS, expected_size_bytes=0)

        with self.assertLogs(PIPELINE_LOG, level="DEBUG") as logs:
            summary = await self._reconcile()

        self.assertFalse(staged.exists())
        self.assertFalse(marker.exists())
        self.assertEqual(summary.invalid, 0)
        self.assertEqual([r.getMessage() for r in logs.records if r.levelno >= logging.WARNING],
                         [])
        self.assertEqual(self._counts_by_status(), {})          # nothing published
        self.assertEqual(summary.empty_cleared, 1)
        # Nothing was published, so the storage guard has no removal credit from this pass;
        # the pendant's own clean-up of an empty file is the guard's no-audio-lost case.
        self.assertEqual((summary.removed_files, summary.removed_bytes), (0, 0))

    # The rule is narrow on purpose. The tests below pin what it must NOT reach, and pass on
    # the code before the rule too: that is the point of them.

    async def test_any_byte_in_staging_is_never_cleared(self):
        staged, marker = self._paths(EMPTY_TS)
        staged.write_bytes(b"\x00")                  # one byte; parses to no frames
        write_pull_intent(staged, device_id="default", file_ts=EMPTY_TS, expected_size_bytes=0)

        await self._reconcile()

        self.assertEqual(staged.read_bytes(), b"\x00")
        self.assertTrue(marker.exists())

    async def test_audio_staged_for_a_file_listed_at_0_bytes_is_still_recovered(self):
        # Whatever the listing said, frames in staging are a recording, published as before.
        staged, marker = self._paths(EMPTY_TS)
        staged.write_bytes(_encode_blocks(_frames(3)))
        write_pull_intent(staged, device_id="default", file_ts=EMPTY_TS, expected_size_bytes=0)

        summary = await self._reconcile()

        self.assertEqual(summary.recovered, 1)
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assertFalse(staged.exists() or marker.exists())

    async def test_an_intent_with_no_listed_size_is_not_taken_for_a_0_byte_listing(self):
        # None means no size was recorded, which proves nothing about the device's copy.
        staged, marker = self._paths(EMPTY_TS)
        staged.write_bytes(b"")
        write_pull_intent(staged, device_id="default", file_ts=EMPTY_TS)

        await self._reconcile()

        self.assertTrue(staged.exists())
        self.assertTrue(marker.exists())

    async def test_a_0_byte_intent_is_left_alone_without_an_authoritative_list(self):
        staged, marker = self._paths(EMPTY_TS)
        staged.write_bytes(b"")
        write_pull_intent(staged, device_id="default", file_ts=EMPTY_TS, expected_size_bytes=0)

        summary = await self._reconcile(FakeSync([], staging_dir=self.staging_dir,
                                                 list_error=ListError("0xff")))

        self.assertTrue(summary.list_unavailable)
        self.assertTrue(staged.exists())
        self.assertTrue(marker.exists())


class UnparseablePullTest(_Base):
    """A pull whose device copy is gone and whose staging parses to no frames is decided once."""

    _paths = ZeroByteIntentTest._paths
    _reconcile = ZeroByteIntentTest._reconcile

    async def _assert_decided_once(self, staged, marker, held_bytes):
        first = await self._reconcile()
        self.assertEqual(first.invalid, 1)               # decided: a human's, said once at ERROR

        fake = FakeSync([], staging_dir=self.staging_dir)
        with self.assertNoLogs(PIPELINE_LOG, level="WARNING"):
            second = await self._reconcile(fake)

        self.assertEqual(fake.list_calls, 0)             # no device LIST for a decided pull
        self.assertEqual(second.invalid, 0)
        self.assertEqual(second.examined, 0)
        self.assertEqual(staged.read_bytes(), held_bytes)   # kept for a human, as before
        self.assertTrue(marker.exists())
        self.assertEqual(self._counts_by_status(), {})
        self.assertEqual(second.unparseable_held, 1)

    async def test_the_2026_10_14_shape_is_decided_once_then_held(self):
        # The five as they sat in staging: finalized, listed at 0 bytes, 0 bytes staged.
        staged, marker = self._paths(EMPTY_TS)
        staged.write_bytes(b"")
        write_pending_marker(staged, device_id="default", file_ts=EMPTY_TS,
                             expected_size_bytes=0)
        await self._assert_decided_once(staged, marker, b"")

    async def test_bytes_that_parse_to_no_frames_are_decided_once_and_kept(self):
        # An intent rolled forward this pass reaches the same verdict, with bytes to keep.
        staged, marker = self._paths(EMPTY_TS)
        staged.write_bytes(b"\x00" * 440)                # one block of padding: no frames
        write_pull_intent(staged, device_id="default", file_ts=EMPTY_TS,
                          expected_size_bytes=440)
        await self._assert_decided_once(staged, marker, b"\x00" * 440)

    async def test_a_human_clears_a_held_pull_by_deleting_its_staged_file(self):
        staged, marker = self._paths(EMPTY_TS)
        staged.write_bytes(b"\x00" * 440)
        write_pending_marker(staged, device_id="default", file_ts=EMPTY_TS,
                             expected_size_bytes=440)
        await self._reconcile()                          # decided and held

        staged.unlink()                                  # the human's whole step
        fake = FakeSync([], staging_dir=self.staging_dir)
        with self.assertNoLogs(PIPELINE_LOG, level="WARNING"):
            summary = await self._reconcile(fake)

        self.assertFalse(marker.exists())
        self.assertEqual(fake.list_calls, 0)             # nothing left that needs the device
        self.assertEqual(summary.already_resolved, 1)
        self.assertEqual(self._counts_by_status(), {})

    async def test_a_recording_that_reuses_a_held_file_ts_is_still_drained(self):
        # The CV1 clock rewinds on reboot (L16), so a new recording can carry a held pull's
        # file_ts. Unlike STRANDED (a real recording's only copy), a held copy has no frames,
        # so it must not keep a real recording on the pendant: the pull goes ahead over it,
        # as it did when reconcile discarded the copy on seeing the file_ts listed again.
        # Passes before the change too; it pins that the new state is not a refusal.
        staged, marker = self._paths(EMPTY_TS)
        staged.write_bytes(b"\x00" * 440)
        write_pending_marker(staged, device_id="default", file_ts=EMPTY_TS,
                             expected_size_bytes=440)
        gone = _Pendant([], self.staging_dir)
        decided = await reconcile(_sync(gone, self.staging_dir), self.conn, self.media_dir,
                                  self.staging_dir, _device())
        self.assertEqual(decided.invalid, 1)

        frames = _frames(6)
        back = _Pendant([(EMPTY_TS, frames)], self.staging_dir)
        summary = await drain(_sync(back, self.staging_dir), self.conn, self.media_dir,
                              _device(), stalled_reads=StalledReads())

        self.assertEqual(summary.files_published, 1)
        self.assertIn(EMPTY_TS, synced_file_ts_set(self.conn))
        self.assertFalse(staged.exists())
        self.assertFalse(marker.exists())
        seg = self.conn.execute("SELECT media_path, frame_count FROM segments").fetchone()
        self.assertEqual(seg["frame_count"], len(frames))


class DrainLoopTest(_Base):
    """The symptom itself, through the orchestrator's drain-start reconcile."""

    # The five from staging on 2026-10-14, and the pendant's file being recorded into.
    FIVE = (1_791_241_996, 1_791_576_488, 1_791_579_396, 1_791_993_746, 1_791_999_518)
    ACTIVE_TS = 1_792_014_295

    async def _lists_in_one_drain(self, orch, fake):
        before = fake.list_calls
        await orch.manual_drain()
        return fake.list_calls - before

    async def test_held_pulls_cost_a_drain_no_device_list(self):
        for ts in self.FIVE:
            staged = self.staging_dir / f"pull-default-{ts}.blocks"
            staged.write_bytes(b"")
            write_pending_marker(staged, device_id="default", file_ts=ts, expected_size_bytes=0)
        fake = FakeSync([(self.ACTIVE_TS, 4840, False)], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        await self._connect(orch)                        # the reconnect drain decides all five

        with self.assertNoLogs(PIPELINE_LOG, level="WARNING"):
            held = await self._lists_in_one_drain(orch, fake)

        for staged in self.staging_dir.glob("*.blocks"):
            staged.unlink()                              # a human clears them
        await orch.manual_drain()
        self.assertEqual(sorted(self.staging_dir.iterdir()), [])
        empty = await self._lists_in_one_drain(orch, fake)

        self.assertEqual(held, empty)


if __name__ == "__main__":
    unittest.main()
