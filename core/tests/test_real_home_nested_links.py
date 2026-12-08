"""Re-gate 1's input against PD-5's guard, kept as a fixed list beside the sweep
(``tests._home_sweep``, whose nested family generates its class): row B7 of the
coordinator's ratings of re-gate 1 (Opus F1, Codex RG1-ADV-1).

A link one level inside an allowed home's ``locks/`` or ``logs/`` into a protected home
was never checked: the role's lock write (``runtime.single_instance_lock``, through
``startup.role_startup``) and the app's (``app_service._app_lock``) truncated the protected
file to a PID, and ``AppService._start_child`` gave the child the protected file as its
stderr. Each route test below failed at ``370ab6f`` because the protected file's bytes
changed, so each asserts the bytes before the refusal. The layer tests pin the ruling's two
checks: ``Paths.lock_file`` and ``Paths.log_file`` check the path they return, and
``Paths`` (built, and at ``ensure_dirs``) checks every entry inside ``locks/`` and ``logs/``.
"""
import io
import itertools
import logging
import os
import shutil
from types import SimpleNamespace
from unittest import mock

from escuchito_core import app_service, config, logsetup, startup
from escuchito_core import real_home_guard as guard
from tests.test_real_home_gate_inputs import GateInputCase
from tests.test_real_home_guard import run_as

# Taken before ``RouteTestCase`` stubs them: these tests run the real steps, as far as the
# first write into the lock or the log.
ROLE_STARTUP = startup.role_startup
APP_RUN = app_service.AppService.run
STORE = config.STORE_FILENAME
NAMES = {"locks": ("supervisor.lock", "worker.lock", "app.lock", "zz-unknown.lock"),
         "logs": ("app.log", "supervisor.log", "worker.log", "record.log", "claim.log",
                  "zz-unknown.txt")}


class Stop(Exception):
    """Raised by the stubbed step after the one under test."""


def child_writes(argv, *, stderr, **kwargs):
    """A stand-in child: it writes one line to the stderr it is given, as a real child's
    output does, and starts nothing."""
    stderr.write("synthetic child line\n")
    stderr.flush()
    return SimpleNamespace(poll=lambda: None, pid=0)


def attempt(call):
    try:
        call()
    except Exception as exc:  # noqa: BLE001 - the outcome is asserted after the bytes
        return exc
    return None


class NestedLinkCase(GateInputCase):
    def setUp(self):
        super().setUp()
        self.pristine = self.root / "pristine"
        shutil.copytree(self.default_home, self.pristine, symlinks=True)

    def nested(self, home, folder, name, target):
        (home / folder).mkdir(exist_ok=True)
        (home / folder / name).symlink_to(target)

    def assertRefusedBeforeAnyWrite(self, target, before, caught):
        """The gate's reason first (the protected file's bytes), then the refusal. A file a
        failing run wrote is put back, bytes and times, so the next case starts clean."""
        try:
            self.assertEqual(target.read_bytes(), before, f"the protected {target.name} changed")
            self.assertUntouched()
        finally:
            original = self.pristine / target.relative_to(self.default_home)
            if target.read_bytes() != original.read_bytes():
                shutil.copy2(original, target)
        self.assertIsInstance(caught, guard.RealHomeRefused, repr(caught))


class B7LockLinkTests(NestedLinkCase):
    def test_b7_a_lock_link_is_refused_by_role_startup_before_the_lock_write(self):
        cases = itertools.product(("supervisor", "worker"), (STORE, "settings.json"),
                                  ("before the link", "after the link"))
        for i, (role, name, built) in enumerate(cases):
            with self.subTest(role=role, target=name, paths_built=built):
                home = self.fresh_home(i)
                target = self.default_home / name
                before = target.read_bytes()
                paths = config.load() if built == "before the link" else None
                self.nested(home, "locks", f"{role}.lock", target)

                def run():
                    with ROLE_STARTUP(role, paths or config.load()):
                        pass
                self.assertRefusedBeforeAnyWrite(target, before, attempt(run))

    def test_b7_a_lock_link_is_refused_by_the_app_service_before_its_lock_write(self):
        for i, name in enumerate((STORE, "settings.json")):
            with self.subTest(target=name):
                home = self.fresh_home(i)
                target = self.default_home / name
                before = target.read_bytes()
                self.nested(home, "locks", "app.lock", target)

                def run():
                    service = app_service.AppService(popen_factory=child_writes)
                    with mock.patch.object(service, "_register", side_effect=Stop):
                        APP_RUN(service, mock.Mock())
                self.assertRefusedBeforeAnyWrite(target, before, attempt(run))


class B7LogLinkTests(NestedLinkCase):
    def test_b7_a_log_link_is_refused_by_the_app_service_before_a_child_writes_to_it(self):
        cases = itertools.product(("worker", "supervisor"), (STORE, "logs/app.log"))
        for i, (role, name) in enumerate(cases):
            with self.subTest(role=role, target=name):
                home = self.fresh_home(i)
                target = self.default_home / name
                before = target.read_bytes()
                self.nested(home, "logs", f"{role}.log", target)

                def run():
                    app_service.AppService(popen_factory=child_writes)._spawn_child(role)
                self.assertRefusedBeforeAnyWrite(target, before, attempt(run))

    def test_f2_a_refused_log_file_costs_file_logging_and_the_role_then_refuses(self):
        """Opus F2 of re-gate 1: ``logsetup.install``'s comment says a refused log file
        costs file logging only and that the role's own path check then refuses the run."""
        paths = config.load()
        self.nested(self.scratch_home, "logs", "record.log", self.default_home / "logs" / "app.log")
        try:
            logger = logsetup.install("record", paths, stream=io.StringIO())
            self.assertFalse(any(isinstance(h, logging.FileHandler) for h in logger.handlers))
        finally:
            logsetup.uninstall()
        self.assertRaises(guard.RealHomeRefused, config.load)
        code, err = self.run_role("record", "--seconds", "0")
        self.assertEqual(code, 2, err)
        self.assertIn("record.log", err)
        self.assertUntouched()


class B7LayerTests(NestedLinkCase):
    def test_b7_lock_file_and_log_file_refuse_a_link_made_after_the_paths(self):
        paths = config.load()
        self.nested(self.scratch_home, "locks", "supervisor.lock", self.default_home / STORE)
        self.nested(self.scratch_home, "logs", "record.log", self.default_home / "logs" / "app.log")
        self.assertRaises(guard.RealHomeRefused, paths.lock_file, "supervisor")
        self.assertRaises(guard.RealHomeRefused, paths.log_file, "record")
        self.assertEqual(paths.lock_file("worker"), self.scratch_home / "locks" / "worker.lock")
        self.assertEqual(paths.log_file("worker"), self.scratch_home / "logs" / "worker.log")
        self.assertUntouched()

    def test_b7_paths_and_ensure_dirs_check_every_entry_of_locks_and_logs(self):
        allowed = self.root / "outside" / "allowed.txt"
        allowed.parent.mkdir()
        allowed.write_text("allowed\n", encoding="utf-8")
        targets = (self.default_home / STORE, self.default_home / "logs" / "app.log",
                   self.default_home / "missing-name")
        slots = [(folder, name) for folder, names in NAMES.items() for name in names]
        for i, ((folder, name), target) in enumerate(itertools.product(slots, targets)):
            with self.subTest(entry=f"{folder}/{name}", target=target.name):
                home = self.fresh_home(i)
                (home / folder).mkdir()
                (home / folder / "regular.lock").write_text("4242\n", encoding="utf-8")
                paths = config.Paths(home=home, transcripts_dir=self.scratch_tx)
                self.nested(home, folder, name, target)
                self.assertRaises(guard.RealHomeRefused, config.load)
                self.assertRaises(guard.RealHomeRefused, config.Paths,
                                  home=home, transcripts_dir=self.scratch_tx)
                self.assertRaises(guard.RealHomeRefused, paths.ensure_dirs)
                (home / folder / name).unlink()
                (home / folder / name).symlink_to(allowed)
                config.Paths(home=home, transcripts_dir=self.scratch_tx).ensure_dirs()
                self.assertUntouched()

    def test_b7_a_folder_whose_entries_cannot_be_listed_is_refused_outside_a_release(self):
        for i, folder in enumerate(("locks", "logs")):
            with self.subTest(folder=folder):
                home = self.fresh_home(i)
                (home / folder).mkdir()
                os.chmod(home / folder, 0o300)  # written and searched, never listed
                self.addCleanup(os.chmod, home / folder, 0o700)
                self.assertRaises(guard.RealHomeRefused, config.Paths,
                                  home=home, transcripts_dir=self.scratch_tx)
                with run_as("1.0.0", True):
                    config.Paths(home=home, transcripts_dir=self.scratch_tx).ensure_dirs()
                self.assertUntouched()
