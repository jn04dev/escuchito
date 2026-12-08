"""The speaker runtime runs only inside a claimed job (SPK-1, ENG-12; ruling R34-2).

Before its claim the step learns only whether ``sherpa_onnx`` is there, without running
it; the import, which loads the native runtime, runs in ``SpeakerModels.load`` inside the
claimed job. So an import that ends the process is a crash in the job, counted by the next
start's reclaim like any other: the first requeues the recording with one attempt, the
second fails it, and no worker repeats it on every start (``GATE - polish-speakers - r1 -
thermo`` TH-1). An ordinary exception from the import is the install's fault, as row 5 of
``DEFERRED - speakers-engine`` asks: the recording goes back to the queue uncounted, and
the queue waits, logged once, for the rest of the worker's life, with no claim, write or
log line on later passes (ruling R34-3, RG1-1); a runtime that is not installed and one
that raises are each logged once (RG1-3).
"""
import importlib.abc
import importlib.util
import logging
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import reconciler
from escuchito_core.library import change_mark
from escuchito_core.speakers import diarize, job, store

from tests._speakers_fakes import SpeakerJobTestCase, context
from tests.test_crash_counts import start_worker
from tests.test_speakers_models import fake_sherpa

EXIT = 70   # the code the stand-in runtime ends its process with
CHILD = "from tests.test_speakers_runtime_in_job import crash_start; crash_start()"
MODEL_FILES = (Path("segmentation.onnx"), Path("voiceprint.onnx"))


class Runtime(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """A stand-in ``sherpa_onnx``: found as a real package is, without running anything;
    ``on_exec(module)`` runs only when it is imported, where the native runtime loads."""

    def __init__(self, on_exec):
        self.on_exec = on_exec

    def find_spec(self, name, path=None, target=None):
        return importlib.util.spec_from_loader(name, self) if name == "sherpa_onnx" else None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        self.on_exec(module)


def crash_start():
    """The child: one start of the real ``worker`` role (``test_crash_counts``), the speaker
    models installed, its ``sherpa_onnx`` ending the process as it is imported."""
    from escuchito_core import asr, worker
    from tests.test_crash_counts import Engine
    sys.modules.pop("sherpa_onnx", None)
    sys.meta_path.insert(0, Runtime(lambda module: os._exit(EXIT)))
    diarize.SpeakerModels._resolve = staticmethod(lambda paths: MODEL_FILES)
    asr.worker_backend = lambda settings, paths: Engine()
    tick = worker.WorkerCoordinator.tick

    def one_tick(self):
        try:
            return tick(self)
        finally:
            self._stop.set()

    worker.WorkerCoordinator.tick = one_tick
    worker.run_worker([])


class ImportEndsTheProcessTests(SpeakerJobTestCase):
    def test_each_start_counts_the_last_one_and_the_second_count_fails_the_recording(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        seen = []
        for _ in range(3):
            done = start_worker(self.paths, child=CHILD)
            seen.append((done.returncode, *self.store.status(sid)))
        # The import ends each of the first two starts inside the claimed job; the next
        # start's reclaim counts it, and fails the recording at the second count, so the
        # third start runs to its end.
        self.assertEqual(seen, [(EXIT, "running", 0), (EXIT, "running", 1), (0, "failed", 2)],
                         done.stderr[-2000:])


class InJobTestCase(SpeakerJobTestCase):
    """The real ``SpeakerModels`` (its files found), its runtime the stand-in above; ``events``
    records each claim and each import in order."""

    def setUp(self):
        super().setUp()
        holder = diarize.SpeakerModels()
        self.addCleanup(holder.release)
        self.enterContext(mock.patch.object(job, "MODELS", holder))
        self.enterContext(mock.patch.object(diarize.SpeakerModels, "_resolve", return_value=MODEL_FILES))
        self.enterContext(mock.patch.dict(sys.modules))
        sys.modules.pop("sherpa_onnx", None)
        self.runtime = Runtime(self.on_exec)
        self.enterContext(mock.patch.object(sys, "meta_path", [self.runtime, *sys.meta_path]))
        self.events = []
        claim = store.claim

        def claimed(conn, session_id):
            self.events.append("claim")
            return claim(conn, session_id)
        self.enterContext(mock.patch.object(store, "claim", side_effect=claimed))
        self.import_fails = 0

    def on_exec(self, module):
        self.events.append("import")
        if self.import_fails:
            self.import_fails -= 1
            raise ImportError("synthetic: the runtime's library did not load")
        module.__dict__.update({k: v for k, v in vars(fake_sherpa()).items() if not k.startswith("__")})


class ImportOrderTests(InJobTestCase):
    def test_the_runtime_is_imported_only_after_the_claim(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual(self.events, ["claim", "import"])


class ImportRaisesTests(InJobTestCase):
    def test_after_one_import_that_raises_the_queue_waits_without_a_claim_or_a_write(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.import_fails = 3
        done, statuses, marks, ends = [], [], [], []
        with self.assertLogs("escuchito_core", "INFO") as logs:
            for _ in range(3):   # three real reconciler passes, as the worker runs them
                done.append(reconciler.tick(context(self.conn, self.paths)))
                statuses.append(self.store.status(sid))
                marks.append(change_mark.current(self.conn))
                ends.append(len(logs.records))
        self.maxDiff = None
        self.assertEqual({
            "events": self.events,
            "statuses": statuses,
            "marks moved after pass 1": [m != marks[0] for m in marks[1:]],
            "done after pass 1": done[1:],
            "lines after pass 1": [r.getMessage() for r in logs.records[ends[0]:]],
        }, {
            "events": ["claim", "import"],   # tried once, inside the claimed job
            "statuses": [("pending", 0)] * 3,   # requeued uncounted
            "marks moved after pass 1": [False, False],   # no write after the first pass
            "done after pass 1": [dict.fromkeys(done[0], 0)] * 2,   # no work reported
            "lines after pass 1": [],   # so no reconciler INFO line
        })
        warnings = [(r.levelname, r.exc_info and r.exc_info[0], "does not import" in r.getMessage())
                    for r in logs.records if r.levelno >= logging.WARNING]
        self.assertEqual(warnings, [("WARNING", ImportError, True)])   # once, with its traceback


class OneWarningPerFaultTests(InJobTestCase):
    def test_not_installed_then_an_import_that_raises_are_each_logged_once(self):
        self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.import_fails = 1
        with self.assertLogs("escuchito_core.speakers", "WARNING") as logs:
            with mock.patch.dict(sys.modules, {"sherpa_onnx": None}):   # not installed
                self.step()
                self.step()
            self.step()   # found now, and its import raises
            self.step()
        said = [(r.getMessage(), r.exc_info is not None) for r in logs.records]
        self.assertEqual(len(said), 2, said)
        self.assertIn("is not installed", said[0][0])
        self.assertIn("does not import", said[1][0])
        self.assertEqual([has_traceback for _, has_traceback in said], [False, True])
        self.assertEqual(self.events, ["claim", "import"])


if __name__ == "__main__":
    unittest.main()
