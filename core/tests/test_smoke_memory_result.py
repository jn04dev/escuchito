"""build/smoke_memory.py: what ``result.json`` records of the run (R3CR-2, deferred row 20).

A pilot must not read like SAT-2: the result names the seconds between samples the run
asked for (``--interval``), the spacing the verdict held its samples to, and the
fixture's length, read from the WAV. The run is played to its end with a stand-in core
(started through a fake ``Popen``, never run) that answers the client's calls and
publishes the recording in its store; ``ps`` and ``footprint`` are ``test_smoke_memory``'s
steady fakes, and the guard's defaults are injected as in ``test_smoke_memory_start``.
"""
import contextlib
import io
import json
import sqlite3
import subprocess
import sys
import types
import unittest
import wave
from unittest import mock

from escuchito_core.rpc.client import RpcClient
from tests.test_smoke_memory import APP, VIEW, SteadyMac
from tests.test_smoke_memory_start import StartCase, smoke_memory

memory_sampler = sys.modules["memory_sampler"]  # build/memory_sampler.py, as smoke_memory imported it


class StandInCore:
    """The core's ``app`` role, both as the process the run starts and as the client's other
    end: its ``command`` publishes the recording in the home's store, as the core would."""

    pid = APP

    def __init__(self, home):
        self.home = home

    def call(self, method, params=None, timeout=None):
        if method == "command":
            with contextlib.closing(sqlite3.connect(self.home / "escuchito.sqlite3")) as store, store:
                store.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, status TEXT)")
                store.execute("INSERT INTO sessions (status) VALUES ('published')")
        answers = {"ping": "pong", "health": {"checks": [{"id": "model", "status": "ok"}]}, "library.recording": VIEW}
        return answers.get(method, {})

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def close(self):
        pass


class RecordedRunTest(StartCase):
    def test_the_result_records_the_interval_the_spacing_limit_and_the_fixtures_length(self):
        fixture, out = self.tmp / "f.wav", self.tmp / "scratch" / "evidence"
        with wave.open(str(fixture), "wb") as audio:
            audio.setnchannels(1), audio.setsampwidth(2), audio.setframerate(16000)
            audio.writeframes(b"\0\0" * 48000)  # 3 seconds
        core = StandInCore(self.home)
        commands = types.ModuleType("subprocess")
        commands.__dict__.update(vars(subprocess))
        commands.Popen, commands.run = (lambda argv, **kwargs: core), SteadyMac()
        argv = ["--core", str(self.core), "--home", str(self.home), "--transcripts", str(self.transcripts),
                "--fixture", str(fixture), "--out", str(out), "--settle", "0", "--after", "0", "--interval", "1.5"]
        with mock.patch.object(smoke_memory, "subprocess", commands), \
                mock.patch.object(memory_sampler, "subprocess", commands), \
                mock.patch.object(RpcClient, "over_process", staticmethod(lambda proc: proc)), \
                contextlib.redirect_stdout(io.StringIO()):
            smoke_memory.main(argv)
        result = json.loads((out / "result.json").read_text())
        self.assertEqual({key: result.get(key) for key in ("interval_s", "spacing_limit_s", "fixture_s")},
                         {"interval_s": 1.5, "spacing_limit_s": 4.0, "fixture_s": 3.0}, result)


if __name__ == "__main__":
    unittest.main()
