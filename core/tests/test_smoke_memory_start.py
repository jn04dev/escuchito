"""build/smoke_memory.py: where a measured run may start, and the places it writes (PD-5, PKG-4).

Before anything starts, the run's final environment (``--home`` and ``--transcripts``
over the caller's) passes ``build/run_scratch.py``'s checks (PD-5), and the home is new,
empty, or holds only ``models/`` with catalogue model folders (B2's prepared speaker
models). ``--out`` and ``--fixture-out`` are checked too, before anything is created. The
defaults are injected through the guard's seam, as in ``test_run_scratch``; the core's
start is recorded, not run, and a fixture is recorded instead of made with ``say``.
"""
import contextlib
import importlib.util
import io
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("smoke_memory", REPO / "build" / "smoke_memory.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke_memory = _load()


class Launched(Exception):
    """The run reached the point of starting the core."""


class StartCase(unittest.TestCase):
    def setUp(self):
        from escuchito_core import config, supervisor

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.default_home, self.default_transcripts = self.tmp / "Real" / "AppHome", self.tmp / "Real" / "Exports"
        for patch in (mock.patch.object(config, "_DEFAULT_HOME", self.default_home),
                      mock.patch.object(config, "_DEFAULT_TRANSCRIPTS", self.default_transcripts),
                      mock.patch.object(supervisor, "_V1_HOME", self.tmp / "Real" / "V1Home"),
                      mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(self.tmp / "scratch" / "hf-copy")})):
            patch.start()
            self.addCleanup(patch.stop)
        self.home, self.transcripts = self.tmp / "scratch" / "home", self.tmp / "scratch" / "transcripts"
        self.core = self.tmp / "escuchito-core"

    def start(self, *extra, home=None, transcripts=None):
        """The exit code, or "launched" when the run started the core (recorded, not run).
        A fixture the run would make with ``say`` is recorded in ``fixtures_made`` instead."""
        launched, self.launched_env, self.fixtures_made = [], None, []

        def popen(argv, *_args, **kwargs):
            launched.append(argv)
            self.launched_env = kwargs.get("env")
            for stream in (kwargs.get("stdout"), kwargs.get("stderr")):
                getattr(stream, "close", lambda: None)()  # the run's log, which nothing else will close
            raise Launched

        commands = types.ModuleType("subprocess")
        commands.__dict__.update(vars(subprocess))
        commands.Popen = popen
        argv = ["--core", str(self.core), "--home", str(home or self.home),
                "--transcripts", str(transcripts or self.transcripts), "--fixture", str(self.tmp / "f.wav"),
                "--out", str(self.tmp / "scratch" / "evidence"), *extra]
        made = mock.patch.object(smoke_memory, "_make_fixture", lambda path, *_: self.fixtures_made.append(path) or {})
        with mock.patch.object(smoke_memory, "subprocess", commands), made, contextlib.redirect_stdout(io.StringIO()):
            try:
                code = smoke_memory.main(argv)
            except Launched:
                code = "launched"
        self.assertEqual(launched, [[str(self.core), "app"]] if code == "launched" else [])
        return code

    def model_folder(self, model_id, home=None):
        folder = (home or self.home) / "models" / model_id
        folder.mkdir(parents=True)
        (folder / "model.onnx").write_bytes(b"stand-in weights")
        return folder


SPEECH, SEGMENTATION = "parakeet-ultra-Q8_0", "sherpa-onnx-pyannote-segmentation-3-0"
VOICEPRINT = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced"


class ScratchEnvironmentTest(StartCase):
    def test_two_scratch_folders_start(self):
        self.assertEqual(self.start(), "launched")

    def test_transcripts_at_the_default_folder_are_refused_before_anything_starts(self):
        self.assertEqual(self.start(transcripts=self.default_transcripts), 2)
        self.assertEqual(self.start(transcripts=self.default_transcripts / "b1"), 2)

    def test_a_home_at_the_default_home_is_refused_before_anything_starts(self):
        self.assertEqual(self.start(home=self.default_home), 2)
        self.assertFalse(self.default_home.exists(), "the run wrote into the default home")

    def test_an_export_folder_holding_a_link_to_a_protected_path_is_refused(self):
        (self.default_home / "logs").mkdir(parents=True)
        self.transcripts.mkdir(parents=True)
        (self.transcripts / "logs").symlink_to(self.default_home / "logs")
        self.assertEqual(self.start(), 2)

    def test_a_literal_tilde_home_starts_the_core_in_the_home_that_was_checked(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            self.assertEqual(self.start(home="~/scratch/home"), "launched")
        self.assertEqual(self.launched_env["ESCUCHITO_HOME"], str(self.home))


class OutputPlacesTest(StartCase):
    """Every place the run writes (``--out``, ``--fixture-out``) is checked against the
    protected paths before anything is created (Q2)."""

    def test_an_out_folder_under_a_protected_home_is_refused_before_anything_is_created(self):
        self.assertEqual(self.start("--out", str(self.default_home / "logs")), 2)
        self.assertFalse(self.default_home.exists(), "the run wrote into the protected home")
        self.assertFalse(self.home.exists())

    def test_a_fixture_out_under_a_protected_home_is_refused_before_anything_is_made(self):
        self.assertEqual(self.start("--fixture-out", str(self.default_home / "settings.json")), 2)
        self.assertEqual(self.fixtures_made, [])
        self.assertFalse(self.default_home.exists())

    def test_an_existing_out_folder_that_is_a_link_into_a_protected_home_is_refused(self):
        (self.default_home / "logs").mkdir(parents=True)
        (self.tmp / "scratch").mkdir()
        (self.tmp / "scratch" / "evidence").symlink_to(self.default_home / "logs")
        self.assertEqual(self.start(), 2)
        self.assertEqual(list((self.default_home / "logs").iterdir()), [])

    def test_an_out_folder_holding_a_link_into_a_protected_home_is_refused(self):
        (self.default_home / "logs").mkdir(parents=True)
        (self.tmp / "scratch" / "evidence").mkdir(parents=True)
        (self.tmp / "scratch" / "evidence" / "app.log").symlink_to(self.default_home / "logs" / "app.log")
        self.assertEqual(self.start(), 2)
        self.assertEqual(list((self.default_home / "logs").iterdir()), [])

    def protected_file(self, name):
        """A stand-in for a protected home's file, for a place the run writes to share by a hard link."""
        (self.default_home / "logs").mkdir(parents=True, exist_ok=True)
        (self.default_home / "logs" / name).write_text("a protected file, a stand-in")
        return self.default_home / "logs" / name

    def test_an_existing_app_log_hard_linked_to_a_protected_file_is_refused_before_it_is_opened(self):
        real = self.protected_file("app.log")
        (self.tmp / "scratch" / "evidence").mkdir(parents=True)
        os.link(real, self.tmp / "scratch" / "evidence" / "app.log")
        code = self.start()
        self.assertEqual(real.read_text(), "a protected file, a stand-in")
        self.assertEqual(code, 2)

    def test_a_fixture_out_hard_linked_to_a_protected_file_is_refused_before_it_is_made(self):
        real, folder = self.protected_file("f.wav"), self.tmp / "scratch" / "f-wav"
        folder.mkdir(parents=True)
        os.link(real, folder / "f.wav")
        self.assertEqual(self.start("--fixture-out", str(folder / "f.wav")), 2)
        self.assertEqual(self.fixtures_made, [])
        self.assertEqual(real.read_text(), "a protected file, a stand-in")

    def test_a_stale_partial_beside_the_fixture_out_is_not_refused(self):
        """The writer (build/fixtures/say_fixture.py, ``_reserve``) stages to a new file of a
        random name, ``.say_fixture-<hex>.partial``, created only if it did not exist, and
        renames it over the target; nothing writes ``<target>.partial``, so a stale one (even
        a hard link to a protected file) is left alone and does not stop the run."""
        real, folder = self.protected_file("f.wav.partial"), self.tmp / "scratch" / "f-wav-partial"
        folder.mkdir(parents=True)
        os.link(real, folder / "f.wav.partial")
        self.assertEqual(self.start("--fixture-out", str(folder / "f.wav")), 0)
        self.assertEqual(self.fixtures_made, [folder / "f.wav"])
        self.assertEqual(real.read_text(), "a protected file, a stand-in")

    def test_an_existing_out_folder_holding_files_of_one_name_starts(self):
        (self.tmp / "scratch" / "evidence").mkdir(parents=True)
        (self.tmp / "scratch" / "evidence" / "app.log").write_text("an earlier run's log")
        self.assertEqual(self.start(), "launched")

    def test_a_fixture_out_in_a_scratch_folder_is_made(self):
        self.assertEqual(self.start("--fixture-out", str(self.tmp / "scratch" / "f.wav")), 0)
        self.assertEqual(self.fixtures_made, [self.tmp / "scratch" / "f.wav"])


class PreparedHomeTest(StartCase):
    def test_a_home_holding_only_catalogue_model_folders_starts(self):
        for model_id in (SPEECH, SEGMENTATION, VOICEPRINT):
            self.model_folder(model_id)
        self.assertEqual(self.start("--speakers"), "launched")

    def test_a_home_holding_only_the_speech_model_starts_without_speakers(self):
        self.model_folder(SPEECH)
        self.assertEqual(self.start(), "launched")

    def test_any_other_state_is_refused(self):
        elsewhere = self.tmp / "elsewhere"
        cases = {"settings": lambda h: (h / "settings.json").write_text("{}"),
                 "a store": lambda h: (h / "escuchito.sqlite3").write_bytes(b""),
                 "models and logs": lambda h: (self.model_folder(SPEECH, h), (h / "logs").mkdir()),
                 "a folder not in the catalogue": lambda h: self.model_folder("not-a-model", h),
                 "a file in models": lambda h: ((h / "models").mkdir(), (h / "models" / SPEECH).write_bytes(b"x")),
                 "models as a file": lambda h: (h / "models").write_bytes(b"x"),
                 "a linked models folder": lambda h: (self.model_folder(SPEECH, elsewhere), (h / "models").symlink_to(
                     elsewhere / "models")),
                 "a speaker model without --speakers": lambda h: self.model_folder(SEGMENTATION, h)}
        for name, make in cases.items():
            with self.subTest(name):
                home = self.tmp / "homes" / name.replace(" ", "-")
                home.mkdir(parents=True)
                make(home)
                self.assertEqual(self.start(home=home), 2)


if __name__ == "__main__":
    unittest.main()
