"""Command bus + capture-gate tests (plan task 12).

Covers single-take exclusivity, kind routing, and the SAT-G7 primitive: capture
side effects are reachable ONLY by consuming a capture-lifecycle command row
(invariant I8). Stdlib unittest, no third-party deps.
"""
import io
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import commands, logsetup, runtime, supervisor
from escuchito_core.db import connect, open_db
from escuchito_core.supervisor import dispatch_capture_commands

from . import _locks

NOW = "2026-07-14T00:00:00Z"


class FakeController:
    """Records every capture side effect. If a method here fires without a
    corresponding command row having been claimed, I8 is violated."""

    def __init__(self):
        self.calls = []

    def _rec(self, name):
        return lambda payload: self.calls.append((name, payload))

    def __getattr__(self, name):
        # Any of the 8 CaptureController methods records its call.
        capture_methods = {
            "start_capture", "stop_capture", "end_session", "switch_source",
            "accept_failover", "decline_failover", "sync_now", "sync_cancel",
        }
        if name in capture_methods:
            return self._rec(name)
        raise AttributeError(name)


class RaisingController(FakeController):
    """Records calls like FakeController, but the named methods raise instead."""

    def __init__(self, raise_on):
        super().__init__()
        self.raise_on = set(raise_on)

    def __getattr__(self, name):
        base = super().__getattr__(name)  # the recorder (or AttributeError)
        if name in self.raise_on:
            def _boom(payload):
                self.calls.append((name, payload))  # record the attempt, then fail
                raise RuntimeError(f"{name} blew up")
            return _boom
        return base


class ScriptedController(FakeController):
    """Records calls like FakeController, but kinds named in ``script`` return the scripted
    value instead of None -- or raise it, if it is an exception.

    One helper for the two non-None handler contracts the bus distinguishes, because three
    near-identical throwaway classes had accumulated for them: a bounded handler that
    reports failure WITHOUT raising (``sync_now`` when the device runtime has no loop or no
    orchestrator), and one that raises. ``RaisingController`` above is the same idea again,
    kept only because four pre-existing tests use it.
    """

    def __init__(self, script):
        super().__init__()
        self.script = dict(script)

    def __getattr__(self, name):
        base = super().__getattr__(name)
        if name not in self.script:
            return base

        def _scripted(payload):
            self.calls.append((name, payload))
            outcome = self.script[name]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return _scripted


class CommandBusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "state.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_enqueue_rejects_unknown_kind(self):
        conn = open_db(self.path)
        with self.assertRaises(ValueError):
            commands.enqueue(conn, "definitely_not_a_command")

    def test_single_take_is_exclusive(self):
        c1 = open_db(self.path)
        commands.enqueue(c1, "start_capture", {"source": "mic"})
        c2 = connect(self.path)
        first = commands.take_next(c1, commands.CAPTURE_LIFECYCLE)
        second = commands.take_next(c2, commands.CAPTURE_LIFECYCLE)
        self.assertIsNotNone(first)
        self.assertIsNone(second)  # the second consumer must not get the same row
        self.assertEqual(first["kind"], "start_capture")
        c1.close()
        c2.close()

    def test_take_next_respects_kind_filter_and_fifo(self):
        conn = open_db(self.path)
        commands.enqueue(conn, "set_title", {"t": "a"})       # worker
        commands.enqueue(conn, "start_capture", {"s": "mic"})  # capture
        commands.enqueue(conn, "stop_capture")                 # capture
        # A capture consumer never sees the worker command, and gets capture ones FIFO.
        r1 = commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        r2 = commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        r3 = commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        self.assertEqual([r1["kind"], r2["kind"]], ["start_capture", "stop_capture"])
        self.assertIsNone(r3)
        # The worker command is still there for the worker consumer.
        w = commands.take_next(conn, commands.WORKER_COMMANDS)
        self.assertEqual(w["kind"], "set_title")

    def test_complete_marks_done(self):
        conn = open_db(self.path)
        cid = commands.enqueue(conn, "sync_now")
        commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        commands.complete(conn, cid, "ok")
        row = conn.execute(
            "SELECT done_at, result FROM commands WHERE id=?", (cid,)).fetchone()
        self.assertIsNotNone(row["done_at"])
        self.assertEqual(row["result"], "ok")

    def test_reclaim_inflight_reclaims_claimed_but_uncompleted(self):
        # A command claimed (taken_at set) but never completed -- the consumer died
        # between take_next and complete -- is invisible to take_next forever without
        # recovery. reclaim_inflight clears the claim so it re-dispatches. F2.
        conn = open_db(self.path)
        commands.enqueue(conn, "stop_capture")
        claimed = commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        self.assertIsNotNone(claimed)
        # simulate crash: no complete() call. It is now stranded.
        self.assertIsNone(commands.take_next(conn, commands.CAPTURE_LIFECYCLE))

        reclaimed = commands.reclaim_inflight(conn, commands.CAPTURE_LIFECYCLE, _locks.held())
        self.assertEqual([r["kind"] for r in reclaimed], ["stop_capture"])
        # now visible again for a fresh dispatch
        again = commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        self.assertIsNotNone(again)
        self.assertEqual(again["kind"], "stop_capture")

    def test_reclaim_returns_rows_fifo_ordered(self):
        # RETURNING does not order its rows; reclaim must sort oldest-first so the
        # recovery log is chronological (code-review finding: dropped ORDER BY).
        conn = open_db(self.path)
        commands.enqueue(conn, "start_capture")  # lower id
        commands.enqueue(conn, "stop_capture")   # higher id
        commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        reclaimed = commands.reclaim_inflight(conn, commands.CAPTURE_LIFECYCLE, _locks.held())
        ids = [r["id"] for r in reclaimed]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(
            [r["kind"] for r in reclaimed], ["start_capture", "stop_capture"])

    def test_reclaim_inflight_is_scoped_to_kinds(self):
        # Two consumers share one DB. A restarting worker must NOT reclaim a capture
        # command the still-live daemon is actively executing (that would double
        # dispatch), so reclaim is scoped to the caller's own command set. F2.
        conn = open_db(self.path)
        commands.enqueue(conn, "start_capture")  # capture, claimed + in-flight
        commands.enqueue(conn, "set_title")      # worker, claimed + in-flight
        commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        commands.take_next(conn, commands.WORKER_COMMANDS)

        # The worker reclaims only its own kinds; the capture command is untouched.
        reclaimed = commands.reclaim_inflight(
            conn, commands.WORKER_COMMANDS, _locks.held(runtime.WORKER)
        )
        self.assertEqual([r["kind"] for r in reclaimed], ["set_title"])
        # capture command still claimed (not re-dispatchable)
        self.assertIsNone(commands.take_next(conn, commands.CAPTURE_LIFECYCLE))
        # worker command back in play
        self.assertEqual(
            commands.take_next(conn, commands.WORKER_COMMANDS)["kind"], "set_title")

    def test_dispatch_isolates_a_raising_handler(self):
        # A handler that raises must not strand its own row or abort the commands
        # queued behind it: the failure is finalized with an error result and the
        # loop continues. F3 (+F5: dispatch is derived from kind via getattr).
        conn = open_db(self.path)
        ctrl = RaisingController(raise_on={"start_capture"})
        c_bad = commands.enqueue(conn, "start_capture", {"s": "mic"})
        c_ok = commands.enqueue(conn, "stop_capture")

        processed = dispatch_capture_commands(conn, ctrl)
        self.assertEqual(processed, 2)  # both finalized despite the raise
        # the command behind the failure still ran
        self.assertIn(("stop_capture", None), ctrl.calls)

        bad = conn.execute(
            "SELECT done_at, result FROM commands WHERE id=?", (c_bad,)).fetchone()
        ok = conn.execute(
            "SELECT done_at, result FROM commands WHERE id=?", (c_ok,)).fetchone()
        self.assertIsNotNone(bad["done_at"])          # not stranded
        self.assertTrue(bad["result"].startswith("error:"))
        self.assertEqual(ok["result"], "ok")
        # nothing left claimed-but-unfinished
        self.assertEqual(commands.reclaim_inflight(conn, commands.CAPTURE_LIFECYCLE, _locks.held()), [])

    def test_priority_id_runs_first_and_is_finalized_like_any_other_row(self):
        """The storage guard's emergency drain jumps the queue, then completes normally.

        Gate 1's P-7: the old hand-rolled priority path had NO test at all, so nothing
        proved the jumped row was ever finalized -- and a row left taken_at-set with
        done_at NULL is invisible to take_next forever. Priority is ordering inside
        take_next now, so the ordinary loop finalizes it; this pins both halves.
        """
        conn = open_db(self.path)
        fake = FakeController()
        first = commands.enqueue(conn, "start_capture", {"source": "mic"})
        urgent = commands.enqueue(conn, "sync_now", {"reason": "emergency"})

        processed = dispatch_capture_commands(conn, fake, priority_command_id=urgent)

        self.assertEqual(processed, 2)
        self.assertEqual(
            [kind for kind, _ in fake.calls],
            ["sync_now", "start_capture"],
            "the priority row must be dispatched ahead of the older FIFO row",
        )
        for command_id in (urgent, first):
            row = conn.execute(
                "SELECT done_at, result FROM commands WHERE id=?", (command_id,)
            ).fetchone()
            self.assertIsNotNone(row["done_at"], "row left claimed but unfinished")
            self.assertEqual(row["result"], "ok")
        self.assertEqual(
            commands.reclaim_inflight(conn, commands.CAPTURE_LIFECYCLE, _locks.held()),
            [],
        )

    def test_priority_row_gets_the_same_error_isolation_as_fifo(self):
        """A raising priority handler is finalized with an error, not stranded.

        The old priority path duplicated the try/complete/except body verbatim, and
        duplicated isolation is isolation that can drift. This asserts the jumped row
        goes through the one shared path.
        """
        conn = open_db(self.path)
        ctrl = RaisingController(raise_on={"sync_now"})
        # `first` is enqueued BEFORE the urgent row, so plain FIFO would run it first.
        # An earlier version had these the other way round, which meant the test passed
        # with priority ordering removed entirely -- it never exercised the jump.
        first = commands.enqueue(conn, "stop_capture")
        urgent = commands.enqueue(conn, "sync_now")
        after = commands.enqueue(conn, "end_session")

        processed = dispatch_capture_commands(conn, ctrl, priority_command_id=urgent)

        self.assertEqual(processed, 3)
        self.assertEqual(
            [kind for kind, _ in ctrl.calls][0],
            "sync_now",
            "the priority row must jump the older FIFO row before raising",
        )
        bad = conn.execute(
            "SELECT done_at, result FROM commands WHERE id=?", (urgent,)
        ).fetchone()
        self.assertIsNotNone(bad["done_at"])
        self.assertTrue(bad["result"].startswith("error:"))
        self.assertIn(("stop_capture", None), ctrl.calls)
        self.assertEqual(
            conn.execute(
                "SELECT result FROM commands WHERE id=?", (first,)
            ).fetchone()["result"],
            "ok",
        )
        self.assertEqual(
            conn.execute(
                "SELECT result FROM commands WHERE id=?", (after,)
            ).fetchone()["result"],
            "ok",
        )

    def test_a_bounded_handler_that_did_nothing_is_not_recorded_as_ok(self):
        """Gate 2, and it was in the seam between two same-day commits, not in the diff.

        `DeviceRuntime.sync_now` crosses to the BLE thread through a bounded bridge that
        returns its default on timeout or error -- correct, since a wedged BLE stack must
        not hang the supervisor tick. But nothing raised, so dispatch recorded `ok` for a
        drain that never happened, on a bus whose whole purpose is that capture side
        effects are auditable. Under storage pressure the guard asks repeatedly, so every
        one of those failures was logged as a success.
        """
        conn = open_db(self.path)

        class _WedgedDevice(FakeController):
            def __getattr__(self, name):
                base = super().__getattr__(name)
                if name != "sync_now":
                    return base

                def _bounded(payload):
                    self.calls.append((name, payload))
                    return commands.CommandOutcome(ok=False, detail="runtime wedged")

                return _bounded

        ctrl = _WedgedDevice()
        wedged = commands.enqueue(conn, "sync_now")
        fine = commands.enqueue(conn, "stop_capture")

        self.assertEqual(dispatch_capture_commands(conn, ctrl), 2)

        row = conn.execute(
            "SELECT done_at, result FROM commands WHERE id=?", (wedged,)
        ).fetchone()
        self.assertIsNotNone(row["done_at"], "still finalized, just not as a success")
        self.assertTrue(row["result"].startswith("failed:"))
        self.assertIn("runtime wedged", row["result"])
        # A handler that returns None is unaffected: the contract is additive.
        self.assertEqual(
            conn.execute(
                "SELECT result FROM commands WHERE id=?", (fine,)
            ).fetchone()["result"],
            "ok",
        )

    def test_no_priority_id_is_exactly_fifo(self):
        """None must not perturb the order: ``id IS NULL`` is false for every real row."""
        conn = open_db(self.path)
        fake = FakeController()
        commands.enqueue(conn, "start_capture", {"source": "mic"})
        commands.enqueue(conn, "sync_now")
        commands.enqueue(conn, "stop_capture")

        dispatch_capture_commands(conn, fake)

        self.assertEqual(
            [kind for kind, _ in fake.calls],
            ["start_capture", "sync_now", "stop_capture"],
        )

    def test_SATG7_capture_only_via_command_row(self):
        conn = open_db(self.path)
        fake = FakeController()

        # An event is NOT a command: writing one and dispatching must not touch capture.
        conn.execute(
            "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
            ("failover_offer", None, NOW))
        n0 = dispatch_capture_commands(conn, fake)
        self.assertEqual(n0, 0)
        self.assertEqual(fake.calls, [])  # no capture side effect from an event

        # A command row IS the only path: now capture fires, exactly once, with payload.
        commands.enqueue(conn, "start_capture", {"source": "mic"})
        n1 = dispatch_capture_commands(conn, fake)
        self.assertEqual(n1, 1)
        self.assertEqual(fake.calls, [("start_capture", {"source": "mic"})])

        # A worker command is not a capture command: the capture dispatcher ignores it.
        commands.enqueue(conn, "set_title", {"t": "x"})
        n2 = dispatch_capture_commands(conn, fake)
        self.assertEqual(n2, 0)
        self.assertEqual(len(fake.calls), 1)  # unchanged


class DispatchLoggingTests(unittest.TestCase):
    """Every command outcome reaches a logger, which until 2026-07-30 none of them did.

    THE 07-29 FAILURE IS THE SPECIFICATION HERE. A capture failed end to end and the app
    said nothing: `DeviceCaptureController.start_capture` raised
    `RuntimeError("device audio produced no frame; capture not started")`, the dispatch
    loop caught it into `commands.result`, and `commands.py` had no log calls -- so an
    exception naming its own cause sat in a database column and was never offered to any
    logger at any level. Wiring `logsetup` the same day did NOT close this; it is the
    daemon's only error-isolation path and it had no log calls to enable.

    These tests pin the LEVELS, not merely that something was logged. A failure recorded
    at INFO is findable only by someone already reading the whole file, and the entire
    point is that nobody is watching a daemon until it misbehaves.
    """

    LOGGER = supervisor.log.name

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = open_db(str(Path(self.tmp.name) / "state.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_a_raising_handler_is_logged_at_ERROR_with_the_exception_text(self):
        """The 07-29 regression, at the exact seam where it was lost."""
        ctrl = RaisingController(raise_on={"start_capture"})
        command_id = commands.enqueue(self.conn, "start_capture", {"source": "omi"})

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            dispatch_capture_commands(self.conn, ctrl)

        self.assertEqual(len(logs.records), 1, "one record per command, not two")
        record = logs.records[0]
        self.assertEqual(record.levelno, logging.ERROR)
        line = "\n".join(logs.output)
        self.assertIn("start_capture", line)
        self.assertIn(str(command_id), line, "the id, so the row can be found on the bus")
        # The text that sat in commands.result unread. Without this the log line says a
        # command failed and still makes the operator go digging for the reason.
        self.assertIn("start_capture blew up", line)

    def test_the_raising_handler_record_carries_a_traceback(self):
        """`log.exception`, not `log.error`. The 07-29 RuntimeError was raised three frames
        down inside the device controller; the repr alone does not say which of
        `start_capture`'s failure paths produced it, which is most of the diagnosis."""
        ctrl = RaisingController(raise_on={"sync_now"})
        commands.enqueue(self.conn, "sync_now")

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            dispatch_capture_commands(self.conn, ctrl)

        self.assertIsNotNone(logs.records[0].exc_info)
        self.assertIn("Traceback", "\n".join(logs.output))

    def test_a_handler_that_fails_WITHOUT_raising_is_logged_at_WARNING(self):
        """The quiet tier, and the one a raise-only fix would miss. `sync_now` reports
        failure without raising when the device runtime has no event loop or no drain
        orchestrator, so a drain can fail with nothing raised -- and under storage pressure
        the guard re-asks, making it a repeating failure that announced itself nowhere.
        INFO would bury it among the successes.

        NOT "a timeout-bounded bridge returning its default": `27b95bd` removed that bridge
        for `sync_now` because bounding the wait cancelled every drain eight seconds in.
        The stale phrasing still sits on `commands.CommandOutcome`; do not copy it."""

        ctrl = ScriptedController(
            {"sync_now": commands.CommandOutcome(ok=False, detail="no BLE runtime loop")}
        )
        commands.enqueue(self.conn, "sync_now")

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            dispatch_capture_commands(self.conn, ctrl)

        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].levelno, logging.WARNING)
        self.assertIn("no BLE runtime loop", "\n".join(logs.output))

    def test_an_ordinary_success_is_logged_once_at_INFO(self):
        """One INFO line per command: the thing an operator reads to answer 'did my stop
        arrive?'. Pinned at INFO because DEBUG is off by default and this is the
        default-visible trace.

        ALSO ASSERTS ``ctrl.calls``, which is not padding. Every other test in this class
        reads the log line, and that line is formatted from ``row["kind"]`` -- the label,
        not the call. Routing ``stop_capture`` to ``end_session`` leaves it reading
        ``command stop_capture id=2 -> ok`` and passes a log-only class in full. That is
        this project's signature failure (the ``switch_source`` label test, the drain tests
        comparing ``sorted(pulled_ts)``), so one test here ties the label to the call.
        """
        ctrl = FakeController()
        first = commands.enqueue(self.conn, "start_capture", {"source": "mic"})
        second = commands.enqueue(self.conn, "stop_capture")

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            dispatch_capture_commands(self.conn, ctrl)

        self.assertEqual(len(logs.records), 2, "one line per command, both of them")
        self.assertEqual({r.levelno for r in logs.records}, {logging.INFO})
        line = "\n".join(logs.output)
        for command_id in (first, second):
            self.assertIn(str(command_id), line)
        self.assertEqual(
            ctrl.calls,
            [("start_capture", {"source": "mic"}), ("stop_capture", None)],
            "the label must name the handler that actually ran",
        )

    def test_every_command_after_a_FAILURE_in_the_batch_is_still_logged(self):
        """The `level` sentinel is per-iteration, and nothing else proves it.

        `level` does double duty as a logging level and as the `None` 'already logged'
        flag, and it is assigned inside the loop. Hoisting that assignment above the
        `while` reads like ordinary loop-invariant cleanup and passes all 868 tests --
        while silencing every command finalized after the first raise in a batch, because
        the sentinel set by the failure is never cleared. That is the exact defect this
        change exists to fix, restored for the worst case: a batch that already contains a
        failure. Every other test here dispatches one command, or two that both succeed.
        """
        ctrl = RaisingController(raise_on={"start_capture"})
        commands.enqueue(self.conn, "start_capture", {"source": "omi"})
        commands.enqueue(self.conn, "stop_capture")
        commands.enqueue(self.conn, "end_session")

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            processed = dispatch_capture_commands(self.conn, ctrl)

        self.assertEqual(processed, 3)
        self.assertEqual(
            [r.levelno for r in logs.records],
            [logging.ERROR, logging.INFO, logging.INFO],
            "the raise, then BOTH commands queued behind it",
        )
        line = "\n".join(logs.output)
        self.assertIn("stop_capture", line)
        self.assertIn("end_session", line)

    def test_a_qualified_success_logs_the_detail_it_records(self):
        """`ok: started` and `ok` mean different things on this bus (gate 2: a bare `ok` on
        `sync_now` reads as 'the device was drained' when it means 'a drain began'). The log
        line must carry the same qualification the row does, or the two disagree."""

        ctrl = ScriptedController(
            {"sync_now": commands.CommandOutcome(ok=True, detail="drain started")}
        )
        commands.enqueue(self.conn, "sync_now")

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            dispatch_capture_commands(self.conn, ctrl)

        self.assertIn("ok: drain started", "\n".join(logs.output))

    def test_the_log_line_and_the_audit_row_agree(self):
        """Two records of one event that can disagree are worse than one. The line is
        formatted from the same `result` string that `complete` writes, and this is what
        stops a later edit from letting them drift.

        BOTH EMISSION SITES, because there are two and the first version of this test only
        reached one. Using a raising controller exercises `log.exception` alone, so
        deleting the entire `log.log(level, ...)` call -- or replacing its result with a
        literal -- left this test passing while it claimed to prevent exactly that. L18:
        a docstring claiming to close a hazard is a coverage claim, and has to be
        mutation-verified like any other assertion.
        """
        cases = [
            ("end_session", RaisingController(raise_on={"end_session"})),      # error
            ("stop_capture", FakeController()),                                # ok
            ("sync_now", ScriptedController(                                   # failed
                {"sync_now": commands.CommandOutcome(ok=False, detail="no loop")})),
            ("switch_source", ScriptedController(                              # ok: detail
                {"switch_source": commands.CommandOutcome(ok=True, detail="to mic")})),
        ]
        for kind, ctrl in cases:
            with self.subTest(kind=kind):
                command_id = commands.enqueue(self.conn, kind)

                with self.assertLogs(self.LOGGER, level="INFO") as logs:
                    dispatch_capture_commands(self.conn, ctrl)

                stored = self.conn.execute(
                    "SELECT result FROM commands WHERE id=?", (command_id,)
                ).fetchone()["result"]
                line = "\n".join(logs.output)
                self.assertIn(stored, line)
                # THE KIND, which nothing asserted until now: the line is formatted from
                # `row["kind"]`, and replacing that with a literal passed the whole suite.
                # An operator asking "did my stop arrive?" cannot answer it from a line
                # that names the wrong command, or none.
                self.assertIn(kind, line)

    def test_the_outcome_is_logged_even_when_the_finalize_itself_fails(self):
        """Pins the ordering, and the reason it is log-then-complete rather than the reverse.

        A dying store is exactly when the reason a command failed is worth most. The line is
        emitted BEFORE `commands.complete`, so a `sqlite3.OperationalError` there still
        leaves an account of what happened; reversing it loses the last thing the daemon
        knew, silently, in the one situation nobody can go back and re-run. The row is not
        lost work either way -- `reclaim_inflight` re-dispatches it on restart -- so the
        log line is the only artifact genuinely at risk.

        Also the only coverage of a raising `complete`: it propagates, by design. Per
        `tick`'s contract a store-level failure must kill the daemon so the restart runs
        recovery, rather than being swallowed into a loop that looks alive.
        """
        ctrl = ScriptedController(
            {"sync_now": commands.CommandOutcome(ok=False, detail="no BLE runtime loop")}
        )
        commands.enqueue(self.conn, "sync_now")

        with mock.patch.object(
            commands, "complete", side_effect=sqlite3.OperationalError("disk I/O error")
        ):
            with self.assertLogs(self.LOGGER, level="INFO") as logs:
                with self.assertRaises(sqlite3.OperationalError):
                    dispatch_capture_commands(self.conn, ctrl)

        self.assertEqual(logs.records[0].levelno, logging.WARNING)
        self.assertIn("no BLE runtime loop", "\n".join(logs.output))

    def test_a_handler_returning_something_other_than_a_CommandOutcome_is_plain_ok(self):
        """The untested third branch of `_finalization`, and it is reachable.

        Every fake in this suite returns None or a `CommandOutcome`, so the `isinstance`
        guard was never distinguished from a duck-typed truthiness check. Relaxing it to
        `outcome is not None` passed all 874 tests -- and then any handler returning some
        other value raises `AttributeError` on `.ok`, is swallowed by the error isolation,
        and a SUCCESSFUL capture command is finalized `error:` and logged at ERROR.
        """
        ctrl = ScriptedController({"stop_capture": "not an outcome object"})
        command_id = commands.enqueue(self.conn, "stop_capture")

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            dispatch_capture_commands(self.conn, ctrl)

        self.assertEqual(logs.records[0].levelno, logging.INFO)
        self.assertEqual(
            self.conn.execute(
                "SELECT result FROM commands WHERE id=?", (command_id,)
            ).fetchone()["result"],
            "ok",
        )

    def test_a_failure_with_no_detail_does_not_render_a_dangling_separator(self):
        """`failed: ` with nothing after it reads as a truncated message in the audit row,
        which is worse than useless on a bus whose job is being readable after the fact."""
        ctrl = ScriptedController({"sync_now": commands.CommandOutcome(ok=False)})
        command_id = commands.enqueue(self.conn, "sync_now")

        with self.assertLogs(self.LOGGER, level="INFO"):
            dispatch_capture_commands(self.conn, ctrl)

        self.assertEqual(
            self.conn.execute(
                "SELECT result FROM commands WHERE id=?", (command_id,)
            ).fetchone()["result"],
            "failed",
        )

    def test_enqueue_logs_so_a_never_dispatched_command_is_still_visible(self):
        """If the supervisor is down, wedged, or filtering the kind, nothing it writes will
        ever mention the command, and this is the only line that says it existed. For the
        three `cli` sites the write is also in a different PROCESS and a different role log
        file (`record.log`); the `device_controller` and `storage_guard` sites run inside
        the supervisor and land in `supervisor.log` beside the dispatch line."""
        with self.assertLogs(commands.log.name, level="DEBUG") as logs:
            command_id = commands.enqueue(self.conn, "stop_capture")

        line = "\n".join(logs.output)
        self.assertIn("stop_capture", line)
        self.assertIn(str(command_id), line)

    def test_the_enqueue_line_survives_the_DEFAULT_production_log_configuration(self):
        """The gate the DEBUG version failed, and the reason this test exists at all.

        `assertLogs` forces its own level onto the logger, so the test above passes whether
        the line is DEBUG or INFO -- it proves the call exists, not that anyone will ever
        see it. `logsetup.DEFAULT_LEVEL` is INFO, so a DEBUG line is filtered out of every
        default production run, and the never-dispatched case it exists to catch would still
        leave no evidence. This exercises the REAL `logsetup.install` path with no level
        override, which is the only configuration that answers the question.
        """
        stream = io.StringIO()
        # patch.dict restores the environment afterwards; a bare os.environ.pop would
        # leak a cleared ESCUCHITO_LOG_LEVEL into every test that runs after this one.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(logsetup.ENV_LEVEL, None)  # no override: the default run
            logsetup.install(runtime.SUPERVISOR, None, stream=stream)
            try:
                command_id = commands.enqueue(self.conn, "start_capture", {"source": "mic"})
            finally:
                logsetup.uninstall()

        self.assertIn("start_capture", stream.getvalue())
        self.assertIn(str(command_id), stream.getvalue())


class DeviceLinkRefusalTest(unittest.TestCase):
    """The guard added after 2026-07-29, when a V2 supervisor started for a MIC test
    connected to the operator's Omi and destructively drained 12 files off it."""

    def test_an_unclaimed_device_is_refused(self):
        """An empty address makes BleakOmiLink scan for and connect to ANY Omi in range, and
        a drain is a one-shot destructive READ. This is the exact condition that held during
        the incident: the log read `device capture path up (claimed=unclaimed)`."""
        for address in (None, ""):
            with self.subTest(address=address):
                refusal = supervisor.device_link_refusal(address)

                self.assertIsNotNone(refusal)
                self.assertIn("claim", refusal)

    def test_a_claimed_device_is_allowed_when_v1_is_not_running(self):
        with mock.patch.object(supervisor, "_v1_daemon_pid", return_value=None):
            self.assertIsNone(supervisor.device_link_refusal("AA:BB:CC:DD:EE:FF"))

    def test_a_live_v1_daemon_is_refused(self):
        """The wearable accepts ONE central at a time and V1 is the tool of record. Starting
        here takes the link from it, which either gaps a real recording or strands files V1
        would have published into the vault inbox. Both happened on 2026-07-29."""
        with mock.patch.object(supervisor, "_v1_daemon_pid", return_value=4242):
            refusal = supervisor.device_link_refusal("AA:BB:CC:DD:EE:FF")

        self.assertIsNotNone(refusal)
        self.assertIn("4242", refusal)
        self.assertIn("V1", refusal)

    def test_a_stale_or_unreadable_v1_pid_file_does_not_refuse(self):
        """This guard stops a known collision; it must not make capture fragile. A leftover
        pid file from a crashed V1, a malformed one, or a pid that no longer exists all read
        as 'V1 is not running'."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pidfile = Path(tmp.name) / "daemon.pid"

        for content in ("", "   ", "not-a-pid", "0", "-1", "999999999"):
            with self.subTest(content=content):
                pidfile.write_text(content)
                with mock.patch.object(supervisor, "_V1_DAEMON_PID", pidfile):
                    self.assertIsNone(supervisor._v1_daemon_pid())

        pidfile.unlink()  # and a missing file entirely
        with mock.patch.object(supervisor, "_V1_DAEMON_PID", pidfile):
            self.assertIsNone(supervisor._v1_daemon_pid())

    def test_a_live_pid_is_detected(self):
        """Our own pid is by definition alive, which is the cheapest true positive available
        and proves the os.kill(pid, 0) probe is actually wired."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pidfile = Path(tmp.name) / "daemon.pid"
        pidfile.write_text(str(os.getpid()))

        with mock.patch.object(supervisor, "_V1_DAEMON_PID", pidfile):
            self.assertEqual(supervisor._v1_daemon_pid(), os.getpid())


if __name__ == "__main__":
    unittest.main()
