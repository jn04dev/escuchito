"""build/smoke_memory.py: NFR-2's evidence holds only what was measured (PKG-4, SAT-2).

The sampler (``build/memory_sampler.py``) lists the tracked processes with ``ps`` and reads
them with one ``footprint`` call. Here both commands are played from a script of steps (a
fake of the two commands, nothing else), so each case is a run the gates described: a
process that dies, a reading that fails and leaves the last report behind, a live process
with no reading. A working or after sample that lacks a live required process, or has a
gap, fails the verdict; a process confirmed to have exited is not a gap.

Where a run may start, and the places it writes, are in ``test_smoke_memory_start``.
"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import time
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
memory_sampler = sys.modules["memory_sampler"]  # build/memory_sampler.py, as smoke_memory imported it
MIB = 1024 * 1024
SHELL, APP, WORKER, SUPERVISOR, WEBKIT, CONVERTER = 990001, 990002, 990003, 990004, 990005, 990006
CORE = "/Apps/Escuchito.app/Contents/Resources/core/escuchito-core"
WEB = ("/System/Library/Frameworks/WebKit.framework/Versions/A/XPCServices/com.apple.WebKit.WebContent.xpc"
       "/Contents/MacOS/com.apple.WebKit.WebContent")
FULL = {SHELL: (1, "/Apps/Escuchito.app/Contents/MacOS/escuchito"), APP: (SHELL, f"{CORE} app"),
        WORKER: (APP, f"{CORE} worker"), SUPERVISOR: (APP, f"{CORE} supervisor"), WEBKIT: (1, WEB)}
VIEW = {"status": "published", "audio": {"state": "kept"}, "summary": {"status": "ready"}, "speakers_status": "ready"}
# A process's start time as ``ps -o lstart`` prints it: five words in the C locale, other
# forms in others (four words in ja_JP). A table row may give its own as a fourth field.
STARTED, STARTED_IN_JA_JP = "Sun Nov 22 23:40:01 2026", "日 11/22 23:40:01 2026"


def without(table, *pids):
    return {pid: row for pid, row in table.items() if pid not in pids}


class Step:
    """One sample: the processes ``ps`` lists, what ``footprint`` reads (``None``: it exits
    66 and writes no report), and the processes ``ps`` lists after the reading. A table or
    readings of ``NO_ANSWER`` is a command that never returns (``unanswered``). ``at`` sets
    the sampler's clock, in seconds, when the step begins (``None``: it stays where it was)."""

    def __init__(self, phase, table=FULL, readings="all", later=None, at=None):
        self.phase, self.table, self.readings, self.at = phase, table, readings, at
        self.later = table if later is None else later


class Clock:
    """The sampler's clock in a played run: it stands still unless a step sets it."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


NO_ANSWER = "no answer"


def unanswered(argv, kwargs):
    """A command that never returns: with a time limit, ``subprocess.run`` gives up after it;
    without one it would hang the sampler, so the fake fails the test instead of hanging."""
    if kwargs.get("timeout") is None:
        raise AssertionError(f"{argv[0]} was run with no time limit, and this one never answers")
    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])


class FakeMac:
    """``ps`` and ``footprint`` as the sampler runs them. Each full process list starts the
    next step and sets the clock and the phase; the step before the last stops the sampler,
    which then takes one last reading, begun after the stop (the last step)."""

    def __init__(self, sampler, steps, clock):
        self.sampler, self.steps, self.clock, self.index = sampler, steps, clock, -1

    def __call__(self, argv, **kwargs):
        name = Path(argv[0]).name
        if name == "ps" and "-p" not in argv:
            self.index += 1
            if self.steps[self.index].at is not None:
                self.clock.now = self.steps[self.index].at
            self.sampler.phase = self.steps[self.index].phase
            if self.index == len(self.steps) - 2:
                self.sampler.stop.set()
            if self.steps[self.index].table == NO_ANSWER:
                unanswered(argv, kwargs)
            return self.ps(argv, self.steps[self.index].table, env=kwargs.get("env"))
        if name == "ps":
            return self.ps(argv, self.steps[self.index].later, argv[argv.index("-p") + 1], kwargs.get("env"))
        if name == "footprint" and self.steps[self.index].readings == NO_ANSWER:
            unanswered(argv, kwargs)
        if name == "footprint":
            return self.footprint(argv, self.steps[self.index])
        raise AssertionError(f"the sampler ran {argv}")

    @staticmethod
    def ps(argv, table, wanted=None, env=None):
        fields = argv[argv.index("-axo" if "-axo" in argv else "-o") + 1].replace("=", "").split(",")
        pids = {int(p) for p in wanted.split(",")} if wanted else set(table)
        lines = []
        for pid in sorted(pids & set(table)):
            ppid, command, *more = table[pid]  # more: the state, then the start time
            start = more[1] if len(more) > 1 else STARTED
            values = {"pid": pid, "ppid": ppid, "stat": more[0] if more else "S", "command": command,
                      "lstart": start if (env or {}).get("LC_ALL") == "C" else STARTED_IN_JA_JP}
            lines.append(" ".join(str(values[f]) for f in fields))
        return subprocess.CompletedProcess(argv, 0 if lines else 1, stdout="\n".join(lines) + "\n", stderr="")

    @staticmethod
    def footprint(argv, step):
        asked = [int(a) for a in argv[argv.index("-j") + 2:]]
        if step.readings is None or not asked:
            return subprocess.CompletedProcess(argv, 66, stdout="", stderr="footprint: Unable to find any processes")
        mib = {pid: 50 for pid in step.table} if step.readings == "all" else step.readings
        report = {"processes": [{"pid": pid, "footprint": mib[pid] * MIB} for pid in asked if pid in mib]}
        Path(argv[argv.index("-j") + 1]).write_text(json.dumps(report))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


class SamplerCase(unittest.TestCase):
    mac = FakeMac  # the fake ``ps`` and ``footprint`` that ``sampled`` plays

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        # macOS's responsibility call, for the fake pids: the shell is responsible for WebKit.
        patch = mock.patch.object(memory_sampler, "RESPONSIBLE", lambda pid: SHELL if pid == WEBKIT else pid)
        patch.start()
        self.addCleanup(patch.stop)

    def sampled(self, *steps, app_mode=True):
        clock = Clock()
        with mock.patch.object(memory_sampler, "time", clock):
            sampler = memory_sampler.Sampler(SHELL if app_mode else APP, set(), app_mode, self.out, 0)
            commands = types.ModuleType("subprocess")
            commands.__dict__.update(vars(subprocess))
            commands.run = self.mac(sampler, list(steps), clock)
            with mock.patch.object(memory_sampler, "subprocess", commands):
                sampler.run()
        self.assertEqual(len(sampler.samples), len(steps), getattr(sampler, "error", None))
        return sampler

    def verdict(self, sampler, app_mode=True, **timing):
        return smoke_memory.verdict(sampler, app_mode=app_mode, speakers=False, kept_audio=True, view=VIEW, **timing)


class CompleteRunTest(SamplerCase):
    def test_a_full_run_passes(self):
        result = self.verdict(self.sampled(Step("idle-before"), Step("working"), Step("after")))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["after"]["total_mib"], 250.0)

    def test_a_core_only_run_needs_no_shell_or_webkit(self):
        core = without(FULL, SHELL, WEBKIT)
        core[APP] = (1, f"{CORE} app")
        sampler = self.sampled(Step("idle-before", core), Step("working", core), Step("after", core), app_mode=False)
        result = self.verdict(sampler, app_mode=False)
        self.assertTrue(result["ok"], result)

    def test_the_result_records_the_settle_and_after_times_and_the_unit(self):
        result = self.verdict(self.sampled(Step("idle-before"), Step("working"), Step("after")), settle=60, after=300)
        self.assertEqual((result["settle_s"], result["after_s"], result["unit"]), (60, 300, "MiB"))


class LostProcessTest(SamplerCase):
    def test_an_empty_after_sample_fails(self):
        result = self.verdict(self.sampled(Step("idle-before"), Step("working"), Step("after", {})))
        self.assertFalse(result["ok"], result)

    def test_a_worker_missing_from_a_working_sample_fails(self):
        result = self.verdict(self.sampled(Step("idle-before"), Step("working", without(FULL, WORKER)),
                                           Step("working"), Step("after")))
        self.assertFalse(result["ok"], result)

    def test_a_shell_missing_from_an_after_sample_fails(self):
        result = self.verdict(self.sampled(Step("idle-before"), Step("working"), Step("after", without(FULL, SHELL))))
        self.assertFalse(result["ok"], result)


class FailedReadingTest(SamplerCase):
    def test_a_footprint_exit_66_with_a_stale_report_fails(self):
        result = self.verdict(self.sampled(Step("idle-before"), Step("working"), Step("after", readings=None)))
        self.assertFalse(result["ok"], result)
        self.assertNotEqual(result["after"]["total_mib"], 250.0, "the last report was read again")

    def test_a_live_process_with_no_reading_fails(self):
        partial = {pid: 50 for pid in FULL if pid != WORKER}
        sampler = self.sampled(Step("idle-before"), Step("working", readings=partial), Step("after"))
        self.assertFalse(self.verdict(sampler)["ok"])
        self.assertEqual(sampler.samples[1].get("unmeasured"), [{"pid": WORKER, "role": "worker", "state": "live"}])

    def test_a_process_confirmed_to_have_exited_is_told_apart_and_passes(self):
        busy = {**FULL, CONVERTER: (WORKER, "/usr/bin/afconvert -f caff in.wav out.caf")}
        zombie = {**FULL, CONVERTER: (WORKER, "(afconvert)", "Z")}
        measured = {pid: 50 for pid in FULL}
        for later in (FULL, zombie):
            with self.subTest(later="gone" if later is FULL else "zombie"):
                sampler = self.sampled(Step("idle-before"), Step("working", busy, measured, later), Step("after"))
                self.assertTrue(self.verdict(sampler)["ok"])
                self.assertEqual(sampler.samples[1].get("unmeasured"),
                                 [{"pid": CONVERTER, "role": "converter", "state": "exited"}])


class UnansweredCommandTest(SamplerCase):
    def test_a_command_that_never_answers_is_a_gap_in_its_sample_not_a_hang(self):
        for command, step in (("footprint", Step("working", readings=NO_ANSWER)), ("ps", Step("working", NO_ANSWER))):
            with self.subTest(command):
                sampler = self.sampled(Step("idle-before"), step, Step("after"))
                self.assertFalse(self.verdict(sampler)["ok"])
                self.assertTrue(sampler.samples[1]["gap"], sampler.samples[1])


class SamplingCoverageTest(SamplerCase):
    """The samples must reach the end of the after period, and the sampler must have ended
    on its own (Q4)."""

    def test_samples_that_stop_before_the_after_deadline_fail(self):
        result = self.verdict(self.sampled(Step("idle-before"), Step("working"), Step("after")), after=300)
        self.assertFalse(result["ok"], result)


class SpacingTest(SamplerCase):
    """SAT-2 reads every 2 seconds: two consecutive working or after samples further apart
    than twice the interval and a second fail the run, and the result names each such gap
    (R3CR-2). The verdict's interval is SAT-2's 2 seconds unless the run gives its own."""

    def test_samples_at_the_interval_pass_and_working_samples_40_s_apart_fail_naming_the_gap(self):
        steady = self.sampled(Step("idle-before", at=0), Step("working", at=2), Step("working", at=4),
                              Step("after", at=6), Step("after", at=11))  # the last one 5 s on, at the limit
        self.assertTrue(self.verdict(steady)["ok"], self.verdict(steady))
        sparse = self.sampled(Step("idle-before", at=0), Step("working", at=10), Step("working", at=50),
                              Step("working", at=90), Step("after", at=92), Step("after"))
        result = self.verdict(sparse)
        self.assertFalse(result["ok"], result)
        self.assertEqual({name for name, held in result["checks"].items() if not held}, {"samples_every_interval"})
        self.assertEqual(result["first_wide_spacings"], [{"from_t": 0.0, "to_t": 10.0, "apart_s": 10.0},
                                                         {"from_t": 10.0, "to_t": 50.0, "apart_s": 40.0},
                                                         {"from_t": 50.0, "to_t": 90.0, "apart_s": 40.0}])


class SteadyMac:
    """``ps`` and ``footprint`` for a sampler run as a thread: every process of ``FULL``
    live and read at 50 MiB, at every call."""

    def __call__(self, argv, **kwargs):
        if Path(argv[0]).name == "ps":
            return FakeMac.ps(argv, FULL, argv[argv.index("-p") + 1] if "-p" in argv else None, kwargs.get("env"))
        return FakeMac.footprint(argv, Step(None))


class StuckMac(SteadyMac):
    """A ``footprint`` that does not return, past any time limit, on its second reading of
    the after period, until ``gate`` is set."""

    def __init__(self):
        self.sampler, self.afters, self.stuck, self.gate = None, 0, False, threading.Event()

    def __call__(self, argv, **kwargs):
        if Path(argv[0]).name == "footprint" and self.sampler.phase == "after":
            self.afters += 1
            if self.afters == 2:
                self.stuck = True
                self.gate.wait(30)
        return super().__call__(argv, **kwargs)


class FullLog:
    """``samples.jsonl`` on a disk that fills after the first after sample: the second one's
    write fails, as the gates' probes made it fail."""

    def __init__(self, handle):
        self.handle, self.afters, self.failed = handle, 0, False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.handle.close()

    def write(self, line):
        if json.loads(line)["phase"] == "after":
            self.afters += 1
            if self.afters == 2:
                self.failed = True
                raise OSError(28, "No space left on device")
        return self.handle.write(line)

    def flush(self):
        self.handle.flush()


class SamplerThreadTest(SamplerCase):
    """The sampler as ``smoke_memory.run`` drives it: a thread, moved through the phases,
    stopped once the after period has passed and joined; a failure of its own fails the
    run (Q4)."""

    def wait_for(self, condition):
        end = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), end, "the sampler did not get there in 30 s")
            time.sleep(0.01)

    def drive(self, commands=None, *, after=0.2, after_ready=None, join=30, release=lambda: None):
        sampler = memory_sampler.Sampler(SHELL, set(), True, self.out, 0.01)
        fake = types.ModuleType("subprocess")
        fake.__dict__.update(vars(subprocess))
        fake.run = commands or SteadyMac()
        fake.run.sampler = sampler
        with mock.patch.object(memory_sampler, "subprocess", fake):
            sampler.start()
            self.wait_for(lambda: sampler.samples)
            sampler.phase = "working"
            self.wait_for(lambda: sampler.samples[-1]["phase"] == "working")
            sampler.phase = "after"
            time.sleep(after)
            self.wait_for(after_ready or (lambda: True))
            sampler.stop.set()
            sampler.join(join)
            result = self.verdict(sampler, after=after)
            release()
            sampler.join(30)
        return result

    def test_a_complete_run_passes(self):
        result = self.drive()
        self.assertTrue(result["ok"], result)

    def test_a_log_write_failure_after_the_first_after_sample_fails_the_run(self):
        real_open, logs = Path.open, []

        def opener(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if path.name == "samples.jsonl":
                logs.append(FullLog(handle))
                return logs[-1]
            return handle
        with mock.patch.object(Path, "open", opener):
            result = self.drive(after_ready=lambda: logs and logs[0].failed)
        self.assertFalse(result["ok"], result)
        self.assertIn("No space left on device", result.get("sampler", ""), result)

    def test_a_sampler_still_running_when_the_verdict_is_read_fails_the_run(self):
        stuck = StuckMac()
        result = self.drive(stuck, after_ready=lambda: stuck.stuck, join=0.1, release=stuck.gate.set)
        self.assertFalse(result["ok"], result)
        self.assertIn("still running", result.get("sampler") or "", result)

    def test_a_stopped_sampler_takes_one_last_reading_at_the_stop(self):
        sampler = memory_sampler.Sampler(SHELL, set(), True, self.out, 3600)  # it never wakes on its own
        fake = types.ModuleType("subprocess")
        fake.__dict__.update(vars(subprocess))
        fake.run = SteadyMac()
        with mock.patch.object(memory_sampler, "subprocess", fake):
            sampler.start()
            self.wait_for(lambda: sampler.samples)
            sampler.phase = "after"
            stopped = round(time.monotonic() - sampler.start_s, 1)
            sampler.stop.set()
            sampler.join(30)
        self.assertEqual([s["phase"] for s in sampler.samples], ["idle-before", "after"])
        self.assertGreaterEqual(sampler.samples[-1]["t"], stopped)


if __name__ == "__main__":
    unittest.main()
