"""The Empty pendant run as a pure state machine (design rulings D52 and D58, brief ruling 6).

Events in, actions out, the clock passed in: no Bluetooth, no asyncio, no timers. The
driver that carries the actions out over a ``StorageSync`` is tested elsewhere; here every
rule of ruling 6 is driven one event at a time.
"""
import logging
import unittest

from escuchito_core.capture.device_sync import empty_run as er

ADDRESS = "ABCDEF01-2345-4ABC-8DEF-0123456789A0"
T0 = 1_800_000_000.0


def kinds(actions):
    """The actions that touch the pendant or a timer, by name; log lines are left out."""
    return [type(a).__name__ for a in actions if not isinstance(a, er.Log)]


def logs(actions):
    return [a.message for a in actions if isinstance(a, er.Log)]


class _Harness:
    """Feeds one run and remembers the last timer it asked for."""

    def __init__(self):
        self.run = er.EmptyRun(route="paired", address=ADDRESS)
        self.now = T0
        self.timer = None
        self.all: list = []

    def feed(self, event, *, after=0.0):
        self.now += after
        actions = self.run.handle(event, now=self.now)
        for action in actions:
            if isinstance(action, er.StartTimer):
                self.timer = action
        self.all.extend(actions)
        return actions

    def start(self, count):
        self.feed(er.Start())
        return self.feed(er.StatusRead(count))

    def fire(self, *, after=None):
        timer = self.timer
        return self.feed(er.TimerFired(timer.id), after=timer.seconds if after is None else after)

    def reply_0(self):
        """Reply 0, then the settle wait runs out: the actions of the count read it starts."""
        self.feed(er.Reply(b"\x00"))
        return self.fire()

    @property
    def status(self):
        return self.run.status


class MainLoopTest(unittest.TestCase):
    def test_a_run_deletes_index_zero_until_the_count_is_zero(self):
        h = _Harness()
        self.assertEqual(kinds(h.feed(er.Start())), ["ReadStatus", "StartTimer"])
        self.assertEqual(h.timer.seconds, 10.0)
        self.assertEqual(kinds(h.feed(er.StatusRead(3))), ["Delete", "StartTimer"])
        self.assertEqual(h.timer.seconds, 35.0)
        for left in (2, 1):
            self.assertEqual(kinds(h.feed(er.Reply(b"\x00"))), ["StartTimer"])
            self.assertEqual(h.timer.seconds, er.COUNT_SETTLE_S)
            self.assertEqual(kinds(h.fire()), ["ReadStatus", "StartTimer"])
            self.assertEqual(kinds(h.feed(er.StatusRead(left))), ["Delete", "StartTimer"])
        self.assertEqual(kinds(h.reply_0()), ["ReadStatus", "StartTimer"])
        actions = h.feed(er.StatusRead(0))
        self.assertEqual(kinds(actions), ["Ended"])
        self.assertEqual(h.status.state, "ended")
        self.assertEqual(h.status.outcome, "emptied")
        self.assertEqual((h.status.deleted, h.status.remaining), (3, 0))
        self.assertEqual(sum(1 for a in h.all if isinstance(a, er.Delete)), 3)

    def test_reply_0_reads_the_count_again_once_it_settles(self):
        h = _Harness()
        h.start(5)
        actions = h.reply_0()
        self.assertEqual(kinds(actions), ["ReadStatus", "StartTimer"])
        self.assertEqual(h.timer.seconds, er.STATUS_DEADLINE_S)
        # No second delete goes out before the count is read.
        self.assertEqual(kinds(h.feed(er.Reply(b"\x00"))), [])
        self.assertEqual(kinds(h.feed(er.StatusRead(4))), ["Delete", "StartTimer"])


class SettleTest(unittest.TestCase):
    """Reply 0, then a wait before the count is read (coordinator ruling C17): stock 3.0.19
    fetches the count the status read returns at most every 2 s (``storage.c:140-156``)."""

    def test_reply_0_starts_the_settle_wait_and_reads_nothing(self):
        h = _Harness()
        h.start(5)
        actions = h.feed(er.Reply(b"\x00"))
        self.assertEqual(kinds(actions), ["StartTimer"])
        self.assertEqual(h.timer.seconds, er.COUNT_SETTLE_S)
        self.assertEqual(er.COUNT_SETTLE_S, 2.5)
        self.assertEqual((h.status.reply, h.status.state), (0, "running"))

    def test_the_settle_timer_reads_the_count(self):
        h = _Harness()
        h.start(5)
        h.feed(er.Reply(b"\x00"))
        self.assertEqual(kinds(h.fire()), ["ReadStatus", "StartTimer"])
        self.assertEqual(h.timer.seconds, er.STATUS_DEADLINE_S)
        self.assertEqual(kinds(h.feed(er.StatusRead(4))), ["Delete", "StartTimer"])
        self.assertEqual((h.status.deleted, h.status.remaining), (1, 4))

    def test_cancel_while_settling_ends_at_once(self):
        h = _Harness()
        h.start(5)
        h.feed(er.Reply(b"\x00"))
        settling = h.timer
        actions = h.feed(er.Cancel())                 # no delete is out: nothing to wait for
        self.assertEqual(kinds(actions), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.delete_unanswered), ("cancelled", False))
        self.assertEqual(h.feed(er.TimerFired(settling.id), after=er.COUNT_SETTLE_S), [])
        self.assertEqual(sum(1 for a in h.all if isinstance(a, er.Delete)), 1)
        self.assertEqual(sum(1 for a in h.all if isinstance(a, er.ReadStatus)), 1)

    def test_a_lost_link_while_settling_ends_with_no_delete_out(self):
        h = _Harness()
        h.start(5)
        h.feed(er.Reply(b"\x00"))
        self.assertEqual(kinds(h.feed(er.LinkLost())), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.delete_unanswered), ("link_lost", False))
        self.assertEqual(h.fire(), [])

    def test_a_timer_of_an_earlier_step_is_still_void_while_settling(self):
        h = _Harness()
        h.start(5)
        deadline = h.timer                            # the delete's reply deadline
        h.feed(er.Reply(b"\x00"))
        self.assertEqual(h.feed(er.TimerFired(deadline.id), after=er.REPLY_DEADLINE_S), [])
        self.assertEqual(h.feed(er.StatusRead(4)), [])     # no read is out while settling
        self.assertEqual((h.status.state, h.status.remaining), ("running", 5))
        self.assertEqual(kinds(h.fire(after=0.0)), ["ReadStatus", "StartTimer"])


class DeadlineTest(unittest.TestCase):
    def test_one_silent_delete_ends_the_run_with_the_restart_advice(self):
        h = _Harness()
        h.start(4)
        self.assertEqual(h.timer.seconds, 35.0)
        actions = h.fire()
        self.assertEqual(kinds(actions), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "no_reply"))
        self.assertTrue(h.status.delete_unanswered)
        self.assertEqual(er.ADVICE[h.status.reason], "restart")
        # Nothing is sent after it: no second delete, no read.
        self.assertEqual(sum(1 for a in h.all if isinstance(a, er.Delete)), 1)

    def test_the_status_read_deadline_ends_the_run(self):
        h = _Harness()
        h.start(4)
        h.reply_0()
        self.assertEqual(h.timer.seconds, 10.0)
        actions = h.fire()
        self.assertEqual(kinds(actions), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "status_timeout"))
        self.assertEqual(er.ADVICE[h.status.reason], "try_again")
        self.assertFalse(h.status.delete_unanswered)
        # The read that answers late changes nothing.
        self.assertEqual(h.feed(er.StatusRead(3)), [])
        self.assertEqual(h.status.remaining, 4)

    def test_a_timer_of_an_earlier_step_is_void(self):
        h = _Harness()
        h.feed(er.Start())
        first = h.timer
        h.feed(er.StatusRead(2))            # the read answered: its deadline no longer counts
        self.assertEqual(h.feed(er.TimerFired(first.id), after=10.0), [])
        self.assertEqual(h.status.state, "running")


class StrayReplyTest(unittest.TestCase):
    def test_a_reply_with_no_delete_out_is_logged_and_not_counted(self):
        h = _Harness()
        h.feed(er.Start())
        actions = h.feed(er.Reply(b"\x00"))          # the first count is still being read
        self.assertEqual(kinds(actions), [])
        self.assertEqual(len(logs(actions)), 1)
        self.assertIn("no delete out", logs(actions)[0])
        self.assertIsNone(h.status.reply)
        h.feed(er.StatusRead(2))
        h.feed(er.Reply(b"\x00"))
        actions = h.feed(er.Reply(b"\x00"))          # a second reply to one delete
        self.assertEqual(kinds(actions), [])
        self.assertEqual(len(logs(actions)), 1)
        # Deleted counts the status reads only; neither stray reply moved it.
        self.assertEqual(h.status.deleted, 0)

    def test_a_late_reply_after_the_run_ended_changes_nothing(self):
        h = _Harness()
        h.start(4)
        h.fire()                                     # the delete went unanswered
        ended = h.status
        for late in (b"\x00", b"\x09", b"\x08", b"\x07"):
            self.assertEqual(h.feed(er.Reply(late)), [])
        self.assertEqual(h.status, ended)

    def test_no_action_after_the_run_has_ended(self):
        h = _Harness()
        h.start(1)
        h.reply_0()
        h.feed(er.StatusRead(0))
        self.assertEqual(h.status.outcome, "emptied")
        ended = h.status
        timer = h.timer
        for event in (er.Start(), er.StatusRead(3), er.StatusReadFailed("x"), er.Reply(b"\x00"),
                      er.TimerFired(timer.id), er.Cancel(), er.LinkLost(),
                      er.DeleteRefused("x"), er.WriteFailed("x")):
            self.assertEqual(h.feed(event, after=60.0), [], event)
        self.assertEqual(h.status, ended)


class NotReadyTest(unittest.TestCase):
    def _nine_until_it_stops(self, h, limit=100):
        """Answer every delete 9 and let each wait run out; return how many 9s it took."""
        for nines in range(1, limit):
            actions = h.feed(er.Reply(b"\x09"))
            if h.status.state == "ended":
                return nines, actions
            self.assertEqual(kinds(actions), ["StartTimer"])
            self.assertEqual(h.timer.seconds, 30.0)
            self.assertEqual(kinds(h.fire()), ["ReadStatus", "StartTimer"])
            self.assertEqual(kinds(h.feed(er.StatusRead(h.status.remaining))), ["Delete", "StartTimer"])
        self.fail("reply 9 never ended the run")

    def test_not_ready_waits_and_the_limit_counts_per_stretch(self):
        h = _Harness()
        h.start(6)
        nines, actions = self._nine_until_it_stops(h)
        # 20 waits of 30 s are the 10 minutes a stretch may last; the 21st 9 ends the run.
        self.assertEqual(nines, 21)
        self.assertEqual(kinds(actions), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "not_ready_too_long"))
        self.assertEqual(er.ADVICE[h.status.reason], "restart")
        self.assertEqual(h.status.reply, 9)
        self.assertFalse(h.status.delete_unanswered)

    def test_a_late_timer_counts_its_whole_wait(self):
        h = _Harness()
        h.start(6)
        h.feed(er.Reply(b"\x09"))
        h.fire(after=400.0)                     # the wait ran 400 s, not 30
        h.feed(er.StatusRead(6))
        for _ in range(7):                      # 400 + 7 x 30 = 610 s: the 7th 9 is past it
            h.feed(er.Reply(b"\x09"))
            if h.status.state == "ended":
                break
            h.fire()
            h.feed(er.StatusRead(6))
        self.assertEqual(h.status.reason, "not_ready_too_long")

    def test_a_successful_delete_resets_the_not_ready_stretch(self):
        h = _Harness()
        h.start(30)
        for _ in range(15):                     # 7.5 minutes of 9s
            h.feed(er.Reply(b"\x09"))
            h.fire()
            h.feed(er.StatusRead(30))
        h.reply_0()                             # a delete succeeds
        h.feed(er.StatusRead(29))
        nines, _ = self._nine_until_it_stops(h)
        self.assertEqual(nines, 21)             # a whole new stretch
        self.assertEqual(h.status.deleted, 1)

    def test_a_count_that_fell_also_resets_the_stretch(self):
        h = _Harness()
        h.start(30)
        for _ in range(15):
            h.feed(er.Reply(b"\x09"))
            h.fire()
            h.feed(er.StatusRead(30))
        h.feed(er.Reply(b"\x09"))
        h.fire()
        h.feed(er.StatusRead(29))               # answered 9, yet the count fell
        nines, _ = self._nine_until_it_stops(h)
        self.assertEqual(nines, 21)


class OtherRepliesTest(unittest.TestCase):
    def test_reply_8_then_count_0_is_emptied(self):
        h = _Harness()
        h.start(1)
        actions = h.feed(er.Reply(b"\x08"))
        self.assertEqual(kinds(actions), ["StartTimer"])
        self.assertEqual(h.timer.seconds, 3.0)
        self.assertEqual(kinds(h.fire()), ["ReadStatus", "StartTimer"])
        self.assertEqual(kinds(h.feed(er.StatusRead(0))), ["Ended"])
        self.assertEqual(h.status.outcome, "emptied")
        self.assertEqual(h.status.reply, 8)

    def test_reply_8_then_count_above_0_stops(self):
        h = _Harness()
        h.start(3)
        h.feed(er.Reply(b"\x08"))
        h.fire()
        actions = h.feed(er.StatusRead(3))
        self.assertEqual(kinds(actions), ["Ended"])     # no delete follows a reply 8
        self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "out_of_range_with_files"))
        self.assertEqual(er.ADVICE[h.status.reason], "report")
        self.assertEqual(h.status.remaining, 3)

    def test_any_other_reply_stops_with_its_code(self):
        for code in (6, 7, 10, 0x64, 0xFF):
            h = _Harness()
            h.start(3)
            with self.subTest(code=code):
                actions = h.feed(er.Reply(bytes([code])))
                self.assertEqual(kinds(actions), ["Ended"])
                self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "unexpected_reply"))
                self.assertEqual(h.status.reply, code)
                self.assertEqual(er.ADVICE[h.status.reason], "report")
                self.assertTrue(any(f"reply {code}" in line for line in logs(actions)))
                named = er.p.STATUS_NAMES.get(code)
                if named:
                    self.assertTrue(any(named in line for line in logs(actions)))

    def test_a_multi_byte_notification_is_not_a_delete_reply(self):
        h = _Harness()
        h.start(3)
        actions = h.feed(er.Reply(b"\x01\x00"))
        self.assertEqual(kinds(actions), [])
        self.assertEqual(h.status.state, "running")
        self.assertIsNone(h.status.reply)


class CountTest(unittest.TestCase):
    def test_a_count_that_stays_for_three_answered_deletes_stops(self):
        h = _Harness()
        h.start(5)
        for answered in range(1, 4):
            h.reply_0()
            actions = h.feed(er.StatusRead(5))
            if answered < 3:
                self.assertEqual(kinds(actions), ["Delete", "StartTimer"])
        self.assertEqual(kinds(actions), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "count_not_falling"))
        self.assertEqual(er.ADVICE[h.status.reason], "report")
        self.assertEqual(er.EMPTY_COUNT_NOT_FALLING_LIMIT, 3)

    def test_a_count_that_falls_in_between_starts_the_three_again(self):
        h = _Harness()
        h.start(5)
        for count in (5, 5, 4, 4, 4):
            h.reply_0()
            h.feed(er.StatusRead(count))
        self.assertEqual(h.status.state, "running")
        h.reply_0()
        h.feed(er.StatusRead(4))
        self.assertEqual(h.status.reason, "count_not_falling")

    def test_a_count_that_rises_stops(self):
        # A delete of the file being recorded can start a new file (Hub plan P8, P11), so one
        # rise is not an error; a count that keeps rising is.
        h = _Harness()
        h.start(2)
        for count in (3, 4):
            h.reply_0()
            self.assertEqual(kinds(h.feed(er.StatusRead(count))), ["Delete", "StartTimer"])
        h.reply_0()
        self.assertEqual(kinds(h.feed(er.StatusRead(5))), ["Ended"])
        self.assertEqual(h.status.reason, "count_not_falling")
        self.assertEqual((h.status.deleted, h.status.remaining), (0, 5))

    def test_deleted_is_counted_from_status_reads(self):
        h = _Harness()
        h.start(10)
        # Three deletes answered 0 while the count falls by 2 (one was the file being recorded,
        # and a new one began): deleted is 2, not 3.
        for count in (9, 9, 8):
            h.reply_0()
            h.feed(er.StatusRead(count))
        self.assertEqual((h.status.deleted, h.status.remaining, h.status.first_count), (2, 8, 10))
        # A 9 answered while the count fell still counts: the count is the authority.
        h.feed(er.Reply(b"\x09"))
        h.fire()
        h.feed(er.StatusRead(7))
        self.assertEqual(h.status.deleted, 3)


class CancelAndLinkTest(unittest.TestCase):
    def test_cancel_between_deletes_sends_no_further_delete(self):
        h = _Harness()
        h.start(5)
        h.reply_0()                               # the count is being read: no delete is out
        actions = h.feed(er.Cancel())
        self.assertEqual(kinds(actions), ["Ended"])
        self.assertEqual(h.status.outcome, "cancelled")
        self.assertEqual(h.feed(er.StatusRead(4)), [])
        self.assertEqual(sum(1 for a in h.all if isinstance(a, er.Delete)), 1)

    def test_cancel_during_a_not_ready_wait_ends_at_once(self):
        h = _Harness()
        h.start(5)
        h.feed(er.Reply(b"\x09"))
        self.assertEqual(kinds(h.feed(er.Cancel())), ["Ended"])
        self.assertEqual(h.status.outcome, "cancelled")
        self.assertEqual(h.fire(), [])

    def test_cancel_with_a_delete_out_waits_for_its_reply(self):
        h = _Harness()
        h.start(5)
        actions = h.feed(er.Cancel())
        self.assertEqual(kinds(actions), [])
        self.assertEqual(h.status.state, "stopping")
        self.assertEqual(h.feed(er.Cancel()), [])          # asked twice: nothing more
        self.assertEqual(kinds(h.feed(er.Reply(b"\x00"))), ["StartTimer"])   # the count settles
        self.assertEqual(h.status.state, "stopping")
        self.assertEqual(kinds(h.fire()), ["ReadStatus", "StartTimer"])
        actions = h.feed(er.StatusRead(4))
        self.assertEqual(kinds(actions), ["Ended"])          # the count, then no delete
        self.assertEqual((h.status.outcome, h.status.deleted, h.status.remaining),
                         ("cancelled", 1, 4))
        self.assertEqual(sum(1 for a in h.all if isinstance(a, er.Delete)), 1)

    def test_cancel_with_a_delete_out_and_a_9_ends_without_another(self):
        h = _Harness()
        h.start(5)
        h.feed(er.Cancel())
        self.assertEqual(kinds(h.feed(er.Reply(b"\x09"))), ["Ended"])
        self.assertEqual(h.status.outcome, "cancelled")

    def test_cancel_with_a_silent_delete_still_ends_at_its_deadline(self):
        h = _Harness()
        h.start(5)
        h.feed(er.Cancel())
        self.assertEqual(kinds(h.fire()), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "no_reply"))
        self.assertTrue(h.status.delete_unanswered)

    def test_a_lost_link_ends_the_run(self):
        h = _Harness()
        h.start(5)
        self.assertEqual(kinds(h.feed(er.LinkLost())), ["Ended"])
        self.assertEqual(h.status.outcome, "link_lost")
        self.assertTrue(h.status.delete_unanswered)        # a delete was out
        h = _Harness()
        h.start(5)
        h.reply_0()
        h.feed(er.LinkLost())
        self.assertEqual(h.status.outcome, "link_lost")
        self.assertFalse(h.status.delete_unanswered)
        # Cancelled first, then the link went: it was cancelled.
        h = _Harness()
        h.start(5)
        h.feed(er.Cancel())
        h.feed(er.LinkLost())
        self.assertEqual(h.status.outcome, "cancelled")

    def test_a_refused_or_failed_delete_ends_the_run(self):
        h = _Harness()
        h.start(5)
        self.assertEqual(kinds(h.feed(er.DeleteRefused("not live"))), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "delete_refused"))
        self.assertFalse(h.status.delete_unanswered)
        self.assertEqual(er.ADVICE["delete_refused"], "nothing_more")
        h = _Harness()
        h.start(5)
        self.assertEqual(kinds(h.feed(er.WriteFailed("BleakError"))), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "write_failed"))
        # A write that failed may still have reached the pendant.
        self.assertTrue(h.status.delete_unanswered)
        self.assertEqual(er.ADVICE["write_failed"], "try_again")
        # Either one, arriving when no delete is out, is stale.
        h = _Harness()
        h.start(5)
        h.feed(er.Reply(b"\x00"))
        self.assertEqual(h.feed(er.WriteFailed("late")), [])
        self.assertEqual(h.status.state, "running")


class FirstReadTest(unittest.TestCase):
    def test_a_failed_first_count_read_logs_the_start_and_ends(self):
        h = _Harness()
        h.feed(er.Start())
        actions = h.feed(er.StatusReadFailed("BleakError: gone"))
        self.assertEqual(kinds(actions), ["Ended"])
        self.assertEqual((h.status.outcome, h.status.reason), ("stopped", "status_read_failed"))
        self.assertEqual(er.ADVICE["status_read_failed"], "try_again")
        lines = logs(actions)
        self.assertEqual(len(lines), 2)
        self.assertIn("started", lines[0])
        self.assertIn("count was not read", lines[0])
        self.assertIn("ended", lines[1])
        self.assertIsNone(h.status.remaining)

    def test_the_log_has_a_start_a_tenth_and_an_end_line(self):
        h = _Harness()
        actions = h.start(12)
        self.assertEqual(len(logs(actions)), 1)
        self.assertIn(f"(paired, {ADDRESS})", logs(actions)[0])
        self.assertIn("12 recordings", logs(actions)[0])
        progress = []
        for left in range(11, -1, -1):
            h.reply_0()
            progress += logs(h.feed(er.StatusRead(left)))
        self.assertEqual(len(progress), 2)                  # the tenth delete, then the end
        self.assertIn("10 deleted, 2 left", progress[0])
        self.assertIn("emptied; 12 deleted, 0 left; last reply 0", progress[1])


class AdviceTest(unittest.TestCase):
    def test_the_status_carries_the_advice_code_for_its_reason(self):
        h = _Harness()
        h.start(4)
        h.fire()
        self.assertEqual(h.status.to_dict()["advice"], "restart")
        h = _Harness()
        h.start(1)
        h.reply_0()
        h.feed(er.StatusRead(0))
        self.assertEqual(h.status.outcome, "emptied")
        self.assertIsNone(h.status.to_dict()["advice"])
        self.assertEqual(set(er.ADVICE.values()), {"restart", "try_again", "report", "nothing_more"})
