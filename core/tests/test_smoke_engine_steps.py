"""build/smoke_engine.py's own steps: the model name it compares, the fixture it makes, the
fixture path it hands the core, and an import that failed (lane L33, L05 rows 21, 22, 28
and 29). The core is not started: its client is a stand-in."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

from escuchito_core import config, supervisor

REPO = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("smoke_engine_steps", REPO / "build" / "smoke_engine.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke_engine = _load()


class ModelFileTest(unittest.TestCase):
    def test_the_model_name_is_read_from_the_path_before_where_it_was_found(self):
        """Row 21: ``health``'s detail is ``<path> (<where>)``; a "where" with a dot in it,
        or a folder with brackets, must not change the name compared with sessions.model."""
        for detail in ("/m/parakeet-ultra-Q8_0.gguf (app)", "/m/parakeet-ultra-Q8_0.gguf (shared cache)",
                       "/m/parakeet-ultra-Q8_0.gguf (shared cache, revision 1.2)",
                       "/a b/models (old)/parakeet-ultra-Q8_0.gguf (app)"):
            with self.subTest(detail=detail):
                self.assertEqual(smoke_engine.model_file(detail), "parakeet-ultra-Q8_0")


class FakeSynth:
    """Stands in for L01's ``say`` synthesiser: one second of silence per turn, written to
    the path it is given, or a partial file and an error when ``fail`` is set."""

    def __init__(self, made, fail=False):
        self.made, self.fail = made, fail

    def voices(self):
        return {}

    def speak(self, voice, text, out):
        out = Path(out)
        self.made.append(out)
        if self.fail:
            out.write_bytes(b"RIFF")
            raise RuntimeError("say failed")
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\0\0" * 16000)


class FixtureTest(unittest.TestCase):
    """Row 22: the turns are synthesised into a folder the run owns, so a reused work
    folder, or two runs at once, cannot overwrite or remove another run's audio."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "home-smoke-engine"
        self.work.mkdir()
        self.theirs = {self.work / f"turn-{n}.wav": f"another run's turn {n}".encode() for n in range(2)}
        for path, data in self.theirs.items():
            path.write_bytes(data)
        self.made = []

    def make(self, fail=False):
        fake = types.ModuleType("say_fixture")
        fake.SaySynth = lambda: FakeSynth(self.made, fail)
        fake.Speaker = lambda voice, language: (voice, language)
        fake._check = lambda *args: None
        with mock.patch.dict(sys.modules, {"say_fixture": fake}):
            return smoke_engine.make_fixture(self.work / "sat4-en-es.wav")

    def assertTheirsUntouched(self):
        self.assertEqual({p: p.read_bytes() for p in self.theirs}, self.theirs)
        self.assertTrue(self.made)
        self.assertFalse([p for p in self.made if p.parent == self.work or p.exists()])

    def test_the_turns_are_made_outside_the_work_folder_and_removed(self):
        manifest = self.make()
        self.assertEqual(len(manifest["turns"]), 2)
        self.assertTheirsUntouched()

    def test_a_failed_synthesis_leaves_nothing_behind(self):
        with self.assertRaises(RuntimeError):
            self.make(fail=True)
        self.assertTheirsUntouched()


class FakeClient:
    """The core's RPC client, answering as a core whose model is installed; the ingest
    command ends with ``result``."""

    def __init__(self, result):
        self.result, self.ingested = result, []

    def call(self, method, params=None, timeout=None):
        if method == "health":
            return {"checks": [{"id": "model", "status": "ok", "detail": "/m/parakeet-ultra-Q8_0.gguf (app)"}]}
        if method == "command":
            self.ingested.append(params["payload"]["paths"])
            return {"command_id": 1}
        if method == "command.result":
            return {"done_at": "2026-11-23T00:00:00Z", "result": self.result}
        return {}

    def close(self):
        pass


class RunTest(unittest.TestCase):
    """The run up to the publish, with the core's start recorded and its client a stand-in;
    scratch folders as ``test_smoke_engine`` sets them (PD-5)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        for patch in (mock.patch.object(config, "_DEFAULT_HOME", self.tmp / "Real" / "AppHome"),
                      mock.patch.object(config, "_DEFAULT_TRANSCRIPTS", self.tmp / "Real" / "Exports"),
                      mock.patch.object(supervisor, "_V1_HOME", self.tmp / "Real" / "V1Home"),
                      mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(self.tmp / "scratch" / "hf-copy")})):
            patch.start()
            self.addCleanup(patch.stop)
        here = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, here)

    def run_with(self, result, *extra):
        self.client = FakeClient(result)
        commands = types.ModuleType("subprocess")
        commands.__dict__.update(vars(subprocess))
        commands.Popen = lambda *args, **kwargs: mock.Mock(wait=mock.Mock(return_value=0))
        argv = ["--home", str(self.tmp / "scratch" / "home"), "--transcripts", str(self.tmp / "scratch" / "out"),
                "--core", "core", "--timeout", "0.2", *extra]
        out = io.StringIO()
        with mock.patch.object(smoke_engine, "subprocess", commands), \
                mock.patch("escuchito_core.rpc.client.RpcClient.over_process", return_value=self.client), \
                contextlib.redirect_stdout(out):
            code = smoke_engine.main(argv)
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def test_a_relative_fixture_is_handed_to_the_core_as_the_callers_file(self):
        """Row 28: the core runs from ``core/``, so a relative path would name another file."""
        (self.tmp / "in").mkdir()
        (self.tmp / "in" / "sat4.wav").write_bytes(b"")
        self.run_with(None, "--fixture", "in/sat4.wav")
        self.assertEqual(self.client.ingested, [[str(self.tmp / "in" / "sat4.wav")]])

    def test_an_import_that_failed_is_reported_at_once_not_as_a_publish_timeout(self):
        """Row 29: ``done_at`` is set by a failed ingest too; its result says why."""
        code, lines = self.run_with("error: the file is missing", "--fixture", str(self.tmp / "none.wav"))
        self.assertEqual(code, 2)
        self.assertIn("error: the file is missing", lines[-1]["error"])
        self.assertNotIn("timed out", lines[-1]["error"])


if __name__ == "__main__":
    unittest.main()
