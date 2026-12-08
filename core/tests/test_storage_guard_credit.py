"""The storage guard credits every file the drain removes (D66 group 2, DRN-FU3).

Before this, the guard warned "on-device storage DECREASED ... with no drain reported" after
real drains. Two causes, each reproduced below through the real orchestrator and drain:

* The 14:46:02 sequence on 0.2.8 (2026-10-14): the run published one file and reported
  success at its end, the guard's next tick spent that report while the storage reading was
  still the old one, and the reading that showed the drop (up to one 8 s vitals cycle later)
  then had no report left to match.
* The 0.2.6 multi-file drains: success was reported only when the whole run ended, so every
  storage reading taken mid-run showed a drop with nothing reported yet; a run that ended
  "stalled" or "not-ready" after publishing reported nothing at all.

Storage falling with no file removed must still warn: that is the alarm for a reformat or a
bad status read, and a fix that silenced it would hide the one loss that matters.
"""
import time
import unittest
from datetime import datetime, timezone

from escuchito_core.capture.device_sync.pipeline import reconcile
from escuchito_core.capture.device_sync.storage_sync import ListError, ReadNotReadyError
from escuchito_core.pipeline import storage_guard as guard

from tests.test_device_sync import _Base, FakeSync, _device, _frames


GUARD_LOG = guard.log.name
GRACE_S = getattr(guard.GuardConfig(), "decrease_grace_s", 0.0)

PUBLISHED_TS, PUBLISHED_SIZE = 1_792_001_566, 737_000   # session 286, 14:46:00
ACTIVE_TS, ACTIVE_SIZE = 1_792_014_295, 192_280         # the file being recorded into


class FakeClock:
    def __init__(self):
        self.value = time.time()

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += float(seconds)


def _observe(conn, used, files, at=None):
    """Write one storage reading as the vitals loop does (device_runtime._persist_device_meta)."""
    stamp = datetime.now(timezone.utc) if at is None else datetime.fromtimestamp(at, timezone.utc)
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [(guard.M_STORAGE_USED, str(used)), (guard.M_STORAGE_FILES, str(files)),
         (guard.M_LAST_SEEN_AT, str(int(time.time()))),
         ("device.storage_updated_at", stamp.isoformat())],
    )


class _GuardBase(_Base):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.guard = guard.StorageGuard(self.conn, clock=self.clock)

    def tick(self, seconds=1.0):
        self.clock.advance(seconds)
        return self.guard.tick()

    def assert_no_loss_warning(self, *ticks):
        """Run the ticks (seconds each) and fail on any DECREASED warning they log."""
        with self.assertNoLogs(GUARD_LOG, level="WARNING"):
            for seconds in ticks:
                self.tick(seconds)

    def settle(self):
        """Ticks across the whole grace window, as the 1 Hz supervisor would."""
        return [1.0] * (int(GRACE_S) + 2)


class DrainCreditTest(_GuardBase):
    async def test_the_1446_sequence_is_not_a_loss(self):
        """Live 2026-10-14 14:45:41 to 14:46:02: used 929,280 -> 192,280, files 2 -> 1."""
        _observe(self.conn, PUBLISHED_SIZE + ACTIVE_SIZE, 2)
        self.tick()                                   # the guard knows the pre-drain reading
        fake = FakeSync([(PUBLISHED_TS, PUBLISHED_SIZE, True),
                         (ACTIVE_TS, ACTIVE_SIZE, False)])
        orch = self._make_orch(fake)

        await self._connect(orch)                     # publishes 737,000 B, defers the active file
        self.assertEqual(len(self._sessions()), 1)

        # The guard ticks before the next vitals cycle has read storage again ...
        self.assert_no_loss_warning(1.0)
        # ... and then the reading that shows the drop arrives.
        _observe(self.conn, ACTIVE_SIZE, 1)
        self.assert_no_loss_warning(*self.settle())

    async def test_readings_taken_mid_run_are_credited_file_by_file(self):
        """The 0.2.6 multi-file drains: one warning after every publish of the run."""
        files = [(1_791_717_722, 2_750_880, True), (1_791_717_337, 1_106_160, True),
                 (1_791_716_411, 1_362_240, True)]
        used = sum(size for _ts, size, _c in files)
        _observe(self.conn, used, len(files))
        self.tick()
        fake = FakeSync(files)

        def vitals_cycle_between_files(entry):
            # What the vitals loop sees while the drain runs: everything already pulled is
            # gone from the pendant, and the guard ticks before the run ends.
            gone = [size for ts, size, _c in files if ts not in fake.present_ts()]
            _observe(self.conn, used - sum(gone), len(files) - len(gone))
            for _ in self.settle():
                self.tick()

        fake._on_pull = vitals_cycle_between_files
        orch = self._make_orch(fake)
        with self.assertNoLogs(GUARD_LOG, level="WARNING"):
            await self._connect(orch)
            _observe(self.conn, 0, 0)
            for _ in self.settle():
                self.tick()
        self.assertEqual(len(self._sessions()), 3)

    async def test_a_run_that_ends_not_ready_after_publishing_is_credited(self):
        """DRN-FU3: a run ending "not-ready" (or "stalled") credited no drain at all."""
        older_ts, older_size = 1_791_825_845, 7_800_320
        _observe(self.conn, PUBLISHED_SIZE + older_size, 2)
        self.tick()

        def refuse_the_second_read(entry):
            if entry.file_ts == older_ts:
                raise ReadNotReadyError(older_ts, 0, older_size)

        fake = FakeSync([(older_ts, older_size, True), (PUBLISHED_TS, PUBLISHED_SIZE, True)],
                        on_pull=refuse_the_second_read)
        orch = self._make_orch(fake)

        await self._connect(orch)                     # newest first: publishes, then not-ready
        self.assertEqual(orch.sync_state, "preparing")
        self.assertEqual(len(self._sessions()), 1)

        _observe(self.conn, older_size, 1)
        self.assert_no_loss_warning(*self.settle())


class LossStillWarnsTest(_GuardBase):
    async def test_storage_falling_with_no_drain_warns(self):
        """A reformat or a bad status read: nothing removed a file, storage fell anyway."""
        _observe(self.conn, PUBLISHED_SIZE + ACTIVE_SIZE, 2)
        self.tick()
        _observe(self.conn, ACTIVE_SIZE, 1)
        with self.assertLogs(GUARD_LOG, level="WARNING") as caught:
            for _ in self.settle():
                self.tick()
        warnings = [line for line in caught.output
                    if "DECREASED" in line and "no drain reported" in line]
        self.assertEqual(len(warnings), 1, caught.output)
        self.assertIn("929280 -> 192280", warnings[0])
        self.assertIn("files 2 -> 1", warnings[0])


    def removed(self, size):
        guard.record_file_removed(self.conn, size, clock=self.clock)

    def warnings_over(self, ticks):
        with self.assertLogs(GUARD_LOG, level="INFO") as caught:
            guard.log.info("start")             # assertLogs needs one line to pass empty
            for seconds in ticks:
                self.tick(seconds)
        return [line for line in caught.output if line.startswith("WARNING")], caught.output

    def test_a_fall_larger_than_the_credit_still_warns(self):
        """A drain does not excuse what it did not remove: 737,000 B credited, 1.2 MB gone."""
        _observe(self.conn, 2_000_000, 3, at=self.clock())
        self.tick()
        self.removed(PUBLISHED_SIZE)
        self.clock.advance(1)
        _observe(self.conn, 800_000, 1, at=self.clock())
        warnings, _ = self.warnings_over(self.settle())
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("used 2000000 -> 800000, files 3 -> 1", warnings[0])
        self.assertIn("no drain reported for 463000 bytes and 1 file(s) of it", warnings[0])

    def test_fewer_files_with_bytes_unchanged_is_the_start_up_clean_up(self):
        """Q2: files 50 -> 49 at 10:38:01 with used 210,085,920 unchanged (a 0-byte file)."""
        _observe(self.conn, 210_085_920, 50, at=self.clock())
        self.tick()
        _observe(self.conn, 210_085_920, 49, at=self.clock())
        warnings, output = self.warnings_over(self.settle())
        self.assertEqual(warnings, [])
        self.assertTrue(any("start-up clean-up" in line and "files 50 -> 49" in line
                            for line in output), output)

    def test_fewer_files_while_bytes_rose_is_a_loss(self):
        """GRDCR-01: a lost file hidden by the active file's growth is not the clean-up."""
        _observe(self.conn, 1_000_000, 3, at=self.clock())
        self.tick()
        _observe(self.conn, 1_006_000, 2, at=self.clock())
        warnings, _ = self.warnings_over(self.settle())
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("used 1000000 -> 1006000, files 3 -> 2", warnings[0])
        self.assertIn("no drain reported for 0 bytes and 1 file(s) of it", warnings[0])

    def test_a_drain_credited_after_the_start_up_clean_up_is_not_a_loss(self):
        """GRDRG1O-001 (a): the clean-up's 0-byte fall must not spend the drained file's credit."""
        _observe(self.conn, 5_000_000, 50, at=self.clock())
        self.tick()
        _observe(self.conn, 5_000_000, 49, at=self.clock())   # power-on clean-up of a 0 B file
        self.assert_no_loss_warning(1.0)
        self.removed(PUBLISHED_SIZE)                          # the drain removes file A
        self.assert_no_loss_warning(1.0)
        _observe(self.conn, 5_000_000 - PUBLISHED_SIZE, 48, at=self.clock())   # A gone
        warnings, output = self.warnings_over(self.settle())
        self.assertEqual(warnings, [])
        self.assertEqual(len([line for line in output if "start-up clean-up" in line]), 1, output)

    def test_a_drain_shown_before_its_credit_with_the_start_up_clean_up_is_not_a_loss(self):
        """GRDRG1O-001 (b): the clean-up and the drained file fall in one debt window."""
        _observe(self.conn, 5_000_000, 50, at=self.clock())
        self.tick()
        _observe(self.conn, 5_000_000, 49, at=self.clock())   # power-on clean-up of a 0 B file
        self.assert_no_loss_warning(1.0)
        _observe(self.conn, 5_000_000 - PUBLISHED_SIZE, 48, at=self.clock())   # A gone ...
        self.assert_no_loss_warning(1.0)
        self.removed(PUBLISHED_SIZE)                          # ... before the drain's report
        warnings, output = self.warnings_over(self.settle())
        self.assertEqual(warnings, [])
        self.assertEqual(len([line for line in output if "start-up clean-up" in line]), 1, output)

    def test_leftover_credit_cannot_excuse_a_later_fall(self):
        """The pendant recorded while it drained, so the reading fell less than the credit."""
        _observe(self.conn, 1_000_000, 2, at=self.clock())
        self.tick()
        self.removed(PUBLISHED_SIZE)
        self.clock.advance(1)
        _observe(self.conn, 1_000_000 - PUBLISHED_SIZE + 5_000, 1, at=self.clock())
        self.assert_no_loss_warning(1.0)       # 5,000 B of credit left over and dropped
        _observe(self.conn, 1_000_000 - PUBLISHED_SIZE, 1, at=self.clock())
        warnings, _ = self.warnings_over(self.settle())
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("no drain reported for 5000 bytes", warnings[0])

    def test_a_file_paid_by_count_alone_leaves_no_byte_credit(self):
        """GRDTN-001: a drained file's bytes are paid with that file, never kept apart from it."""
        _observe(self.conn, 1_000_000, 3, at=self.clock())
        self.tick()
        _observe(self.conn, 1_006_000, 2, at=self.clock())   # count fell, the bytes moved
        self.assert_no_loss_warning(1.0)
        self.removed(50)                                      # pays that file
        self.assert_no_loss_warning(1.0)
        _observe(self.conn, 1_005_950, 2, at=self.clock())    # a real 50-byte loss
        warnings, _ = self.warnings_over(self.settle())
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("used 1006000 -> 1005950, files 2 -> 2", warnings[0])
        self.assertIn("no drain reported for 50 bytes and 0 file(s) of it", warnings[0])

    def test_credit_waits_for_a_reading_that_comes_late(self):
        """The link dropped right after the publish; the next reading is hours later."""
        _observe(self.conn, PUBLISHED_SIZE + ACTIVE_SIZE, 2, at=self.clock())
        self.tick()
        self.removed(PUBLISHED_SIZE)
        self.assert_no_loss_warning(*([60.0] * 120))   # two hours of ticks, no new reading
        _observe(self.conn, ACTIVE_SIZE, 1, at=self.clock())
        self.assert_no_loss_warning(*self.settle())

    def test_a_reading_taken_before_the_report_is_credited_within_the_grace(self):
        """The vitals loop read storage between the READ that deleted the file and its report."""
        _observe(self.conn, PUBLISHED_SIZE + ACTIVE_SIZE, 2, at=self.clock())
        self.tick()
        _observe(self.conn, ACTIVE_SIZE, 1, at=self.clock())
        self.assert_no_loss_warning(1.0, 1.0)
        self.removed(PUBLISHED_SIZE)
        self.assert_no_loss_warning(*self.settle())


class ReconcileCreditTest(_GuardBase):
    """A file the READ deleted but the run did not publish is credited when reconcile does (C22).

    The LIST that confirms a READ fails, or the app stops between the READ and the publish: the
    pendant has deleted the file, the audio sits in staging, and the reading shows the fall. The
    next drain's reconcile publishes it, and that publish is the drain's report of the removal.
    """

    def _strand_on_the_confirming_list(self):
        """A pendant whose LIST fails right after the READ that deleted the closed file."""
        def the_confirming_list_fails(entry):
            if entry.file_ts == PUBLISHED_TS:
                fake._list_error = ListError("0xff on confirmation")

        fake = FakeSync([(PUBLISHED_TS, PUBLISHED_SIZE, True), (ACTIVE_TS, ACTIVE_SIZE, False)],
                        staging_dir=self.staging_dir, real_staging=True,
                        frames_by_ts={PUBLISHED_TS: _frames(4)},
                        on_pull=the_confirming_list_fails)
        return fake

    async def test_a_pull_recovered_by_reconcile_is_not_a_loss(self):
        _observe(self.conn, PUBLISHED_SIZE + ACTIVE_SIZE, 2)
        self.tick()
        fake = self._strand_on_the_confirming_list()
        orch = self._make_orch(fake)

        await self._connect(orch)                     # READ deletes the file; its LIST fails
        self.assertEqual(orch.sync_error, "list_error")
        self.assertEqual(self._sessions(), [])

        _observe(self.conn, ACTIVE_SIZE, 1)           # the vitals loop sees the fall
        self.assert_no_loss_warning(1.0, 1.0)
        fake._list_error = None
        await orch.manual_drain()                     # the next drain's reconcile publishes it
        self.assertEqual(len(self._sessions()), 1)
        self.assert_no_loss_warning(*self.settle())

    async def test_reconcile_reports_the_listed_bytes_of_what_it_published(self):
        fake = self._strand_on_the_confirming_list()
        orch = self._make_orch(fake)
        await self._connect(orch)

        summary = await reconcile(FakeSync([(ACTIVE_TS, ACTIVE_SIZE, False)]), self.conn,
                                  self.media_dir, self.staging_dir, _device())

        self.assertEqual(summary.recovered, 1)
        self.assertEqual((summary.removed_bytes, summary.removed_files), (PUBLISHED_SIZE, 1))


if __name__ == "__main__":
    unittest.main()
