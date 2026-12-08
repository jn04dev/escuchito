"""PD-4: a stop the app makes on purpose is not a crash (ENG-7, ENG-12).

One test per deliberate stop path: shutdown (the ``shutdown`` call, and the shell closing
the core's stdin, which is how a quit reaches the core and how an update or an install
quits it, ``main.rs:88-102``), an update (``command`` ``shutdown_for_update``, after which
the worker exits by itself), consent turned off, and a settings restart. In each, the
worker the app stops is caught mid-transcription. The test then runs the next worker start
for real (``test_crash_counts.start_worker``, killed in its first transcription so that the
count is read before anything is transcribed) and finds: the marker was written before
the stop, no attempt counted, the marker cleared by that start, and no restart counted by
ENG-12's guard. A control stops the worker without the app: the next start counts 1.
"""
import os
import signal
import sqlite3
from pathlib import Path
from unittest import mock

from escuchito_core import commands
from escuchito_core.app_service import AppService
from escuchito_core.asr import attempts
from escuchito_core.settings import Settings
from tests.test_crash_counts import NOW, StoreCase, start_worker
from tests.test_worker_restart import Child
from tests.test_worker_restart_app import Server


class StopCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.segment, self.audio = self.recording()
        self.marker_at_stop, self.spawned = [], []
        self.app = AppService(home=self.paths.home, transcripts_dir=self.paths.transcripts_dir,
                              popen_factory=self.popen, settings=Settings(consent_accepted=True))
        self.server = Server()
        self.app._register(self.server)
        self.app._start_children()
        self.worker = self.spawned[0]

    def popen(self, argv, **kwargs):
        child = Child()
        child.role = argv[-1]

        def stop(c=child):
            if c.role == "worker" and c.returncode is None:
                self.caught_mid_transcription()
            c.returncode = -signal.SIGTERM

        child.terminate = child.kill = stop
        child.wait = lambda timeout=None, c=child: c.returncode
        self.spawned.append(child)
        return child

    def marker(self):
        return (self.paths.locks_dir / attempts.STOP_MARKER).exists()

    def caught_mid_transcription(self):
        """What a worker stopped mid-transcription leaves: its part ``transcribing``. For a
        settings restart this is the only way to catch one: a change is refused while a part
        is transcribing, so a stop catches one only when the claim lands just after that check."""
        self.marker_at_stop.append(self.marker())
        self.conn.execute("UPDATE segments SET status='transcribing' WHERE id=?", (self.segment,))

    def next_start(self):
        self.app.restarts.watch()   # a monitor pass first: nothing to restart, nothing counted
        self.assertEqual(self.app.restarts.restarts, 0)
        done = start_worker(self.paths, self.audio.name)
        self.assertEqual(done.returncode, -signal.SIGKILL, done.stderr)
        return tuple(self.row(self.segment))[:2]

    def assertNoAttemptCounted(self):
        self.assertEqual(self.marker_at_stop, [True])
        self.assertEqual(self.next_start(), ("transcribing", 0))
        self.assertFalse(self.marker())


class DeliberateStopTests(StopCase):
    def test_shutdown_counts_no_attempt(self):
        self.assertEqual(self.server.call("shutdown"), {"ok": True})
        self.assertNoAttemptCounted()

    def test_the_shell_closing_the_core_s_stdin_counts_no_attempt(self):
        self.server.done.set()   # serve_forever returns: stdin reached its end
        self.assertEqual(self.app.run(self.server), 0)
        self.assertNoAttemptCounted()

    def test_an_update_counts_no_attempt_and_its_exit_is_not_restarted(self):
        self.assertIn("command_id", self.server.call("command", {"kind": "shutdown_for_update"}))
        self.caught_mid_transcription()   # the worker answers it, or is killed first, and exits
        self.worker.returncode = 0
        self.assertNoAttemptCounted()
        self.assertEqual([c.role for c in self.spawned], ["worker", "supervisor"])

    def test_consent_turned_off_counts_no_attempt(self):
        self.server.call("settings.set", {"values": {"consent_accepted": False}})
        self.assertNoAttemptCounted()

    def test_a_settings_restart_counts_no_attempt(self):
        flipped = not self.app.settings.standby_enabled
        self.server.call("settings.set", {"values": {"standby_enabled": flipped}})
        self.assertEqual([c.role for c in self.spawned], ["worker", "supervisor"] * 2)
        self.assertNoAttemptCounted()

    def test_control_a_worker_stopped_without_the_app_is_counted_and_restarted(self):
        self.caught_mid_transcription()
        self.worker.returncode = -signal.SIGKILL
        self.app.restarts.watch()
        self.assertEqual((self.marker_at_stop, self.app.restarts.restarts), ([False], 1))
        done = start_worker(self.paths, self.audio.name)
        self.assertEqual(done.returncode, -signal.SIGKILL, done.stderr)
        self.assertEqual(tuple(self.row(self.segment))[:2], ("transcribing", 1))


class FailedStopRequestTests(StopCase):
    """C2: a stop the app asks for and fails to request leaves nothing marked, so a later
    crash of that worker is restarted and counted (ENG-12, ENG-7). Consent off is not left
    to a request (C5): its children are stopped whatever the session's end does, each
    marked only just before it is stopped, and nothing starts one again without consent."""

    def busy_store(self):
        return mock.patch.object(commands, "enqueue",
                                 side_effect=sqlite3.OperationalError("database is locked"))

    def assertALaterCrashIsRestartedAndCounted(self):
        self.conn.execute("UPDATE segments SET status='transcribing' WHERE id=?", (self.segment,))
        self.worker.returncode = -signal.SIGKILL   # it crashes mid-transcription
        self.app.restarts.watch()
        workers = [c for c in self.spawned if c.role == "worker"]
        self.assertEqual((self.app.restarts.restarts, len(workers)), (1, 2))
        self.assertFalse(self.marker())
        done = start_worker(self.paths, self.audio.name)
        self.assertEqual(done.returncode, -signal.SIGKILL, done.stderr)
        self.assertEqual(tuple(self.row(self.segment))[:2], ("transcribing", 1))

    def test_an_update_whose_request_fails_leaves_the_worker_unmarked(self):
        with self.busy_store(), self.assertRaises(sqlite3.OperationalError):
            self.server.call("command", {"kind": "shutdown_for_update"})
        self.assertALaterCrashIsRestartedAndCounted()

    def test_consent_off_whose_session_end_request_fails_restarts_no_worker(self):
        # C5 inverts C2's test of this case: the worker no longer runs on without consent.
        self.conn.execute("INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) "
                          "VALUES ('open','live','open',?,?,?)", (NOW, NOW, NOW))
        with self.busy_store(), self.assertRaises(sqlite3.OperationalError):
            self.server.call("settings.set", {"values": {"consent_accepted": False}})
        self.worker.returncode = -signal.SIGKILL   # a crash, had it run on
        self.app.restarts.watch()
        self.assertEqual(([c.role for c in self.spawned], self.app.restarts.restarts),
                         (["worker", "supervisor"], 0))
        self.assertNoAttemptCounted()   # consent off's own stop, marked just before it

    def test_consent_off_whose_session_end_cannot_open_the_store_stops_both_children(self):
        open_store = self.app._conn

        def conn():   # the store fails from the moment consent is saved off: the session's end
            if not self.app.settings.consent_accepted:
                raise sqlite3.OperationalError("unable to open database file")
            return open_store()

        with mock.patch.object(self.app, "_conn", conn), self.assertRaises(sqlite3.OperationalError):
            self.server.call("settings.set", {"values": {"consent_accepted": False}})
        self.assertEqual(self.server.call("status")["processes"], {})
        self.assertEqual([c.returncode for c in self.spawned], [-signal.SIGTERM] * 2)


STRUGGLING = ("import sys; from tests.test_deliberate_stops import struggling_start; "
              "struggling_start(sys.argv[1], %r)")


def struggling_start(plan, how):
    """The child: ``worker_start`` with its first reconciler pass raising (``how`` "pass"),
    its first two clears of the marker failing ("clear") or every clear failing ("never").
    When the engine is handed its first claimed part it notes in ``<plan>.seen`` whether the
    marker is there, and how many clears were tried; ``<plan>.clears`` counts every clear."""
    from escuchito_core import reconciler
    from tests import test_crash_counts
    real_tick, real_clear, real_transcribe = (reconciler.tick, attempts.clear_stop_marker,
                                              test_crash_counts.Engine.transcribe)
    passes, clears = [], []

    def tick(ctx):
        passes.append(1)
        if how == "pass" and len(passes) == 1:
            raise sqlite3.OperationalError("database is locked")   # a busy store, say
        return real_tick(ctx)

    def clear(paths):
        clears.append(1)
        Path(plan + ".clears").write_text(str(len(clears)), encoding="utf-8")
        if how == "never" and len(clears) > 20:
            os._exit(3)   # still trying: the retries have no bound, and the test fails on this exit
        if how == "never" or (how == "clear" and len(clears) <= 2):
            raise PermissionError("synthetic")
        real_clear(paths)

    def transcribe(self, wav_path):
        marker = Path(os.environ["ESCUCHITO_HOME"], "locks", attempts.STOP_MARKER)
        Path(plan + ".seen").write_text(f"{marker.exists()} {len(clears)}", encoding="utf-8")
        return real_transcribe(self, wav_path)

    reconciler.tick, attempts.clear_stop_marker = tick, clear
    reconciler.CLEAR_RETRY_S = 0.05
    test_crash_counts.Engine.transcribe = transcribe
    test_crash_counts.worker_start(plan)


class MarkerClearedAtEveryStartTests(StoreCase):
    def test_every_worker_start_clears_the_marker(self):
        self.recording()
        for _ in range(2):
            attempts.mark_deliberate_stop(self.paths)
            done = start_worker(self.paths)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertFalse((self.paths.locks_dir / attempts.STOP_MARKER).exists())

    def struggling_start(self, how, *crash_on):
        """A worker start killed in its first transcription; what its engine saw then."""
        done = start_worker(self.paths, *crash_on, child=STRUGGLING % how)
        self.assertEqual(done.returncode, -signal.SIGKILL, done.stderr)
        return (self.paths.home.parent / "plan.txt.seen").read_text(encoding="utf-8")

    def test_a_first_pass_that_raises_still_clears_the_marker_before_the_first_claim(self):
        # C4: the clear does not wait for a complete first pass, so the crash after it counts.
        segment, audio = self.recording()
        attempts.mark_deliberate_stop(self.paths)
        self.assertEqual(self.struggling_start("pass", audio.name).split()[0], "False")
        done = start_worker(self.paths, audio.name)
        self.assertEqual(done.returncode, -signal.SIGKILL, done.stderr)
        self.assertEqual(tuple(self.row(segment))[:2], ("transcribing", 1))

    def test_a_clear_that_fails_is_retried_and_nothing_is_claimed_before_it_succeeds(self):
        _, audio = self.recording()
        attempts.mark_deliberate_stop(self.paths)
        self.assertEqual(self.struggling_start("clear", audio.name), "False 3")

    def test_a_clear_that_always_fails_ends_the_worker_non_zero_before_any_claim(self):
        # C6: after three tries the worker exits, so ENG-12's guard restarts it and, at the
        # hour's limit, shows "Transcription stopped"; it never waits unseen with the marker.
        segment, audio = self.recording()
        attempts.mark_deliberate_stop(self.paths)
        done = start_worker(self.paths, audio.name, child=STRUGGLING % "never")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("MarkerNotCleared", done.stderr.strip().splitlines()[-1])
        plan = self.paths.home.parent / "plan.txt"
        self.assertEqual(Path(f"{plan}.clears").read_text(encoding="utf-8"), "3")
        self.assertFalse(Path(f"{plan}.seen").exists())   # the engine was handed no part
        self.assertEqual(tuple(self.row(segment))[:2], ("captured", 0))


if __name__ == "__main__":
    import unittest
    unittest.main()
