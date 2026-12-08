"""Deterministic FR-29 benchmark and calibration scoring tests."""
import functools
import importlib.util
import json
import multiprocessing
import os
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from escuchito_core.asr._probe_process import (
    MAX_ABANDONED_LAUNCHES,
    ProbeWorkerError,
    _ProcessProbeRunner,
    _worker_exit_is_ram_failure,
)
from escuchito_core.asr.backend import ASRBackend, TranscriptionResult
from escuchito_core.asr.benchmark import (
    BELOW_FLOOR_CONSENT_OPTIONS,
    PIPELINED_MARGINAL_COPY_KEY,
    RAM_FAILURE_CONSENT_OPTIONS,
    BenchmarkBand,
    BenchmarkCandidate,
    BenchmarkHarness,
    BenchmarkState,
    ProbeFailure,
    ProbeWatchdogTimeout,
    classify_realtime,
)

ROOT = Path(__file__).resolve().parents[2]
SCORE_PATH = ROOT / "build" / "calibration" / "score.py"


def _load_score_module():
    spec = importlib.util.spec_from_file_location("calibration_score", SCORE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load calibration scoring module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


score = _load_score_module()


class ManualClock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class TimedBackend(ASRBackend):
    def __init__(
        self,
        name,
        clock,
        elapsed_seconds,
        calls,
        *,
        ram_failure=False,
    ):
        self.name = name
        self.clock = clock
        self.elapsed_seconds = elapsed_seconds
        self.calls = calls
        self.ram_failure = ram_failure

    def load(self):
        self.calls.append(("load", self.name))
        if self.ram_failure:
            raise MemoryError("synthetic RAM pressure")

    def transcribe(self, wav_path):
        self.calls.append(("transcribe", self.name, str(wav_path)))
        self.clock.advance(self.elapsed_seconds)
        return TranscriptionResult(text="stub", language="es")


def _candidate(key, factor, duration, clock, calls, *, ram_failure=False):
    elapsed = duration / factor if factor else duration * 10
    return BenchmarkCandidate(
        key,
        functools.partial(
            TimedBackend,
            key,
            clock,
            elapsed,
            calls,
            ram_failure=ram_failure,
        ),
    )


def _run_probe_inline(
    candidate,
    wav_path,
    samples,
    clock,
    stage_timeout_seconds,
):
    """Test seam that keeps fake clocks and call logs in this process."""

    del stage_timeout_seconds
    backend = candidate.backend_factory()
    if not isinstance(backend, ASRBackend):
        raise TypeError("candidate factory must return an ASRBackend")
    backend.load()

    elapsed = 0.0
    for _ in range(samples):
        started_at = clock()
        backend.transcribe(wav_path)
        sample_elapsed = clock() - started_at
        if sample_elapsed < 0:
            raise ValueError("monotonic clock moved backwards")
        elapsed += sample_elapsed
    return elapsed


def _run_probe_timeout(
    candidate,
    wav_path,
    samples,
    clock,
    stage_timeout_seconds,
):
    del candidate, wav_path, samples, clock, stage_timeout_seconds
    raise ProbeWatchdogTimeout("runner-owned timeout")


def _process_is_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class WedgedProcessBackend(ASRBackend):
    name = "wedged-process"

    def __init__(self, pid_path):
        self.pid_path = pid_path

    def load(self):
        return None

    def transcribe(self, wav_path):
        Path(self.pid_path).write_text(str(os.getpid()), encoding="utf-8")
        while True:
            time.sleep(60.0)


class DelayedMemoryErrorBackend(ASRBackend):
    name = "delayed-memory-error"

    def load(self):
        return None

    def transcribe(self, wav_path):
        time.sleep(0.02)
        raise MemoryError("synthetic child-process RAM pressure")


class OSKilledBackend(ASRBackend):
    name = "os-killed"

    def load(self):
        return None

    def transcribe(self, wav_path):
        os.kill(os.getpid(), 9)


class SerializedValueErrorBackend(ASRBackend):
    name = "serialized-value-error"

    def load(self):
        return None

    def transcribe(self, wav_path):
        raise ValueError("synthetic child-process backend failure")


class ImmediateBackend(ASRBackend):
    name = "immediate"

    def load(self):
        return None

    def transcribe(self, wav_path):
        return TranscriptionResult(text="stub", language="es")


class DelayedConstructionBackend(ImmediateBackend):
    def __init__(self, delay_seconds):
        time.sleep(delay_seconds)


class SinglePickleFactory:
    """Factory that fails if process launch serializes it a second time."""

    def __init__(self, marker_path):
        self.marker_path = marker_path

    def __call__(self):
        return ImmediateBackend()

    def __reduce__(self):
        marker = Path(self.marker_path)
        if marker.exists():
            raise RuntimeError("backend factory was serialized more than once")
        marker.write_text("validated", encoding="utf-8")
        return (type(self), (self.marker_path,))


def _hang_during_construction(pid_path):
    Path(pid_path).write_text(str(os.getpid()), encoding="utf-8")
    while True:
        time.sleep(60.0)


def _mark_candidate_started(marker_path):
    Path(marker_path).write_text("started", encoding="utf-8")
    return DelayedMemoryErrorBackend()


def _mark_immediate_candidate_started(marker_path):
    Path(marker_path).write_text("started", encoding="utf-8")
    return ImmediateBackend()


class _DelayedSpawnProcessStart:
    """Own a bounded, process-wide patch of the spawn ``start`` method."""

    def __init__(self, delay_seconds, *, start_error=None):
        self.delay_seconds = delay_seconds
        self.start_error = start_error
        self.finished = threading.Event()
        self._process_type = multiprocessing.get_context("spawn").Process
        self._original_start = self._process_type.start
        self._patcher = mock.patch.object(
            self._process_type,
            "start",
            autospec=True,
            side_effect=self._delayed_start,
        )

    def __enter__(self):
        self._patcher.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        del exc_type, exc_value, traceback
        self._patcher.stop()
        if not self.finished.wait(2.0):
            raise AssertionError("delayed Process.start did not finish")

    def _delayed_start(self, process):
        try:
            time.sleep(self.delay_seconds)
            if self.start_error is not None:
                raise self.start_error
            return self._original_start(process)
        finally:
            self.finished.set()


def _send_partial_message(connection):
    """Make ``poll`` readable without completing one framed message."""

    try:
        os.write(connection.fileno(), struct.pack("!i", 1024) + b"x")
        while True:
            time.sleep(60.0)
    finally:
        connection.close()


def _exit_on_terminate(signum, frame):
    del signum, frame
    raise SystemExit


def _reclaim_test_process(
    process,
    *,
    graceful_timeout_seconds,
    reclaim_timeout_seconds,
    terminate_first,
):
    """Bound a test child exit and its terminate/kill escalation."""

    if terminate_first and process.is_alive():
        process.terminate()
    process.join(graceful_timeout_seconds)
    exited_before_escalation = not process.is_alive()
    if process.is_alive():
        process.terminate()
        process.join(reclaim_timeout_seconds)
    if process.is_alive():
        process.kill()
        process.join(reclaim_timeout_seconds)
    if process.is_alive():
        raise AssertionError(f"test process {process.name!r} could not be reclaimed")
    return exited_before_escalation


def _exercise_partial_message_read(result_connection, timeout_seconds):
    """Run the vulnerable blocking read behind a bounded test supervisor."""

    signal.signal(signal.SIGTERM, _exit_on_terminate)
    context = multiprocessing.get_context("spawn")
    parent_connection, child_connection = context.Pipe(duplex=False)
    worker = context.Process(
        target=_send_partial_message,
        args=(child_connection,),
        name="partial-probe-message",
    )
    worker.start()
    child_connection.close()
    try:
        try:
            _ProcessProbeRunner._receive_stage(
                connection=parent_connection,
                worker=worker,
                candidate_key="partial-message",
                stage="construction",
                deadline=time.monotonic() + timeout_seconds,
                timeout_seconds=timeout_seconds,
            )
        except ProbeWatchdogTimeout:
            result_connection.send(("timeout", None))
        except ProbeWorkerError as error:
            result_connection.send(("worker_error", error.ram_failure))
        except BaseException as error:
            result_connection.send(("unexpected", type(error).__name__))
        else:
            result_connection.send(("returned", None))
    finally:
        _reclaim_test_process(
            worker,
            graceful_timeout_seconds=0.5,
            reclaim_timeout_seconds=0.5,
            terminate_first=True,
        )
        parent_connection.close()
        result_connection.close()


class RealtimeBandTest(unittest.TestCase):
    def test_boundaries_are_inclusive_at_the_faster_band(self):
        self.assertIs(classify_realtime(1.3), BenchmarkBand.SUSTAINABLE)
        self.assertIs(classify_realtime(1.299), BenchmarkBand.MARGINAL)
        self.assertIs(classify_realtime(1.0), BenchmarkBand.MARGINAL)
        self.assertIs(
            classify_realtime(0.999), BenchmarkBand.PIPELINED_MARGINAL
        )
        self.assertIs(classify_realtime(0.5), BenchmarkBand.PIPELINED_MARGINAL)
        self.assertIs(classify_realtime(0.499), BenchmarkBand.BELOW_FLOOR)


class BenchmarkHarnessTest(unittest.TestCase):
    duration = 10.0

    def setUp(self):
        self.clock = ManualClock()
        self.calls = []

    def harness(self, factors, *, fingerprint_provider=lambda: "hardware-a"):
        candidates = [
            _candidate(key, factor, self.duration, self.clock, self.calls)
            for key, factor in factors
        ]
        return BenchmarkHarness(
            candidates,
            clock=self.clock,
            fingerprint_provider=fingerprint_provider,
            probe_runner=_run_probe_inline,
        )

    def test_top_down_chain_picks_first_candidate_to_clear_gate(self):
        harness = self.harness(
            [("best", 1.1), ("balanced", 1.3), ("floor", 2.0)]
        )
        result = harness.run("calibration.wav", audio_seconds=self.duration)

        self.assertIs(result.state, BenchmarkState.SELECTED)
        self.assertIs(result.band, BenchmarkBand.SUSTAINABLE)
        self.assertEqual(result.candidate_key, "balanced")
        self.assertTrue(result.auto_selected)
        self.assertEqual(
            [attempt.candidate_key for attempt in result.attempts],
            ["best", "balanced"],
        )
        self.assertNotIn(("load", "floor"), self.calls)

    def test_marginal_result_prefers_highest_quality_marginal_candidate(self):
        harness = self.harness([("best", 1.2), ("floor", 0.8)])
        result = harness.run("calibration.wav", audio_seconds=self.duration)

        self.assertIs(result.state, BenchmarkState.MARGINAL)
        self.assertIs(result.band, BenchmarkBand.MARGINAL)
        self.assertEqual(result.candidate_key, "best")
        self.assertFalse(result.auto_selected)
        self.assertIsNone(result.message_key)

    def test_pipelined_marginal_result_exposes_copy_key_not_literal(self):
        harness = self.harness([("best", 0.8), ("floor", 0.6)])
        result = harness.run("calibration.wav", audio_seconds=self.duration)

        self.assertIs(result.state, BenchmarkState.PIPELINED_MARGINAL)
        self.assertIs(result.band, BenchmarkBand.PIPELINED_MARGINAL)
        self.assertEqual(result.candidate_key, "best")
        self.assertEqual(result.message_key, PIPELINED_MARGINAL_COPY_KEY)

    def test_below_floor_stops_silent_degradation_for_consent(self):
        harness = self.harness([("best", 0.49), ("smaller", 2.0)])
        result = harness.run("calibration.wav", audio_seconds=self.duration)

        self.assertIs(result.state, BenchmarkState.CONSENT_REQUIRED)
        self.assertIs(result.band, BenchmarkBand.BELOW_FLOOR)
        self.assertTrue(result.needs_consent)
        self.assertEqual(result.consent_options, BELOW_FLOOR_CONSENT_OPTIONS)
        self.assertEqual(len(set(result.consent_options)), 3)
        self.assertNotIn(("load", "smaller"), self.calls)

    def test_ram_failure_has_three_option_consent_state(self):
        candidate = _candidate(
            "best",
            2.0,
            self.duration,
            self.clock,
            self.calls,
            ram_failure=True,
        )
        harness = BenchmarkHarness(
            [candidate],
            clock=self.clock,
            fingerprint_provider=lambda: "hardware-a",
            probe_runner=_run_probe_inline,
        )
        result = harness.run("calibration.wav", audio_seconds=self.duration)

        self.assertIs(result.state, BenchmarkState.CONSENT_REQUIRED)
        self.assertIs(result.failure, ProbeFailure.RAM)
        self.assertIs(result.attempts[0].failure, ProbeFailure.RAM)
        self.assertEqual(result.consent_options, RAM_FAILURE_CONSENT_OPTIONS)
        self.assertEqual(len(set(result.consent_options)), 3)

    def test_multiple_samples_use_sustained_aggregate_timing(self):
        candidate = _candidate(
            "only", 1.5, self.duration, self.clock, self.calls
        )
        harness = BenchmarkHarness(
            [candidate],
            samples=3,
            clock=self.clock,
            fingerprint_provider=lambda: "hardware-a",
            probe_runner=_run_probe_inline,
        )
        result = harness.run("calibration.wav", audio_seconds=self.duration)

        attempt = result.attempts[0]
        self.assertAlmostEqual(attempt.audio_seconds, 30.0)
        self.assertAlmostEqual(attempt.elapsed_seconds, 20.0)
        self.assertAlmostEqual(attempt.realtime_factor, 1.5)
        transcribes = [call for call in self.calls if call[0] == "transcribe"]
        self.assertEqual(len(transcribes), 3)

    def test_first_run_caches_but_fingerprint_change_retriggers(self):
        fingerprint = {"value": "hardware-a"}
        harness = self.harness(
            [("only", 1.5)],
            fingerprint_provider=lambda: fingerprint["value"],
        )

        first = harness.run_if_needed(
            "calibration.wav", audio_seconds=self.duration
        )
        cached = harness.run_if_needed(
            "calibration.wav", first, audio_seconds=self.duration
        )
        self.assertIs(cached, first)
        self.assertEqual(
            len([call for call in self.calls if call[0] == "transcribe"]), 1
        )

        fingerprint["value"] = "hardware-b"
        reprobed = harness.run_if_needed(
            "calibration.wav", cached, audio_seconds=self.duration
        )
        self.assertIsNot(reprobed, cached)
        self.assertEqual(reprobed.hardware_fingerprint, "hardware-b")
        self.assertEqual(
            len([call for call in self.calls if call[0] == "transcribe"]), 2
        )


class ProcessProbeRunnerTest(unittest.TestCase):
    def test_worker_kill_exit_codes_are_ram_failures(self):
        for exitcode in (-9, -6, 137, 134):
            with self.subTest(exitcode=exitcode):
                self.assertTrue(
                    _worker_exit_is_ram_failure(
                        exitcode,
                        construction_succeeded=False,
                    )
                )
        self.assertFalse(
            _worker_exit_is_ram_failure(
                1,
                construction_succeeded=False,
            )
        )

    def test_stage_and_reclaim_bounds_are_independently_validated(self):
        candidate = BenchmarkCandidate(
            key="production",
            backend_factory=ImmediateBackend,
        )

        with self.assertRaisesRegex(ValueError, "stage timeout"):
            BenchmarkHarness([candidate], stage_timeout_seconds=0.0)
        with self.assertRaisesRegex(ValueError, "reclaim timeout"):
            BenchmarkHarness([candidate], reclaim_timeout_seconds=0.0)

    def test_injected_runner_owns_the_timeout_signal(self):
        harness = BenchmarkHarness(
            [
                BenchmarkCandidate(
                    key="production",
                    backend_factory=ImmediateBackend,
                )
            ],
            fingerprint_provider=lambda: "hardware-a",
            probe_runner=_run_probe_timeout,
        )

        with self.assertRaisesRegex(ProbeWatchdogTimeout, "runner-owned"):
            harness.run("calibration.wav", audio_seconds=10.0)

    def test_wedged_worker_is_terminated_before_next_candidate_can_start(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            pid_path = Path(temp_dir) / "worker.pid"
            next_started_path = Path(temp_dir) / "next-started"
            harness = BenchmarkHarness(
                [
                    BenchmarkCandidate(
                        key="wedged",
                        backend_factory=functools.partial(
                            WedgedProcessBackend, str(pid_path)
                        ),
                    ),
                    BenchmarkCandidate(
                        key="next",
                        backend_factory=functools.partial(
                            _mark_candidate_started, str(next_started_path)
                        ),
                    ),
                ],
                fingerprint_provider=lambda: "hardware-a",
                stage_timeout_seconds=0.5,
                reclaim_timeout_seconds=0.2,
            )

            with self.assertRaises(ProbeWatchdogTimeout):
                harness.run("calibration.wav", audio_seconds=10.0)

            worker_pid = int(pid_path.read_text(encoding="utf-8"))
            self.assertFalse(_process_is_alive(worker_pid))
            self.assertFalse(next_started_path.exists())

    def test_backend_construction_is_bounded_and_worker_is_terminated(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            pid_path = Path(temp_dir) / "constructor.pid"
            harness = BenchmarkHarness(
                [
                    BenchmarkCandidate(
                        key="wedged-constructor",
                        backend_factory=functools.partial(
                            _hang_during_construction, str(pid_path)
                        ),
                    )
                ],
                fingerprint_provider=lambda: "hardware-a",
                stage_timeout_seconds=0.5,
                reclaim_timeout_seconds=0.2,
            )

            with self.assertRaises(ProbeWatchdogTimeout):
                harness.run("calibration.wav", audio_seconds=10.0)

            worker_pid = int(pid_path.read_text(encoding="utf-8"))
            self.assertFalse(_process_is_alive(worker_pid))

    def test_candidate_rejects_non_pickleable_factory_with_clear_constraint(self):
        with self.assertRaisesRegex(
            TypeError,
            "candidate 'local'.*backend_factory must be pickleable.*isolated",
        ):
            BenchmarkCandidate(
                key="local",
                backend_factory=lambda: ImmediateBackend(),
            )

    def test_hung_process_launches_are_counted_and_eventually_refused(self):
        # PRE-EXISTING DEFECT (Wave-4 carry-forward item 5). Launcher cleanup is
        # delegated to the launch thread and only runs once Process.start() RETURNS. If
        # it hangs permanently the daemon thread, Process, target payload and pipe state
        # are retained forever, and repeated benchmark retries accumulate one such
        # boundary each -- unbounded, uncounted, and invisible.
        #
        # SCOPE: this pins the accumulation being bounded and surfaced. It does NOT test
        # reclaiming a hung launcher, which the parent cannot do from a thread parked in
        # the platform's spawn path; that needs the supervisor-process redesign still
        # tracked in the PIC. A fake worker models the hang directly, since the point is
        # the runner's accounting, not the OS.
        gate = threading.Event()
        started = []

        class _HangingWorker:
            def __init__(self, name):
                self.name = name
                self.pid = None

            def start(self):
                started.append(self.name)
                gate.wait()  # models a Process.start() that never returns

            def is_alive(self):
                return False

            def close(self):
                pass

        runner = _ProcessProbeRunner(reclaim_timeout_seconds=0.05)
        try:
            for i in range(MAX_ABANDONED_LAUNCHES):
                with self.assertRaisesRegex(ProbeWatchdogTimeout, "launch"):
                    runner._start_worker(_HangingWorker(f"w{i}"), f"cand-{i}", 0.02)

            # every hung boundary is retained and counted, not silently dropped
            self.assertEqual(runner.abandoned_launch_count(), MAX_ABANDONED_LAUNCHES)
            self.assertEqual(len(started), MAX_ABANDONED_LAUNCHES)

            # and the next probe is REFUSED rather than adding to the pile
            with self.assertRaisesRegex(ProbeWatchdogTimeout, "wedged"):
                runner._start_worker(_HangingWorker("over"), "cand-over", 0.02)
            self.assertEqual(len(started), MAX_ABANDONED_LAUNCHES)  # never spawned
        finally:
            gate.set()

        # a launch that eventually returns is reaped, so the cap is not a one-way latch
        deadline = time.monotonic() + 2.0
        while runner.abandoned_launch_count() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(runner.abandoned_launch_count(), 0)

    def test_process_launch_has_its_own_real_time_bound(self):
        harness = BenchmarkHarness(
            [BenchmarkCandidate(key="production", backend_factory=ImmediateBackend)],
            fingerprint_provider=lambda: "hardware-a",
            stage_timeout_seconds=0.1,
            reclaim_timeout_seconds=0.2,
        )

        started_at = time.monotonic()
        with _DelayedSpawnProcessStart(0.5) as delayed_start:
            with self.assertRaisesRegex(ProbeWatchdogTimeout, "launch"):
                harness.run("calibration.wav", audio_seconds=10.0)
            elapsed = time.monotonic() - started_at
            self.assertLess(elapsed, 0.35)
        self.assertTrue(delayed_start.finished.is_set())

    def test_process_launch_failure_after_deadline_is_not_a_timeout(self):
        harness = BenchmarkHarness(
            [BenchmarkCandidate(key="production", backend_factory=ImmediateBackend)],
            fingerprint_provider=lambda: "hardware-a",
            stage_timeout_seconds=0.05,
            reclaim_timeout_seconds=0.2,
        )

        launch_error = RuntimeError("synthetic delayed launch failure")
        with _DelayedSpawnProcessStart(0.1, start_error=launch_error):
            with self.assertRaisesRegex(
                RuntimeError,
                "synthetic delayed launch failure",
            ):
                harness.run("calibration.wav", audio_seconds=10.0)

    def test_construction_gets_a_fresh_budget_after_process_launch(self):
        harness = BenchmarkHarness(
            [
                BenchmarkCandidate(
                    key="delayed-construction",
                    backend_factory=functools.partial(
                        DelayedConstructionBackend,
                        0.25,
                    ),
                )
            ],
            fingerprint_provider=lambda: "hardware-a",
            stage_timeout_seconds=0.4,
            reclaim_timeout_seconds=0.2,
        )

        with _DelayedSpawnProcessStart(0.25) as delayed_start:
            result = harness.run("calibration.wav", audio_seconds=10.0)

        self.assertTrue(delayed_start.finished.is_set())
        self.assertIs(result.state, BenchmarkState.SELECTED)

    def test_partial_worker_message_cannot_block_parent_past_deadline(self):
        context = multiprocessing.get_context("spawn")
        result_connection, child_connection = context.Pipe(duplex=False)
        supervisor = context.Process(
            target=_exercise_partial_message_read,
            args=(child_connection, 0.2),
            name="partial-message-supervisor",
        )
        supervisor.start()
        child_connection.close()
        try:
            completed_before_escalation = _reclaim_test_process(
                supervisor,
                graceful_timeout_seconds=1.5,
                reclaim_timeout_seconds=0.5,
                terminate_first=False,
            )
            if not completed_before_escalation:
                self.fail("parent recv remained blocked after the stage deadline")
            self.assertEqual(supervisor.exitcode, 0)
            self.assertTrue(result_connection.poll(0.2))
            self.assertEqual(result_connection.recv(), ("timeout", None))
        finally:
            if supervisor.is_alive():
                _reclaim_test_process(
                    supervisor,
                    graceful_timeout_seconds=0.5,
                    reclaim_timeout_seconds=0.5,
                    terminate_first=True,
                )
            result_connection.close()

    def test_default_runner_uses_validated_factory_without_repickling_at_launch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            marker_path = Path(temp_dir) / "factory-validation"
            candidate = BenchmarkCandidate(
                key="production",
                backend_factory=SinglePickleFactory(str(marker_path)),
            )
            self.assertEqual(marker_path.read_text(encoding="utf-8"), "validated")
            harness = BenchmarkHarness(
                [candidate],
                fingerprint_provider=lambda: "hardware-a",
                stage_timeout_seconds=1.0,
                reclaim_timeout_seconds=0.2,
            )

            result = harness.run("calibration.wav", audio_seconds=10.0)

            self.assertIs(result.state, BenchmarkState.SELECTED)
            self.assertEqual(result.candidate_key, "production")

    def test_default_runner_handles_production_candidate_construction_path(self):
        harness = BenchmarkHarness(
            [
                BenchmarkCandidate(
                    key="production",
                    backend_factory=ImmediateBackend,
                )
            ],
            fingerprint_provider=lambda: "hardware-a",
            stage_timeout_seconds=1.0,
            reclaim_timeout_seconds=0.2,
        )

        result = harness.run("calibration.wav", audio_seconds=10.0)

        self.assertIs(result.state, BenchmarkState.SELECTED)
        self.assertEqual(result.candidate_key, "production")

    def test_serialized_memory_error_still_reaches_ram_band(self):
        harness = BenchmarkHarness(
            [
                BenchmarkCandidate(
                    key="memory-error",
                    backend_factory=DelayedMemoryErrorBackend,
                )
            ],
            fingerprint_provider=lambda: "hardware-a",
            stage_timeout_seconds=1.0,
            reclaim_timeout_seconds=0.2,
        )

        result = harness.run("calibration.wav", audio_seconds=10.0)

        self.assertIs(result.state, BenchmarkState.CONSENT_REQUIRED)
        self.assertIs(result.band, BenchmarkBand.BELOW_FLOOR)
        self.assertIs(result.failure, ProbeFailure.RAM)
        self.assertIs(result.attempts[0].failure, ProbeFailure.RAM)

    def test_os_killed_worker_reaches_ram_consent_and_probes_smaller(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            smaller_started_path = Path(temp_dir) / "smaller-started"
            harness = BenchmarkHarness(
                [
                    BenchmarkCandidate(
                        key="oom",
                        backend_factory=OSKilledBackend,
                    ),
                    BenchmarkCandidate(
                        key="smaller",
                        backend_factory=functools.partial(
                            _mark_immediate_candidate_started,
                            str(smaller_started_path),
                        ),
                    ),
                ],
                fingerprint_provider=lambda: "hardware-a",
                stage_timeout_seconds=1.0,
                reclaim_timeout_seconds=0.2,
            )

            result = harness.run("calibration.wav", audio_seconds=10.0)

            self.assertIs(result.state, BenchmarkState.CONSENT_REQUIRED)
            self.assertIs(result.band, BenchmarkBand.BELOW_FLOOR)
            self.assertIs(result.failure, ProbeFailure.RAM)
            self.assertEqual(result.consent_options, RAM_FAILURE_CONSENT_OPTIONS)
            self.assertEqual(
                [attempt.candidate_key for attempt in result.attempts],
                ["oom", "smaller"],
            )
            self.assertIs(result.attempts[0].failure, ProbeFailure.RAM)
            self.assertTrue(smaller_started_path.exists())

    def test_serialized_non_ram_exception_reaches_caller(self):
        harness = BenchmarkHarness(
            [
                BenchmarkCandidate(
                    key="backend-error",
                    backend_factory=SerializedValueErrorBackend,
                )
            ],
            fingerprint_provider=lambda: "hardware-a",
            stage_timeout_seconds=1.0,
            reclaim_timeout_seconds=0.2,
        )

        with self.assertRaisesRegex(
            ValueError, "synthetic child-process backend failure"
        ):
            harness.run("calibration.wav", audio_seconds=10.0)


class WorkerExitClassificationTest(unittest.TestCase):
    def test_only_ram_consistent_exit_codes_are_ram_failures(self):
        # This was `construction_succeeded or exitcode in RAM_CODES`, and the
        # post-construction caller passes True, so EVERY unreported death read as a
        # RAM failure. A segfault on a corrupt model then told the user to free RAM
        # or pick a smaller model, permanently, for a non-memory problem.
        from escuchito_core.asr._probe_process import _worker_exit_is_ram_failure as f

        self.assertTrue(f(-9, construction_succeeded=True))    # SIGKILL: jetsam/OOM
        self.assertFalse(f(-11, construction_succeeded=True))  # SIGSEGV: not RAM
        self.assertFalse(f(-4, construction_succeeded=True))   # SIGILL: not RAM
        # a child that vanished with no status is the genuinely ambiguous case, and
        # RAM is the useful reading only once construction had succeeded
        self.assertTrue(f(None, construction_succeeded=True))
        self.assertFalse(f(None, construction_succeeded=False))


class CalibrationScoreTest(unittest.TestCase):
    def test_known_per_section_wer_and_spanish_selection_floor(self):
        references = {
            "es": "uno dos tres cuatro cinco seis siete ocho nueve diez",
            "en": "one two three four five",
            "code-switch": "hola friend write codigo",
        }
        hypotheses = {
            "es": "uno dos tres cuatro cinco seis siete ocho nueve error",
            "en": "one two three four five extra",
            "code-switch": "hola friend codigo",
        }

        result = score.score_calibration(
            references, hypotheses, tier="floor", platform_name="test-platform"
        )

        self.assertAlmostEqual(result["sections"]["es"]["wer"], 0.1)
        self.assertAlmostEqual(result["sections"]["en"]["wer"], 0.2)
        self.assertAlmostEqual(result["sections"]["code_switch"]["wer"], 0.25)
        self.assertEqual(result["selection_floor"]["section"], "es")
        self.assertAlmostEqual(result["selection_floor"]["wer"], 0.1)
        self.assertTrue(result["selection_floor"]["passes"])
        self.assertFalse(result["passes"])

    def test_target_and_floor_limits_are_applied_per_section(self):
        references = {
            "es": "uno dos tres cuatro cinco seis siete ocho nueve diez once doce trece",
            "en": "one two three four five six seven eight nine ten eleven twelve thirteen",
            "code_switch": "hola one dos three cuatro five seis seven ocho nine diez once code",
        }
        hypotheses = {
            section: text.rsplit(" ", 1)[0]
            for section, text in references.items()
        }

        target = score.score_calibration(references, hypotheses, tier="target")
        floor = score.score_calibration(references, hypotheses, tier="floor")

        self.assertTrue(target["passes"])
        self.assertTrue(floor["passes"])
        for section in score.SECTION_NAMES:
            self.assertAlmostEqual(target["sections"][section]["wer"], 1 / 13)
            self.assertEqual(target["sections"][section]["limit"], 0.08)
            self.assertEqual(floor["sections"][section]["limit"], 0.15)

    def test_cli_scores_combined_json_fixture(self):
        fixture = {
            "sections": {
                "es": {
                    "reference": "hola mundo",
                    "hypothesis": "hola mundo",
                },
                "en": {
                    "reference": "hello world",
                    "hypothesis": "hello world",
                },
                "code-switch": {
                    "reference": "hola world",
                    "hypothesis": "hola world",
                },
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            fixture_path = Path(temp_dir) / "fixture.json"
            fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
            process = subprocess.run(
                [sys.executable, str(SCORE_PATH), str(fixture_path), "--tier", "target"],
                capture_output=True,
                text=True,
            )

        self.assertEqual(process.returncode, 0, msg=process.stderr)
        output = json.loads(process.stdout)
        self.assertTrue(output["passes"])
        self.assertEqual(output["selection_floor"]["section"], "es")
        self.assertEqual(output["sections"]["code_switch"]["wer"], 0.0)


if __name__ == "__main__":
    unittest.main()
