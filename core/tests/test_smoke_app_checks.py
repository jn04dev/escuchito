"""build/smoke_app.py's checks run under ``python -O`` too (deferred L14 row 32).

Python drops every ``assert`` when it optimises (``-O``, ``PYTHONOPTIMIZE``), so a check
written as one would let a broken core print ``"ok": true``. The script is compiled here
as ``-O`` compiles it (``optimize=2``) and run against a stand-in core that is broken
from its first answer (``ping`` says not ok); it must exit 1, not print a pass. The core
and the speech tools are stand-ins: nothing is started or spoken.
"""
import contextlib
import io
import os
import sqlite3
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.rpc.client import RpcClient

SCRIPT = Path(__file__).resolve().parents[2] / "build" / "smoke_app.py"


class BrokenCore:
    """The core's process and its client at once: every answer is well formed, and wrong."""

    returncode = 0

    def __init__(self, env):
        self.home = Path(env["ESCUCHITO_HOME"])

    def call(self, method, params=None, **_kwargs):
        if method == "command" and params["kind"] == "ingest_paths":
            with contextlib.closing(sqlite3.connect(self.home / "escuchito.sqlite3")) as store, store:
                store.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, status TEXT)")
                store.execute("INSERT INTO sessions (status) VALUES ('published')")
        return {"ping": {"ok": False}, "health": {"checks": [{"id": "model", "status": "ok"}]},
                "command": {"command_id": 1}, "command.result": {"done_at": "now"},
                "settings.get": {"transcripts_dir": "elsewhere"},
                "library.recording": {"transcript_path": str(self.home / "missing.md"), "rows": [], "duration_s": 0,
                                      "title": "Smoke Renamed", "deleted": False,
                                      "summary": {"status": "ready", "error": None, "text": ""}}}.get(method, {})

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def close(self):
        pass

    def join(self, timeout=None):
        pass

    terminate = kill = close


def _compiled(optimize):
    module = types.ModuleType(f"smoke_app_optimize_{optimize}")
    module.__file__ = str(SCRIPT)
    exec(compile(SCRIPT.read_text(encoding="utf-8"), str(SCRIPT), "exec", optimize=optimize), module.__dict__)
    return module


class OptimisedChecksTest(unittest.TestCase):
    def run_against_a_broken_core(self, module):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "smoke"

        def run(argv, *args, **kwargs):  # say -o <file> and afconvert ... <file>: the audio file appears
            Path(argv[argv.index("-o") + 1] if "-o" in argv else argv[-1]).write_bytes(b"synthetic")
            return subprocess.CompletedProcess(argv, 0)
        fake = types.ModuleType("subprocess")
        fake.__dict__.update(vars(subprocess))
        fake.run, fake.Popen = run, lambda argv, *args, **kwargs: BrokenCore(kwargs["env"])
        with mock.patch.object(module, "subprocess", fake), \
                mock.patch.object(module.tempfile, "mkdtemp", lambda **kwargs: (root.mkdir(), str(root))[1]), \
                mock.patch.object(RpcClient, "over_process", staticmethod(lambda proc: proc)), \
                mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(Path(tmp.name) / "hf")}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = module.main([])
        return code, out.getvalue()

    def test_a_broken_core_fails_with_asserts_compiled_away(self):
        code, out = self.run_against_a_broken_core(_compiled(optimize=2))
        self.assertEqual(code, 1, out)
        self.assertNotIn('"ok": true', out)

    def test_a_broken_core_fails_as_written(self):
        code, out = self.run_against_a_broken_core(_compiled(optimize=0))
        self.assertEqual(code, 1, out)
        self.assertNotIn('"ok": true', out)


if __name__ == "__main__":
    unittest.main()
