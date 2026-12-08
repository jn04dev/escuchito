"""Log handler wiring tests.

The thing under test is the one that had no test and no implementation: until 2026-07-29
this package had 33 loggers, 206 call sites and zero handlers. With no handler, Python's
``logging.lastResort`` still printed the 121 WARNING-and-above sites to stderr bare, so what
was lost outright was the 85 DEBUG/INFO sites -- which is where the ordinary progress of a
capture lives.

Do NOT write "a failure that raised nothing looked like silence": the 2026-07-29 failure DID
raise, and ``supervisor.dispatch_capture_commands`` caught it into ``commands.result``,
where it was offered to no logger at any level. Handlers did not fix that and never claimed
to; it was closed separately on 2026-07-31, in the dispatch loop and in ``commands.enqueue``
(see ``DispatchLoggingTests``). What handlers buy is that those records now reach a file.

Every test here restores logging state on cleanup, and the ORDER of registration is
load-bearing: cleanups run LIFO, so ``uninstall`` must be registered AFTER the
``TemporaryDirectory`` to run BEFORE it. Registered the other way round, ``rmtree`` runs
while the ``RotatingFileHandler`` still holds an open fd -- legal on POSIX, but
``PermissionError`` on Windows, which ``README.md`` declares a target and which
``build/win-smoke`` cannot catch (build-and-import only, path-filtered to
``build/win-smoke/**``, so ``core/`` changes never trigger it).
"""
import io
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

from escuchito_core import logsetup
from escuchito_core.config import Paths


class _LogStateMixin:
    def _isolate_logging(self):
        """Safety net for tests that never call ``_paths``. Tests that do get a second,
        later-registered uninstall from ``_paths`` which therefore runs first."""
        self.addCleanup(logsetup.uninstall)

    def _paths(self) -> Paths:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Registered AFTER tmp.cleanup and therefore run BEFORE it (LIFO), so the file
        # handler is closed while its directory still exists. See the module docstring:
        # the reverse order is a Windows failure that macOS cannot see.
        self.addCleanup(logsetup.uninstall)
        root = Path(tmp.name)
        # Disjoint by construction: config refuses overlapping state/transcript trees.
        return Paths(home=root / "home", transcripts_dir=root / "tx")

    def _set_env(self, value):
        old = os.environ.get(logsetup.ENV_LEVEL)

        def restore():
            if old is None:
                os.environ.pop(logsetup.ENV_LEVEL, None)
            else:
                os.environ[logsetup.ENV_LEVEL] = old

        self.addCleanup(restore)
        if value is None:
            os.environ.pop(logsetup.ENV_LEVEL, None)
        else:
            os.environ[logsetup.ENV_LEVEL] = value


class InstallTest(_LogStateMixin, unittest.TestCase):
    def setUp(self):
        self._isolate_logging()
        self._set_env(None)

    def test_a_record_reaches_both_the_stream_and_the_role_file(self):
        paths = self._paths()
        import io

        stream = io.StringIO()
        logsetup.install("supervisor", paths, stream=stream)

        logging.getLogger("escuchito_core.capture.mic").info("first frame at %d", 7)

        logfile = paths.logs_dir / "supervisor.log"
        self.assertIn("first frame at 7", stream.getvalue())
        self.assertIn("first frame at 7", logfile.read_text(encoding="utf-8"))
        # The format carries the logger name, which is how an operator tells the capture
        # path's lines from the pipeline's in one file.
        self.assertIn("escuchito_core.capture.mic", logfile.read_text(encoding="utf-8"))

    def test_the_file_is_named_for_the_role(self):
        """The supervisor and worker run concurrently by design, so one shared file would
        interleave two processes' lines."""
        paths = self._paths()
        logsetup.install("worker", paths)

        self.assertTrue((paths.logs_dir / "worker.log").exists())
        self.assertFalse((paths.logs_dir / "supervisor.log").exists())

    def test_the_root_logger_is_left_alone(self):
        """A library that configures the root logger steals the output of whatever embeds
        it, and the Tauri shell will embed this core."""
        root = logging.getLogger()
        before = list(root.handlers)

        logsetup.install("record", self._paths())

        self.assertEqual(list(root.handlers), before)
        self.assertFalse(logging.getLogger(logsetup.PACKAGE_LOGGER).propagate)

    def test_installing_twice_does_not_double_the_handlers(self):
        paths = self._paths()
        logsetup.install("worker", paths)
        count = len(logging.getLogger(logsetup.PACKAGE_LOGGER).handlers)
        logsetup.install("worker", paths)

        self.assertEqual(
            len(logging.getLogger(logsetup.PACKAGE_LOGGER).handlers), count
        )

    def test_no_paths_still_installs_stream_logging(self):
        """A configuration this cannot resolve must degrade to stderr, never to silence:
        the role is about to report the real error and its own log lines matter."""
        import io

        stream = io.StringIO()
        logsetup.install("worker", None, stream=stream)
        logging.getLogger("escuchito_core.worker").warning("publishing DISABLED")

        self.assertIn("publishing DISABLED", stream.getvalue())

    def test_an_unwritable_log_dir_warns_and_keeps_running(self):
        """Losing file logging must not be what takes a capture daemon down, and least of
        all silently."""
        import io

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        # A FILE where the logs directory needs to be: mkdir raises, nothing else does.
        home = root / "home"
        home.mkdir()
        (home / "logs").write_text("not a directory", encoding="utf-8")
        paths = Paths(home=home, transcripts_dir=root / "tx")

        stream = io.StringIO()
        logsetup.install("supervisor", paths, stream=stream)
        logging.getLogger("escuchito_core.supervisor").info("supervisor started")

        out = stream.getvalue()
        self.assertIn("file logging unavailable", out)
        self.assertIn("supervisor started", out)  # still logging

    def test_uninstall_closes_the_handlers_and_restores_propagation(self):
        paths = self._paths()
        logsetup.install("worker", paths)
        logger = logging.getLogger(logsetup.PACKAGE_LOGGER)
        # Captured BEFORE uninstall: afterwards the logger no longer holds them, so a test
        # that only inspected logger.handlers could never see whether they were CLOSED.
        # Dropping handler.close() from _clear passed this test until this line existed.
        handlers = list(logger.handlers)
        streams = [h.stream for h in handlers if hasattr(h, "stream")]
        self.assertTrue(streams, "expected at least one stream-backed handler")

        logsetup.uninstall()

        self.assertEqual(logger.handlers, [])
        self.assertTrue(logger.propagate)
        self.assertEqual(logger.level, logging.NOTSET)
        for stream in streams:
            # The file handler's fd must be released. A RotatingFileHandler that is removed
            # but not closed leaks one descriptor per install, which is exactly what
            # uninstall exists to prevent.
            if stream not in (sys.stderr, sys.stdout):
                self.assertTrue(stream.closed, f"{stream!r} was removed but not closed")

    def test_the_default_stream_is_stderr(self):
        """The module's central claim is that stderr-only logging beats the silence it
        replaces. Every other test injects an explicit stream, so without this the
        production default is unpinned and could point anywhere, /dev/null included."""
        logsetup.install("worker", None)

        handlers = logging.getLogger(logsetup.PACKAGE_LOGGER).handlers
        streams = [getattr(h, "stream", None) for h in handlers]
        self.assertIn(sys.stderr, streams)

    def test_the_log_file_rotates_rather_than_growing_without_bound(self):
        """The logs directory shares a volume with staging audio and the store, so an
        unbounded file is a (slow) risk to the only host copy of a recording."""
        paths = self._paths()
        logsetup.install("supervisor", paths, stream=io.StringIO())

        handler = next(
            h for h in logging.getLogger(logsetup.PACKAGE_LOGGER).handlers
            if isinstance(h, logging.handlers.RotatingFileHandler)
        )
        self.assertGreater(handler.maxBytes, 0)
        self.assertGreater(handler.backupCount, 0)

    def test_the_format_carries_the_pid(self):
        """``run_cli`` spawns a child in the WORKER role, so two processes can hold one role
        file open. Without a PID an operator reads the child's startup and recovery lines as
        a restart of the live daemon."""
        paths = self._paths()
        logsetup.install("worker", paths, stream=io.StringIO())
        logging.getLogger("escuchito_core.worker").info("worker started")

        self.assertIn(
            f"[{os.getpid()}]",
            (paths.logs_dir / "worker.log").read_text(encoding="utf-8"),
        )

    def test_the_env_var_name_is_the_one_an_operator_types(self):
        """Every other level test reads the name through logsetup.ENV_LEVEL, which makes
        those assertions self-referential: renaming the constant would keep them all green
        while silently disabling the documented override."""
        self.assertEqual(logsetup.ENV_LEVEL, "ESCUCHITO_LOG_LEVEL")


class LevelTest(_LogStateMixin, unittest.TestCase):
    def setUp(self):
        self._isolate_logging()
        self._set_env(None)

    def test_the_default_is_info(self):
        self.assertEqual(logsetup.resolve_level(None), (logging.INFO, None))
        self.assertEqual(logsetup.resolve_level("   "), (logging.INFO, None))

    def test_a_named_level_is_honoured_case_insensitively(self):
        self.assertEqual(logsetup.resolve_level("debug"), (logging.DEBUG, None))
        self.assertEqual(logsetup.resolve_level("WARNING"), (logging.WARNING, None))

    def test_an_integer_level_is_honoured(self):
        self.assertEqual(logsetup.resolve_level("25"), (25, None))

    def test_zero_and_notset_are_refused_because_they_resolve_quieter(self):
        """THE trap this module's choice 3 exists to prevent, delivered by its own code
        until 2026-07-29. ``0`` is the conventional "log everything" value and the literal
        value of ``logging.NOTSET``; it parses cleanly, and ``setLevel(0)`` on a non-root
        logger means "inherit", which with ``propagate=False`` lands on the root's WARNING.
        So an operator asking for everything got LESS than the default, silently."""
        for raw in ("0", "NOTSET", "notset", "-5"):
            with self.subTest(raw=raw):
                level, complaint = logsetup.resolve_level(raw)

                self.assertEqual(level, logging.INFO)
                self.assertIsNotNone(complaint, f"{raw!r} must be complained about")
                self.assertIn("DEBUG", complaint)  # points at what they actually wanted

    def test_zero_does_not_silence_info_end_to_end(self):
        """The unit assertion above is about resolve_level. This one proves the outcome the
        operator cares about: an INFO record still arrives."""
        self._set_env("0")
        stream = io.StringIO()
        logsetup.install("supervisor", None, stream=stream)
        logging.getLogger("escuchito_core.capture.mic").info("AN INFO LINE")

        self.assertIn("AN INFO LINE", stream.getvalue())

    def test_a_bad_level_falls_back_to_info_and_says_so(self):
        """Not a raise: refusing to start a capture daemon over a mistyped diagnostic
        setting loses audio to protect nothing. Not silence either: an operator who asks
        for DEBUG, sees none, and concludes the code path never ran has been misled."""
        level, complaint = logsetup.resolve_level("verbose")

        self.assertEqual(level, logging.INFO)
        self.assertIsNotNone(complaint)
        self.assertIn("verbose", complaint)

    def test_the_env_override_reaches_the_installed_logger(self):
        self._set_env("DEBUG")
        logsetup.install("worker", self._paths())

        self.assertEqual(
            logging.getLogger(logsetup.PACKAGE_LOGGER).level, logging.DEBUG
        )

    def test_the_complaint_is_emitted_through_the_handler_it_configured(self):
        """Ordering, not cosmetics: a warning about the log configuration that is itself
        discarded by the missing log configuration would report nothing."""
        import io

        self._set_env("chatty")
        stream = io.StringIO()
        logsetup.install("worker", None, stream=stream)

        self.assertIn("chatty", stream.getvalue())
        self.assertEqual(
            logging.getLogger(logsetup.PACKAGE_LOGGER).level, logging.INFO
        )


class ChildOfTheAppLogsOnceTest(unittest.TestCase):
    """The app starts the supervisor and worker with their stderr appended to
    ``logs/<role>.log`` (``AppService._start_child``, since 05b3445), and each child's
    ``install`` adds a ``RotatingFileHandler`` on that SAME file. With a stream handler on
    stderr as well, every record was written twice: same millisecond, same pid. Found on
    the 0.2.8 install (IF-1, 2026-10-14); 0.2.6 did it too, but after the handler's first
    rollover the stderr copy followed the renamed file into ``supervisor.log.1``, so the
    current file looked clean.

    Driven through the real chain, a real child process started by ``_start_child``,
    because the double needs both halves: the parent's redirect and the child's install."""

    CHILD = (
        "import logging, sys; sys.path.insert(0, {core!r}); "
        "from escuchito_core import cli; cli._install_logging('supervisor'); "
        "logging.getLogger('escuchito_core.capture.omi_link').info('one record')"
    )

    def test_a_record_from_a_child_the_app_started_is_written_once(self):
        from escuchito_core.app_service import AppService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        core = str(Path(__file__).resolve().parents[1])
        service = AppService(
            home=root / "home", transcripts_dir=root / "tx",
            child_cmd={"supervisor": [sys.executable, "-c", self.CHILD.format(core=core)]},
        )

        service._spawn_child("supervisor")
        self.assertEqual(service.children["supervisor"].wait(timeout=60), 0)

        text = (root / "home" / "logs" / "supervisor.log").read_text(encoding="utf-8")
        self.assertEqual(text.count("one record"), 1, text)


class ChildStderrFollowsRolloverTest(unittest.TestCase):
    """A child the app started has its descriptor 2 on ``logs/<role>.log``, opened by the
    parent. When the file handler rolls that file over, descriptor 2 kept pointing at the
    renamed file, so a crash traceback, a ``warnings`` message or native stderr landed in
    ``<role>.log.1``, after records that stopped at rollover time, and was deleted four
    rollovers later (LOGCR-1 / LOGADV-01, 2026-10-14). It must land in the current file,
    after the records that led to it.

    Driven through the real chain, as ``ChildOfTheAppLogsOnceTest``: a real child started
    by ``_start_child``, with a small ``MAX_BYTES`` so a few records force rollovers."""

    CHILD = (
        "import logging, os, sys, warnings; sys.path.insert(0, {core!r}); "
        "from escuchito_core import cli, logsetup; logsetup.MAX_BYTES = 1024; "
        "cli._install_logging('supervisor'); "
        "log = logging.getLogger('escuchito_core.capture.omi_link'); "
        "[log.info('filler record %d %s', i, 'x' * 60) for i in range(40)]; "
        "log.info('last record before the crash'); "
        "warnings.warn('warning after rollover'); "
        "os.write(2, b'native stderr after rollover\\n'); "
        "raise RuntimeError('crash after rollover')"
    )

    def test_stderr_after_a_rollover_lands_in_the_current_role_file(self):
        from unittest import mock
        from escuchito_core.app_service import AppService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        core = str(Path(__file__).resolve().parents[1])
        service = AppService(
            home=root / "home", transcripts_dir=root / "tx",
            child_cmd={"supervisor": [sys.executable, "-c", self.CHILD.format(core=core)]},
        )

        # An inherited ESCUCHITO_LOG_LEVEL=WARNING would drop the filler and so the rollover.
        with mock.patch.dict(os.environ):
            os.environ.pop(logsetup.ENV_LEVEL, None)
            service._spawn_child("supervisor")
        self.assertEqual(service.children["supervisor"].wait(timeout=60), 1)

        logs = root / "home" / "logs"
        self.assertTrue((logs / "supervisor.log.1").exists(), "no rollover happened")
        text = (logs / "supervisor.log").read_text(encoding="utf-8")
        self.assertIn("last record before the crash", text)
        tail = text[text.index("last record before the crash"):]
        self.assertIn("UserWarning: warning after rollover", tail)
        self.assertIn("native stderr after rollover", tail)
        self.assertIn("RuntimeError: crash after rollover", tail)


class StartChildKeepsOneRotationRuleTest(unittest.TestCase):
    """``_start_child`` used to rename ``<role>.log`` to ``<role>.previous.log`` above
    5,000,000 bytes: a second rotation rule next to the handler's (4 MiB, ``.1`` to
    ``.4``), which overwrote an earlier ``.previous.log`` whenever it fired (LOGADV-02,
    2026-10-14). The handler's rule is the only one: the parent leaves the file alone."""

    def test_a_large_role_file_at_child_start_is_not_renamed_or_overwritten(self):
        from escuchito_core.app_service import AppService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        logs = root / "home" / "logs"
        logs.mkdir(parents=True)
        current, previous = logs / "supervisor.log", logs / "supervisor.previous.log"
        with open(current, "wb") as f:
            f.write(b"the current log\n")
            f.truncate(5_000_001)
        previous.write_bytes(b"an earlier previous log\n")
        service = AppService(
            home=root / "home", transcripts_dir=root / "tx",
            child_cmd={"supervisor": [sys.executable, "-c", "pass"]},
        )

        service._spawn_child("supervisor")
        self.assertEqual(service.children["supervisor"].wait(timeout=60), 0)

        self.assertEqual(current.stat().st_size, 5_000_001)
        with open(current, "rb") as f:
            self.assertEqual(f.read(16), b"the current log\n")
        self.assertEqual(previous.read_bytes(), b"an earlier previous log\n")


class AppRoleLogFileTest(unittest.TestCase):
    """``app.log`` had no line from 2026-09-28 22:38:52 to the 0.2.8 install (IF-4,
    2026-10-14), so it looked broken. It was not: the app role's records do reach it, but
    until this fix its only routine line was ``enqueued command``, written when a person's
    action queues a command, and the supervisor logs showed every command after id 42 was
    queued by the supervisor itself. A quiet log and a broken one looked the same, so the
    app role now says when it starts.

    Run as the shell runs it: the real ``app`` role through ``cli.main`` in a subprocess,
    stdin and stdout as the RPC channel, stderr not a file."""

    def _run_app(self, requests):
        import json
        import subprocess

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        core = str(Path(__file__).resolve().parents[1])
        env = {**os.environ, "ESCUCHITO_HOME": str(root / "home"),
               "ESCUCHITO_TRANSCRIPTS_DIR": str(root / "tx"),
               "PYTHONPATH": os.pathsep.join(filter(None, [core, os.environ.get("PYTHONPATH")]))}
        env.pop(logsetup.ENV_LEVEL, None)
        frames = [{"type": "request", "id": i, "method": m, "params": p}
                  for i, (m, p) in enumerate(requests + [("shutdown", {})], start=1)]
        proc = subprocess.run(
            [sys.executable, "-m", "escuchito_core", "app"], env=env, timeout=60,
            input="".join(json.dumps(f) + "\n" for f in frames),
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return (root / "home" / "logs" / "app.log").read_text(encoding="utf-8")

    def test_the_app_role_writes_a_line_when_it_starts(self):
        text = self._run_app([])

        self.assertRegex(text, r"INFO \[\d+\] escuchito_core\.app_service app role started")

    def test_a_command_the_app_queues_is_logged_in_app_log_once(self):
        text = self._run_app([("command", {"kind": "sync_now"})])

        self.assertEqual(text.count("enqueued command sync_now id=1"), 1, text)


class MainInstallsLoggingTest(_LogStateMixin, unittest.TestCase):
    """``cli.main`` is the ONLY install site, so this is what proves logging is wired at
    all. Three calls in the individual ``run_*`` functions could each be forgotten; L17 in
    this project is exactly that failure, a guard present on the daemon path and absent on
    the CLI one."""

    def setUp(self):
        self._isolate_logging()
        self._set_env(None)

    def test_a_role_run_through_main_gets_handlers_and_a_log_file(self):
        import signal

        from escuchito_core import cli

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        old_int = signal.getsignal(signal.SIGINT)
        old_term = signal.getsignal(signal.SIGTERM)
        old_env = {
            k: os.environ.get(k) for k in ("ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR")
        }
        os.environ["ESCUCHITO_HOME"] = str(root / "home")
        os.environ["ESCUCHITO_TRANSCRIPTS_DIR"] = str(root / "tx")
        try:
            rc = cli.main(["record", "--mic", "--seconds", "0"])
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(rc, 0)
        self.assertTrue(logging.getLogger(logsetup.PACKAGE_LOGGER).handlers)

        # NOT `.exists()`. RotatingFileHandler creates the file at construction (delay is
        # false), so existence is a byproduct of opening it and any wiring break downstream
        # -- a handler level, a filter, a role installing with paths=None -- leaves this
        # green. What carries the risk is whether a RECORD ARRIVES, so assert that. (Note
        # `cli.py` still has no log calls of its own and the routing line is emitted in the
        # supervisor process; since 2026-07-31 the role does emit indirectly, through
        # `commands.enqueue`. This drives a record through the installed handler explicitly
        # rather than depending on either.)
        logfile = root / "home" / "logs" / "record.log"
        logging.getLogger("escuchito_core.capture.mic").info("A REAL RECORD")
        self.assertIn("A REAL RECORD", logfile.read_text(encoding="utf-8"))

    def test_every_role_in_ROLES_has_a_dispatch_branch(self):
        """ROLES, USAGE and the dispatch chain were three hand-maintained copies of one
        fact. Adding a role to ROLES without a branch used to fall through to an
        unconditional `return run_cli(rest)`, which spawns a JSON-RPC client at a real
        worker-role subprocess. _dispatch now raises AssertionError instead, and this test
        makes that checkable rather than conventional.

        Checked by reading _dispatch's SOURCE, deliberately. Calling it would EXECUTE the
        role: `_dispatch("supervisor", ...)` starts a real capture daemon, which scans for
        and connects to any Omi in range and can begin a destructive drain. A test must
        never be the thing that touches the device.
        """
        import inspect

        from escuchito_core import cli

        source = inspect.getsource(cli._dispatch)
        for role in cli.ROLES:
            with self.subTest(role=role):
                self.assertIn(
                    f'role == "{role}"', source,
                    f"{role!r} is in ROLES but _dispatch has no branch for it",
                )
                self.assertIn(role, cli.USAGE, f"{role!r} missing from USAGE")

    def test_an_unknown_role_installs_nothing(self):
        """Rejected before logging, so a typo cannot create a state directory and a log
        file named after itself."""
        from escuchito_core import cli

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        old = os.environ.get("ESCUCHITO_HOME")
        os.environ["ESCUCHITO_HOME"] = str(root / "home")
        try:
            rc = cli.main(["superviser"])  # a plausible typo
        finally:
            if old is None:
                os.environ.pop("ESCUCHITO_HOME", None)
            else:
                os.environ["ESCUCHITO_HOME"] = old

        self.assertEqual(rc, 2)
        self.assertFalse((root / "home" / "logs").exists())
        self.assertEqual(logging.getLogger(logsetup.PACKAGE_LOGGER).handlers, [])

    def test_the_cli_role_does_not_manufacture_a_state_tree(self):
        """A mistyped ESCUCHITO_HOME must not be silently created. `cli` calls neither
        config.load nor ensure_dirs, so letting logging create {home}/logs/ for it was the
        failure ensure_dirs explicitly refuses for transcripts_dir: "pre-creating it would
        silently manufacture a mistyped output folder before anyone noticed"."""
        from escuchito_core import cli

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        old = os.environ.get("ESCUCHITO_HOME")
        os.environ["ESCUCHITO_HOME"] = str(root / "typo-home")
        try:
            # No method: returns 2 before any spawn, so this cannot start a worker child.
            rc = cli.main(["cli"])
        finally:
            if old is None:
                os.environ.pop("ESCUCHITO_HOME", None)
            else:
                os.environ["ESCUCHITO_HOME"] = old

        self.assertEqual(rc, 2)
        self.assertFalse((root / "typo-home").exists())
        # Still logged to stderr, just not to a file it had to invent a home for.
        self.assertTrue(logging.getLogger(logsetup.PACKAGE_LOGGER).handlers)

    def test_a_config_error_is_reported_with_an_exit_code_not_a_traceback(self):
        """The contract _install_logging's docstring asserts, which was previously both
        untested and false: it claimed "the role reports it with the right message and exit
        code" while a ConfigError actually propagated as a raw traceback out of main."""
        from escuchito_core import cli

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        old_env = {
            k: os.environ.get(k) for k in ("ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR")
        }
        # Overlapping trees: config refuses this, because state inside the transcripts tree
        # would sync partially-written SQLite WAL state into a cloud folder.
        os.environ["ESCUCHITO_HOME"] = str(root / "home")
        os.environ["ESCUCHITO_TRANSCRIPTS_DIR"] = str(root / "home" / "inside")
        try:
            rc = cli.main(["record", "--seconds", "0"])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
