"""Startup-sequence tests (plan task 18, Slice A unit 1).

These are the tests the wiring-gated durability obligations asked for by name: the
recovery machinery is exercised THROUGH the production entry point
(``startup.role_startup``), not by calling each reconciler directly, because "the
reconciler works" was never the thing in doubt. What was in doubt was whether anything
calls it, in the right order, under the lock.

Stdlib unittest, no third-party deps.
"""
import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from escuchito_core import commands, runtime, startup
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline import segments
from escuchito_core.pipeline.publish_intent import (
    publish_intent_path,
    write_publish_intent,
)
from escuchito_core.pipeline.sessions import SessionEngine

BASE = datetime(2026, 7, 22, 10, 0, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.isoformat()


class StartupTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = Paths(
            home=root / "state", transcripts_dir=root / "transcripts"
        )
        self.paths.ensure_dirs()

    def tearDown(self):
        self.tmp.cleanup()

    def seed_store(self):
        """Open the store directly, as a previous run would have left it."""
        return open_db(self.paths.store)


class StartupOrderingTests(StartupTestBase):
    def test_lock_is_taken_before_the_store_is_opened(self):
        # The whole safety argument is "acquisition proved no predecessor is alive,
        # THEN we touched the store". Assert it structurally rather than by reading
        # the code: hold the supervisor lock, then confirm a second startup refuses
        # AND never created the store file. If open_db ran first, the file would
        # exist even though the role had no right to be running.
        self.assertFalse(self.paths.store.exists())
        with runtime.single_instance_lock(
            self.paths.lock_file(runtime.SUPERVISOR), role=runtime.SUPERVISOR
        ):
            with self.assertRaises(runtime.AlreadyRunningError):
                with startup.role_startup(runtime.SUPERVISOR, self.paths):
                    pass
        self.assertFalse(
            self.paths.store.exists(),
            "the store was opened by an instance that lost the lock race",
        )

    def test_recovery_runs_before_commands_are_reclaimed(self):
        # Reclaiming re-arms FUTURE work. It must come last, so the first dispatch of
        # a reclaimed command acts on an already-repaired world (a reclaimed
        # end_session must not meet a session still holding a phantom recorder).
        order = []
        real_reattach = SessionEngine.reattach
        real_reclaim = commands.reclaim_inflight

        def spy_reattach(self_engine, lock):
            order.append("reattach")
            return real_reattach(self_engine, lock)

        def spy_reclaim(conn, kinds, lock):
            order.append("reclaim")
            return real_reclaim(conn, kinds, lock)

        SessionEngine.reattach = spy_reattach
        startup.commands.reclaim_inflight = spy_reclaim
        try:
            with startup.role_startup(runtime.SUPERVISOR, self.paths):
                pass
        finally:
            SessionEngine.reattach = real_reattach
            startup.commands.reclaim_inflight = real_reclaim
        self.assertEqual(order, ["reattach", "reclaim"])

    def test_worker_reconciles_before_reclaiming(self):
        order = []
        real_reconcile = startup.reconcile_all
        real_reclaim = commands.reclaim_inflight

        def spy_reconcile(*args, **kwargs):
            order.append("reconcile")
            return real_reconcile(*args, **kwargs)

        def spy_reclaim(conn, kinds, lock):
            order.append("reclaim")
            return real_reclaim(conn, kinds, lock)

        startup.reconcile_all = spy_reconcile
        startup.commands.reclaim_inflight = spy_reclaim
        try:
            with startup.role_startup(runtime.WORKER, self.paths):
                pass
        finally:
            startup.reconcile_all = real_reconcile
            startup.commands.reclaim_inflight = real_reclaim
        self.assertEqual(order, ["reconcile", "reclaim"])


class RoleScopingTests(StartupTestBase):
    def test_only_the_worker_reconciles(self):
        # Two roles reconciling concurrently is a real hazard, not just duplicate
        # work: reconcile_gate_intents derives its `protected` reservation set from
        # the intents it is resolving, and a second concurrent pass can scavenge
        # against a set that no longer matches the filesystem.
        with startup.role_startup(runtime.SUPERVISOR, self.paths) as state:
            self.assertIsNone(state.recovery)
        with startup.role_startup(runtime.WORKER, self.paths) as state:
            self.assertIsNotNone(state.recovery)
            self.assertIn("gate_intents", state.recovery)
            self.assertIn("publish_intents", state.recovery)

    def test_only_the_supervisor_reattaches(self):
        with startup.role_startup(runtime.WORKER, self.paths) as state:
            self.assertIsNone(state.reattached_session_id)

    def test_each_role_reclaims_only_its_own_kinds(self):
        conn = self.seed_store()
        commands.enqueue(conn, "start_capture")  # capture kind
        commands.enqueue(conn, "set_title")      # worker kind
        commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        commands.take_next(conn, commands.WORKER_COMMANDS)
        conn.close()

        with startup.role_startup(runtime.SUPERVISOR, self.paths) as state:
            self.assertEqual([r["kind"] for r in state.reclaimed], ["start_capture"])
        with startup.role_startup(runtime.WORKER, self.paths) as state:
            self.assertEqual([r["kind"] for r in state.reclaimed], ["set_title"])

    def test_supervisor_token_cannot_reclaim_worker_kinds(self):
        # Cross-role scoping is NOT established by the lock: the two roles hold
        # different locks and are legitimately alive at the same time, so a
        # supervisor holding a valid token must still be refused the worker's rows.
        conn = self.seed_store()
        with runtime.single_instance_lock(
            self.paths.lock_file(runtime.SUPERVISOR), role=runtime.SUPERVISOR
        ) as lock:
            with self.assertRaises(ValueError):
                commands.reclaim_inflight(conn, commands.WORKER_COMMANDS, lock)
        conn.close()


class CrashRecoveryThroughStartupTests(StartupTestBase):
    """A restart after a crash, driven only through the production entry point."""

    def test_supervisor_restart_repairs_session_and_commands(self):
        conn = self.seed_store()
        engine = SessionEngine(conn, lambda: BASE)
        session_id, segment_id = engine.start(source="mic")
        # crash: the process dies here, leaving a recording segment, an open
        # session, and a claimed-but-never-completed command.
        commands.enqueue(conn, "stop_capture")
        commands.take_next(conn, commands.CAPTURE_LIFECYCLE)
        conn.close()

        with startup.role_startup(
            runtime.SUPERVISOR, self.paths, now=lambda: BASE + timedelta(minutes=2)
        ) as state:
            self.assertEqual(state.reattached_session_id, session_id)
            self.assertEqual([r["kind"] for r in state.reclaimed], ["stop_capture"])
            # the in-flight segment was finalized, and the session re-armed as
            # resumable (a 2-minute crash is well inside the staleness ceiling)
            seg = state.conn.execute(
                "SELECT status, end_reason, duration_s FROM segments WHERE id=?",
                (segment_id,),
            ).fetchone()
            self.assertEqual(seg["status"], "captured")
            self.assertEqual(seg["end_reason"], "crash")
            self.assertIsNone(seg["duration_s"])
            row = state.conn.execute(
                "SELECT status, live_state FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            self.assertEqual((row["status"], row["live_state"]), ("open", "muted"))
            # the reclaimed command is dispatchable again
            self.assertIsNotNone(
                commands.take_next(state.conn, commands.CAPTURE_LIFECYCLE)
            )

    def test_worker_restart_adopts_an_orphaned_transcript(self):
        # The exact crash publish_intent exists for: the file was revealed, then the
        # process died before COMMIT, so the row has no transcript_path. A restart
        # must ADOPT the orphan rather than let the next publish mint a second name.
        # Driven through role_startup, because "the reconciler works" was never the
        # doubt -- "anything calls it" was.
        conn = self.seed_store()
        now = _iso(BASE)
        cur = conn.execute(
            "INSERT INTO sessions (uuid, kind, status, started_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            ("u1", "live", "ended", now, now, now),
        )
        session_id = int(cur.lastrowid)

        body = "# orphaned transcript\n"
        final = self.paths.transcripts_dir / "2026-07-22 orphan.md"
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_text(body, encoding="utf-8")
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        write_publish_intent(
            self.paths.staging_dir, session_id, final, digest, partial=False
        )
        conn.close()

        with startup.role_startup(runtime.WORKER, self.paths) as state:
            self.assertEqual(state.recovery["publish_intents"]["adopted"], [session_id])
            row = state.conn.execute(
                "SELECT status, transcript_path FROM sessions WHERE id=?", (session_id,)
            ).fetchone()
            self.assertEqual(row["status"], "published")
            self.assertEqual(row["transcript_path"], str(final))
        # the intent is retired, so a second restart is a no-op rather than a re-adopt
        self.assertFalse(
            publish_intent_path(self.paths.staging_dir, session_id).exists()
        )

    def test_a_failing_recovery_pass_does_not_block_startup(self):
        # One unrecoverable artefact must not stop the role from starting, or a
        # single bad file becomes an unbootable app. The failure is reported, not
        # swallowed: it lands in the summary AND in the run log.
        real = startup.reconcile_all

        def exploding(*args, **kwargs):
            return {"errors": {"gate_intents": "RuntimeError: simulated"}}

        startup.reconcile_all = exploding
        try:
            with self.assertLogs("escuchito_core.startup", level="ERROR") as logs:
                with startup.role_startup(runtime.WORKER, self.paths) as state:
                    self.assertIn("gate_intents", state.recovery["errors"])
            self.assertTrue(any("gate_intents" in line for line in logs.output))
        finally:
            startup.reconcile_all = real


class SecondInstanceTests(StartupTestBase):
    def test_second_instance_of_the_same_role_is_refused(self):
        with startup.role_startup(runtime.SUPERVISOR, self.paths):
            with self.assertRaises(runtime.AlreadyRunningError):
                with startup.role_startup(runtime.SUPERVISOR, self.paths):
                    pass

    def test_the_two_roles_do_not_contend(self):
        # One lock file per role: the supervisor and the worker are designed to run
        # at the same time, so sharing a lock would deadlock the product.
        with startup.role_startup(runtime.SUPERVISOR, self.paths):
            with startup.role_startup(runtime.WORKER, self.paths):
                pass

    def test_unknown_role_refused(self):
        with self.assertRaises(ValueError):
            with startup.role_startup("cli", self.paths):
                pass


if __name__ == "__main__":
    unittest.main()
