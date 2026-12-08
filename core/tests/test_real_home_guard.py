"""PD-5's guard function, ``real_home_guard.refuse_real_home`` (plan PD-5, lane L02).

No test here reads or writes the real defaults. The seam defaults
(``config._DEFAULT_HOME`` and ``config._DEFAULT_TRANSCRIPTS``) are injected into a
temporary folder; the fixed real defaults, taken from the user database as the guard
takes them, are only ever passed to the guard function, which resolves a path and
creates nothing. Every test sets ``__version__`` and ``sys.frozen`` itself
(``run_as``), so the file passes before and after the release drops the version
suffix. ``LiveVersionTest`` is the one exception: it reads the live version on purpose.

The differential sweep the lane's done-check names is ``tests._home_sweep``, run in the
suite by ``tests.test_real_home_sweep``: it judges code trees in child processes, so the
head, ``main`` and the last gated head can be judged side by side.
"""
import os
import pwd
import re
import sys
import tempfile
import unicodedata
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import escuchito_core
from escuchito_core import config
from escuchito_core import real_home_guard as guard

_MISSING = object()
PRE_RELEASES = ("1.0.0-dev", "2.0.0-dev", "1.0.0rc1", "1.0.0.dev0", "1.0.0+local")
ODD_VERSIONS = ("1.0.0\n", " 1.0.0", "v1.0.0", "1.0", "1.0.0.0", "\u0661.\u0660.\u0660", "")


@contextmanager
def run_as(version, frozen=None):
    """Patch the release conditions; ``frozen=None`` is a run from source (no
    ``sys.frozen`` at all, as a source interpreter has none)."""
    old = getattr(sys, "frozen", _MISSING)
    with mock.patch.object(escuchito_core, "__version__", version):
        try:
            if frozen is None:
                if old is not _MISSING:
                    del sys.frozen
            else:
                sys.frozen = frozen
            yield
        finally:
            if old is not _MISSING:
                sys.frozen = old
            elif hasattr(sys, "frozen"):
                del sys.frozen


def fixed_defaults(account=None):
    """The two fixed real defaults under ``account`` (default: the true account home)."""
    account = Path(account or pwd.getpwuid(os.getuid()).pw_dir)
    return (account / "Library" / "Application Support" / "escuchito",
            account / "Documents" / "Escuchito")


class SeamTestCase(unittest.TestCase):
    """Both seam defaults injected into a fresh temporary folder (created, as a real
    home is), both environment variables cleared, and a source run at a pre-release."""

    release = ("1.0.0-dev", None)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.default_home = self.root / "seam" / "home" / "escuchito"
        self.default_tx = self.root / "seam" / "docs" / "Escuchito"
        for folder in (self.default_home, self.default_tx):
            folder.mkdir(parents=True)
        self.enterContext(mock.patch.multiple(
            config, _DEFAULT_HOME=self.default_home, _DEFAULT_TRANSCRIPTS=self.default_tx))
        self.enterContext(mock.patch.dict(os.environ))
        for key in (config.ENV_HOME, config.ENV_TRANSCRIPTS):
            os.environ.pop(key, None)
        if self.release is not None:
            self.enterContext(run_as(*self.release))

    def assertRefused(self, path):
        with self.assertRaises(guard.RealHomeRefused) as caught:
            guard.refuse_real_home(path, what="test path")
        return caught.exception


class ReleaseConditionTests(SeamTestCase):
    def test_a_source_run_is_refused_at_every_version(self):
        for version in ("1.0.0", "10.20.30") + PRE_RELEASES:
            for frozen in (None, False):
                with self.subTest(version=version, frozen=frozen), run_as(version, frozen):
                    self.assertRefused(self.default_home)
                    self.assertRefused(self.default_tx)

    def test_a_frozen_build_at_anything_but_a_plain_version_is_refused(self):
        for version in PRE_RELEASES + ODD_VERSIONS:
            with self.subTest(version=version), run_as(version, True):
                self.assertRefused(self.default_home)
                self.assertRefused(fixed_defaults()[0])

    def test_only_a_frozen_build_at_a_plain_version_passes(self):
        for version in ("1.0.0", "10.20.30"):
            with self.subTest(version=version), run_as(version, True):
                for path in (self.default_home, self.default_tx) + fixed_defaults():
                    guard.refuse_real_home(path, what="home")

    def test_conditions_are_read_at_call_time(self):
        with run_as("1.0.0", True):
            guard.refuse_real_home(self.default_home, what="home")
        self.assertRefused(self.default_home)


class PathFormTests(SeamTestCase):
    def test_each_protected_path_and_what_lies_under_it_is_refused(self):
        for base in (self.default_home, self.default_tx) + fixed_defaults():
            for path in (base, base / "escuchito.sqlite3", base / "logs" / "app.log"):
                with self.subTest(path=path):
                    self.assertRefused(path)
                    self.assertRefused(str(path))

    def test_a_symlink_to_the_folder_or_to_its_parent_is_refused(self):
        to_folder, to_parent = self.root / "to-home", self.root / "to-parent"
        to_folder.symlink_to(self.default_home)
        to_parent.symlink_to(self.default_home.parent)
        for path in (to_folder, to_folder / "logs", to_parent / "escuchito"):
            self.assertRefused(path)

    def test_another_case_dot_segments_and_doubled_or_trailing_slashes(self):
        home = str(self.default_home)
        for form in (home.upper(), home.swapcase(), home + "/", home + "/.", home + "//",
                     home.replace("/seam/", "/./seam//"), home + "/zz/..",
                     str(self.default_home.parent / "zz" / ".." / "escuchito")):
            with self.subTest(form=form):
                self.assertRefused(form)

    def test_a_protected_path_reached_through_a_symlink_is_resolved_too(self):
        alias = self.root / "alias"
        alias.symlink_to(self.default_home.parent)
        with mock.patch.object(config, "_DEFAULT_HOME", alias / "escuchito"):
            self.assertRefused(self.default_home / "logs")

    def test_a_path_that_cannot_be_resolved_is_refused(self):
        loop = self.root / "loop"
        loop.symlink_to(loop)
        for path in (loop / "home", "~no-such-user-zz9/home"):
            with self.subTest(path=path):
                self.assertIn("cannot be resolved", str(self.assertRefused(path)))

    def test_tilde_and_relative_forms(self):
        os.environ["HOME"] = str(self.root / "seam")
        self.assertRefused("~/home/escuchito")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.default_home.parent)
        self.assertRefused("escuchito")
        self.assertRefused("./zz/../escuchito/logs")

    def test_nfc_and_nfd_spellings_of_a_folder_name(self):
        accented = self.root / "nf" / unicodedata.normalize("NFC", "Escuch\u00edto")
        accented.mkdir(parents=True)
        with mock.patch.object(config, "_DEFAULT_TRANSCRIPTS", accented):
            for form in ("NFC", "NFD"):
                self.assertRefused(unicodedata.normalize(form, str(accented)))

    def test_a_neighbouring_folder_name_passes(self):
        for base in (self.default_home, self.default_tx) + fixed_defaults():
            for name in ("-scratch", "-wt", "-old", "2"):
                guard.refuse_real_home(base.parent / (base.name + name), what="home")
            guard.refuse_real_home(base.parent, what="home")

    def test_a_neighbour_passes_load_while_the_default_and_its_children_fail(self):
        neighbour = self.default_tx.parent / "Escuchito-scratch"
        paths = config.load(home=self.root / "scratch-home", transcripts_dir=neighbour)
        self.assertEqual(paths.transcripts_dir, neighbour)
        for refused in (self.default_tx, self.default_tx / "sub"):
            with self.subTest(transcripts=refused), self.assertRaises(guard.RealHomeRefused):
                config.load(home=self.root / "scratch-home", transcripts_dir=refused)


class SeamAndAccountTests(SeamTestCase):
    def test_patching_the_seam_moves_both_the_fallback_and_the_guard(self):
        os.environ[config.ENV_TRANSCRIPTS] = str(self.root / "tx")
        with run_as("1.0.0", True):
            self.assertEqual(config.load().home, self.default_home)
            del os.environ[config.ENV_TRANSCRIPTS]
            self.assertEqual(config.load(home=self.root / "h").transcripts_dir, self.default_tx)
            os.environ[config.ENV_TRANSCRIPTS] = str(self.root / "tx")
        with self.assertRaises(guard.RealHomeRefused) as caught:
            config.load()
        self.assertIn(str(self.default_home), str(caught.exception))
        for real in fixed_defaults():
            self.assertRefused(real)

    def test_a_changed_home_does_not_move_the_fixed_defaults(self):
        account = self.root / "account"
        real = fixed_defaults(account)[0]
        real.mkdir(parents=True)
        os.environ.update({"HOME": str(self.root / "elsewhere"), config.ENV_HOME: str(real),
                           config.ENV_TRANSCRIPTS: str(self.root / "tx")})
        with mock.patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir=str(account))):
            with self.assertRaises(guard.RealHomeRefused):
                config.load()
        self.assertEqual(list(real.iterdir()), [])

    def test_the_true_account_defaults_ignore_home(self):
        os.environ["HOME"] = str(self.root / "elsewhere")
        for real in fixed_defaults():
            self.assertRefused(real)

    def test_the_refusal_names_the_path_the_match_the_version_and_frozen(self):
        with run_as("1.0.0-dev", True):
            refusal = self.assertRefused(self.default_home / "x")
        self.assertIsInstance(refusal, config.ConfigError)
        for part in (str(self.default_home / "x"), str(self.default_home), "1.0.0-dev",
                     "frozen: yes", config.ENV_HOME, config.ENV_TRANSCRIPTS):
            self.assertIn(part, str(refusal))


class LiveVersionTest(SeamTestCase):
    """Run by L26's done-check: a frozen build at the live ``__version__`` is refused
    while the version carries a suffix and allowed once it does not."""

    release = None

    def test_the_live_version_decides_for_a_frozen_build(self):
        plain = re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", escuchito_core.__version__)
        with mock.patch.object(sys, "frozen", True, create=True):
            if plain:
                guard.refuse_real_home(self.default_home, what="home")
            else:
                self.assertRefused(self.default_home)


if __name__ == "__main__":
    unittest.main()
