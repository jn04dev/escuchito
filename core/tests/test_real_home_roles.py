"""PD-5's guard, route by route: every row of plan Appendix D that runs code.

Each test injects the defaults (``SeamTestCase``) and fills the injected default home as
a real one is filled: a store and a ``settings.json``, plus one file in the default
transcripts folder. It then runs the route and asserts that nothing under either default
changed: no new entry (store, ``-wal``, ``-shm``, ``logs/``, ``staging/``, ``locks/``, a
lock file, ``backups/``), and no file whose size, time or bytes moved, so no migration and
no device claim either. Each role runs in-process through ``cli.main``; the step after
its paths are resolved (``role_startup``, ``AppService.run``, the claim's radio, the
``cli`` client's child process) is replaced by a stub that fails the test if reached, so
a broken guard fails a test and never starts a daemon or the radio.
"""
import contextlib
import hashlib
import io
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import escuchito_core
from escuchito_core import cli, config, logsetup
from escuchito_core import real_home_guard as guard
from escuchito_core.app_service import AppService
from escuchito_core.db import migrations
from escuchito_core.rpc.server import RpcServer
from escuchito_core.settings import Settings, save_settings
from tests.test_real_home_guard import SeamTestCase, run_as

CORE = Path(__file__).resolve().parents[1]
# One test per role route of Appendix D, named by its row.
ROLE_ROUTES = {"r3_app": ("app",), "r4_app_client": ("app", "--client"),
               "r7_supervisor": ("supervisor",), "r8_worker": ("worker",),
               "r9_record": ("record", "--seconds", "0"), "r10_claim_scan": ("claim",),
               "r10_claim_list": ("claim", "--list"), "r10_claim_release": ("claim", "--release"),
               "r11_stranded": ("stranded",), "r11_stranded_recover": ("stranded", "--recover", "1"),
               "r12_quarantine": ("quarantine",)}


class Reached(AssertionError):
    """A stubbed next step ran: the guard let the route through."""


def _reached(*args, **kwargs):
    raise Reached(args)


def snapshot(root):
    """Every entry under ``root``: its mode, size, modification time and content hash."""
    seen = {}
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(folder) / name
            st = os.lstat(path)
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            seen[str(path.relative_to(root))] = (st.st_mode, st.st_size, st.st_mtime_ns, digest)
    return seen


class RouteTestCase(SeamTestCase):
    def setUp(self):
        super().setUp()
        with run_as("1.0.0", True), mock.patch.object(migrations, "SCHEMA_VERSION", 5):
            migrations.open_db(self.default_home / config.STORE_FILENAME).close()
            save_settings(self.default_home, Settings(transcripts_dir=str(self.default_tx)))
        (self.default_tx / "published.md").write_text("synthetic\n", encoding="utf-8")
        self.scratch_home, self.scratch_tx = self.root / "scratch" / "home", self.root / "scratch" / "tx"
        self.before = snapshot(self.root / "seam")
        for target, stub in (("escuchito_core.startup.role_startup", _reached),
                             ("escuchito_core.worker.role_startup", _reached),
                             ("escuchito_core.asr.get_backend", mock.Mock()),
                             ("escuchito_core.runtime.install_stop_signals", mock.Mock()),
                             ("escuchito_core.capture.claim.claim_device", _reached),
                             ("escuchito_core.capture.omi_link.BleakOmiLink", _reached),
                             ("escuchito_core.app_service.AppService.run", _reached)):
            self.enterContext(mock.patch(target, stub))
        self.enterContext(mock.patch.object(
            RpcServer, "over_stdio", return_value=(mock.Mock(), mock.Mock())))
        os.environ.pop(cli.CORE_RPC_CMD_ENV, None)

    def assertUntouched(self):
        self.assertEqual(snapshot(self.root / "seam"), self.before)

    def run_role(self, *argv):
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(list(argv))
        finally:
            logsetup.uninstall()
        return code, err.getvalue()

    def variants(self):
        """(name, environment, the path the refusal must name). The case variant needs a
        case-insensitive volume, as APFS is by default; it is skipped otherwise."""
        link = self.root / "link-home"
        if not link.exists():
            link.symlink_to(self.default_home)
        found = [("fallback", {}, self.default_home),
                 ("explicit", {config.ENV_HOME: str(self.default_home)}, self.default_home),
                 ("symlink", {config.ENV_HOME: str(link)}, link),
                 ("transcripts unset", {config.ENV_HOME: str(self.scratch_home)}, self.default_tx)]
        other_case = Path(str(self.default_home).swapcase())
        if other_case.exists():
            found.append(("case", {config.ENV_HOME: str(other_case)}, other_case))
        for name, env, refused in found:
            if name not in ("fallback", "transcripts unset"):
                env[config.ENV_TRANSCRIPTS] = str(self.scratch_tx)
            yield name, env, refused

    def environment(self, env):
        os.environ.pop(config.ENV_HOME, None)
        os.environ.pop(config.ENV_TRANSCRIPTS, None)
        os.environ.update(env)


class RoleRouteTests(RouteTestCase):
    """R3, R4, R7 to R12: each role refuses every form of the default before it writes."""

    def check_role(self, *argv):
        for name, env, refused in self.variants():
            with self.subTest(variant=name):
                self.environment(env)
                code, err = self.run_role(*argv)
                self.assertEqual(code, 2, err)
                self.assertIn("refusing the ", err)
                self.assertIn(str(refused), err)
                self.assertUntouched()

    def test_r13_an_unknown_role_creates_nothing(self):
        self.assertEqual(self.run_role("no-such-role")[0], 2)
        self.assertUntouched()

    def test_r17_a_frozen_pre_release_is_refused_and_a_frozen_release_passes(self):
        with run_as("1.0.0-dev", True):
            self.assertEqual(self.run_role("app")[0], 2)
        self.assertUntouched()
        with run_as("1.0.0", True), self.assertRaises(Reached):
            self.run_role("app")

    def test_a_scratch_home_with_both_variables_set_passes(self):
        self.environment({config.ENV_HOME: str(self.scratch_home),
                          config.ENV_TRANSCRIPTS: str(self.scratch_tx)})
        code, err = self.run_role("record", "--seconds", "0")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.scratch_home / config.STORE_FILENAME).is_file())
        self.assertUntouched()


for _name, _argv in ROLE_ROUTES.items():
    setattr(RoleRouteTests, f"test_{_name}", lambda self, argv=_argv: self.check_role(*argv))


class EntryRouteTests(RouteTestCase):
    def test_r1_logging_never_makes_a_log_folder_under_the_default(self):
        for role in cli.STATEFUL_ROLES:
            for name, env, _ in self.variants():
                with self.subTest(role=role, variant=name):
                    self.environment(env)
                    with contextlib.redirect_stderr(io.StringIO()):
                        try:
                            cli._install_logging(role)
                            handlers = logging.getLogger(logsetup.PACKAGE_LOGGER).handlers
                            self.assertFalse(any(isinstance(h, logging.FileHandler) for h in handlers))
                        finally:
                            logsetup.uninstall()
                    self.assertUntouched()

    def test_r2_the_cli_client_writes_nothing_and_its_child_is_r4(self):
        with mock.patch.object(cli.subprocess, "Popen", side_effect=_reached), \
                self.assertRaises(Reached) as caught:
            self.run_role("cli", "status")
        self.assertEqual(caught.exception.args[0][0][-2:], ["app", "--client"])
        self.assertUntouched()

    def test_r15_and_r16_a_source_process_is_refused_at_1_0_0(self):
        # As in-process, the step after the paths is a stub (exit 97), so a broken guard
        # fails this test and never starts the app's supervisor and worker (B5).
        child = ("import os, runpy, sys; from pathlib import Path; import escuchito_core; "
                 "from escuchito_core import app_service, config, startup, worker; "
                 "app_service.AppService.run = startup.role_startup = worker.role_startup = "
                 "(lambda *a, **k: os._exit(97)); escuchito_core.__version__ = '1.0.0'; "
                 "config._DEFAULT_HOME, config._DEFAULT_TRANSCRIPTS = map(Path, sys.argv[1:3]); "
                 "sys.argv = ['escuchito_core'] + sys.argv[3:]; "
                 "runpy.run_module('escuchito_core', run_name='__main__', alter_sys=True)")
        env = {k: v for k, v in os.environ.items() if not k.startswith("ESCUCHITO_")}
        for role in (["record", "--seconds", "0"], ["app"]):
            with self.subTest(role=role):
                done = subprocess.run(
                    [sys.executable, "-c", child, str(self.default_home), str(self.default_tx)] + role,
                    cwd=CORE, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    timeout=120)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn(str(self.default_home), done.stderr)
                self.assertUntouched()

    def test_r14_the_summary_entry_is_gone(self):
        # L08: the frozen entry's --summarize route left with local_summary.py. Summaries
        # come from the helper program, so every argument list reaches cli.main.
        entry = (CORE.parent / "build" / "core_entry.py").read_text(encoding="utf-8")
        self.assertNotIn("--summarize", entry)
        self.assertFalse((CORE / "escuchito_core" / "local_summary.py").exists())


class ServiceRouteTests(RouteTestCase):
    def app(self):
        return AppService(home=self.scratch_home, transcripts_dir=self.scratch_tx,
                          popen_factory=_reached, settings=Settings())

    def test_r5_a_settings_change_naming_the_default_transcripts_folder(self):
        app = self.app()
        # Nothing is saved before run() (lane L03, C2), and a refused set saves nothing.
        saved = self.scratch_home / "settings.json"
        before = saved.read_bytes() if saved.exists() else None
        for target in (self.default_tx, self.default_tx / "sub"):
            with self.subTest(target=target), self.assertRaises(guard.RealHomeRefused):
                app._settings_set({"values": {"transcripts_dir": str(target)}})
        self.assertEqual(app.paths.transcripts_dir, self.scratch_tx)
        self.assertEqual(saved.read_bytes() if saved.exists() else None, before)
        self.assertUntouched()

    def test_r6_a_child_gets_the_parents_checked_paths(self):
        app = self.app()
        app._popen = popen = mock.Mock()
        app._spawn_child("worker")
        env = popen.call_args.kwargs["env"]
        self.assertEqual((env[config.ENV_HOME], env[config.ENV_TRANSCRIPTS]),
                         (str(self.scratch_home), str(self.scratch_tx)))
        self.assertUntouched()


class LayerRouteTests(RouteTestCase):
    def test_r18_config_load_in_each_release_mode(self):
        store = self.default_home / config.STORE_FILENAME
        for version, frozen in (("1.0.0", None), ("1.0.0", False), ("1.0.0-dev", True)):
            with self.subTest(version=version, frozen=frozen), run_as(version, frozen):
                self.assertRaises(guard.RealHomeRefused, config.load)
                self.assertRaises(guard.RealHomeRefused, migrations.open_db, store)
                self.assertUntouched()
        with run_as("1.0.0", True):
            conn = migrations.open_db(config.load().store)
        self.addCleanup(conn.close)
        self.assertEqual(migrations._user_version(conn), migrations.SCHEMA_VERSION)

    def test_r18_load_refuses_the_home_before_reading_its_config_file(self):
        (self.default_home / config.CONFIG_FILENAME).write_text("[paths\n", encoding="utf-8")
        with self.assertRaises(guard.RealHomeRefused):
            config.load(transcripts_dir=self.scratch_tx)

    def test_r18_load_checks_the_transcripts_folder_before_the_overlap_rule(self):
        with self.assertRaises(guard.RealHomeRefused):
            config.load(home=self.default_tx.parent)

    def test_r19_a_hand_built_paths(self):
        for home, tx in ((self.default_home, self.scratch_tx), (self.scratch_home, self.default_tx)):
            with self.subTest(home=home), self.assertRaises(guard.RealHomeRefused):
                config.Paths(home=home, transcripts_dir=tx)
        self.assertUntouched()

    def test_ensure_dirs_checks_again_at_the_write(self):
        with run_as("1.0.0", True):
            paths = config.Paths(home=self.default_home, transcripts_dir=self.scratch_tx)
        self.assertRaises(guard.RealHomeRefused, paths.ensure_dirs)
        self.assertUntouched()

    def test_r20_connect_and_open_db_on_a_bare_path(self):
        for path in (self.default_home / config.STORE_FILENAME, self.default_home / "new.sqlite3",
                     self.default_tx / "x.sqlite3"):
            for opener in (migrations.connect, migrations.open_db):
                with self.subTest(path=path.name, opener=opener.__name__):
                    self.assertRaises(guard.RealHomeRefused, opener, path)
                    self.assertRaises(guard.RealHomeRefused, opener, str(path))
        migrations.connect(":memory:").close()
        self.assertUntouched()

    def test_r21_migrate_on_a_connection_connect_did_not_make(self):
        bare = self.default_home / "bare.sqlite3"
        shutil.copyfile(self.default_home / config.STORE_FILENAME, bare)
        conn = sqlite3.connect(bare)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
        before = snapshot(self.root / "seam")
        self.assertRaises(guard.RealHomeRefused, migrations.migrate, conn)
        self.assertEqual(snapshot(self.root / "seam"), before)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_r22_save_settings_with_a_bare_home(self):
        link = self.root / "to-home"
        link.symlink_to(self.default_home)
        for home in (self.default_home, str(self.default_home), link, self.default_home / "sub"):
            with self.subTest(home=home), self.assertRaises(guard.RealHomeRefused):
                save_settings(home, Settings())
        self.assertUntouched()


if __name__ == "__main__":
    unittest.main()
