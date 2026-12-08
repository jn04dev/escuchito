"""build/smoke_memory.py: its command line and the steps before the core starts (PKG-4).

``--fixture-out`` makes the fixture and stops, with no ``--app`` or ``--core``: the
fixture needs no build (B1's fixture command). ``--interval`` is a finite number of
seconds above 0, or the run is refused with exit 2 (deferred L14 row 36). A fixture
whose WAV header cannot be read still gets its ``result.json``, with no length (row 33).
With ``--kept-audio`` (the default) the run passes only when the recording's audio was
kept: a failed keep ends the wait but fails the run (row 11). A new home in a folder
that does not exist yet starts, its evidence folder made beside it (row 30).
The guard's defaults are injected and the fixture is recorded instead of made with
``say``, as in ``test_smoke_memory_start``; a played run uses ``test_smoke_memory_result``'s
stand-in core.
"""
import contextlib
import io
import json
import math
import random
import struct
import subprocess
import types
import unittest
import wave
from unittest import mock

from escuchito_core.rpc.client import RpcClient
from tests.test_smoke_memory import VIEW, SteadyMac
from tests.test_smoke_memory_result import StandInCore, memory_sampler
from tests.test_smoke_memory_start import Launched, StartCase, smoke_memory


def write_wav(path, seconds=1):
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1), audio.setsampwidth(2), audio.setframerate(16000)
        audio.writeframes(b"\0\0" * 16000 * seconds)


class PlayedRun(StartCase):
    """A run played to its end with the stand-in core and the steady ``ps`` and ``footprint``."""

    def play(self, *extra, fixture=None, core=None, mac=None):
        fixture, out = fixture or self.tmp / "f.wav", self.tmp / "scratch" / "evidence"
        if not fixture.exists():
            write_wav(fixture)
        core = core or StandInCore(self.home)
        commands = types.ModuleType("subprocess")
        commands.__dict__.update(vars(subprocess))
        commands.Popen, commands.run = (lambda argv, **kwargs: core), mac or SteadyMac()
        argv = ["--core", str(self.core), "--home", str(self.home), "--transcripts", str(self.transcripts),
                "--fixture", str(fixture), "--out", str(out), "--settle", "0", "--after", "0", *extra]
        printed = io.StringIO()
        with mock.patch.object(smoke_memory, "subprocess", commands), \
                mock.patch.object(memory_sampler, "subprocess", commands), \
                mock.patch.object(RpcClient, "over_process", staticmethod(lambda proc: proc)), \
                contextlib.redirect_stdout(printed):
            code = smoke_memory.main(argv)
        result = out / "result.json"
        return code, json.loads(result.read_text()) if result.exists() else None, printed.getvalue()


class FixtureOnlyTest(StartCase):
    def make(self, *argv):
        made, out = [], io.StringIO()
        record = mock.patch.object(smoke_memory, "_make_fixture", lambda path, *_: made.append(path) or {})
        with record, contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                code = smoke_memory.main(list(argv))
            except SystemExit as stop:  # argparse's refusal
                code = stop.code
        return code, made, out.getvalue()

    def test_the_fixture_is_made_with_no_build_named(self):
        target = self.tmp / "scratch" / "fixture-180min.wav"
        code, made, out = self.make("--minutes", "180", "--fixture-out", str(target))
        self.assertEqual((code, made), (0, [target]), out)
        self.assertEqual(json.loads(out.splitlines()[-1])["fixture"], str(target))

    def test_a_measured_run_still_needs_a_build(self):
        code, made, _out = self.make("--home", str(self.home), "--transcripts", str(self.transcripts))
        self.assertEqual((code, made), (2, []))


def _interval_texts(rng):
    """Spellings of an interval, good and bad: numbers of every sign and size, the special
    floats in any case and sign, and text that is no number."""
    number = rng.choice([0, 0.0, 1e-9, 0.01, 1, 2, 2.5, 30, 3600, 1e308, 1e309, 10 ** rng.randint(-5, 5)])
    sign = rng.choice(["", "-", "+"])
    special = rng.choice(["nan", "NaN", "inf", "Infinity", "-inf", "+INF", "-nan"])
    junk = rng.choice(["", " ", "two", "2s", "1,5", "0x10", "--", "1e", "None"])
    return rng.choice([f"{sign}{number}", f"{sign}{number!r}", special, junk, f" {number} "])


def _oracle(text):
    """The interval a run takes from ``text``, or None when it must be refused: a float
    that is finite and above 0."""
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


class IntervalTest(StartCase):
    """A generated sweep of ``--interval`` spellings against the oracle, pinned seeds and a
    fresh one, printed."""

    def parsed(self, text):
        with mock.patch.object(smoke_memory, "run", lambda args: ("run", args.interval)), \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                return smoke_memory.main(["--core", str(self.core), f"--interval={text}"])
            except SystemExit as stop:
                return ("exit", stop.code)

    def test_the_interval_is_a_finite_number_of_seconds_above_zero(self):
        for case in ("nan", "inf", "-inf", "0", "-2", "1e309"):
            self.assertEqual(self.parsed(case), ("exit", 2), case)
        self.assertEqual(self.parsed("2"), ("run", 2.0))

    def test_a_generated_sweep_of_spellings(self):
        fresh = random.SystemRandom().randrange(2 ** 32)
        print(f"interval sweep seeds 0, 1, 2 and fresh {fresh}")
        for seed in (0, 1, 2, fresh):
            rng = random.Random(seed)
            for _ in range(150):
                text = _interval_texts(rng)
                expected = _oracle(text)
                with self.subTest(seed=seed, text=text):
                    self.assertEqual(self.parsed(text), ("exit", 2) if expected is None else ("run", expected))


class UnreadableFixtureHeaderTest(PlayedRun):
    def test_a_chunk_past_the_riff_end_records_no_length_and_still_writes_the_result(self):
        fixture = self.tmp / "f.wav"
        write_wav(fixture)
        data = bytearray(fixture.read_bytes())
        data[16:20] = struct.pack("<I", 0x00FFFFFF)  # the fmt chunk runs far past the file's end
        fixture.write_bytes(bytes(data))
        code, result, printed = self.play(fixture=fixture)
        self.assertIsNotNone(result, printed)
        self.assertIsNone(result["fixture_s"])
        self.assertIn(code, (0, 1))


class FixtureHeaderSweepTest(unittest.TestCase):
    """A seeded sweep of WAV headers with bytes changed at random (pinned seeds and a fresh
    one, printed). Oracle: the length is the frame count over the rate, rounded to 0.1 s,
    when Python's ``wave`` reads the header; otherwise none. Never an exception."""

    def test_a_generated_sweep_of_damaged_headers(self):
        import tempfile
        from pathlib import Path
        fresh = random.SystemRandom().randrange(2 ** 32)
        print(f"header sweep seeds 0, 1, 2 and fresh {fresh}")
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.wav"
            write_wav(good)
            clean = good.read_bytes()
            for seed in (0, 1, 2, fresh):
                rng = random.Random(seed)
                for _ in range(300):
                    data = bytearray(clean)
                    for _ in range(rng.randint(1, 4)):
                        data[rng.randrange(44)] = rng.randrange(256)
                    path = Path(tmp) / "damaged.wav"
                    path.write_bytes(bytes(data))
                    try:
                        with wave.open(str(path), "rb") as audio:
                            expected = round(audio.getnframes() / audio.getframerate(), 1)
                    except Exception:  # noqa: BLE001 - any refusal by wave means no length
                        expected = None
                    with self.subTest(seed=seed, header=bytes(data[:44]).hex()):
                        self.assertEqual(smoke_memory._fixture_seconds(path), expected)


class KeptAudioStatesTest(unittest.TestCase):
    """Every audio state the library reports, with and without ``--kept-audio``: only ``kept``
    passes a run with kept audio; without it no state is judged."""

    def test_every_state_both_ways(self):
        roles = ("shell", "app", "worker", "supervisor", "webkit WebContent")
        samples = [{"t": t, "start_t": t, "phase": phase, "total_mib": 100.0, "unmeasured": [], "gap": None,
                    "processes": [{"pid": n, "role": role, "bytes": 0} for n, role in enumerate(roles)]}
                   for t, phase in ((0.0, "idle-before"), (2.0, "working"), (4.0, "after"))]
        sampler = types.SimpleNamespace(samples=samples, entered={"idle-before": 0.0, "working": 2.0, "after": 4.0},
                                        error=None, is_alive=lambda: False)
        for state in ("kept", "pending", "failed", "expired", "never"):
            for kept_audio in (True, False):
                with self.subTest(state=state, kept_audio=kept_audio):
                    result = smoke_memory.verdict(sampler, app_mode=True, speakers=False, kept_audio=kept_audio,
                                                  view={**VIEW, "audio": {"state": state}})
                    self.assertEqual(result["checks"]["audio_kept"], state == "kept" or not kept_audio)


class KeptAudioTest(PlayedRun):
    """Runs with a sample in every phase: the first look at the recording finds its summary
    still pending, so the run waits once (2 s) while the sampler reads every 0.05 s."""

    def play(self, *extra, **kwargs):
        return super().play("--settle", "0.2", "--after", "0.2", "--interval", "0.05", *extra, **kwargs)

    def core_with_audio(self, state):
        core, looks = StandInCore(self.home), []
        answer = core.call

        def call(method, params=None, timeout=None):
            reply = answer(method, params, timeout)
            if method != "library.recording":
                return reply
            looks.append(state)
            first = {"summary": {"status": "pending"}} if len(looks) == 1 else {}
            return {**reply, "audio": {"state": state}, **first}
        core.call = call
        return core

    def test_a_failed_keep_fails_the_run(self):
        code, result, printed = self.play(core=self.core_with_audio("failed"))
        self.assertEqual(code, 1, printed)
        self.assertFalse(result["ok"])
        self.assertEqual({name for name, held in result["checks"].items() if not held}, {"audio_kept"})

    def test_kept_audio_passes(self):
        code, result, printed = self.play(core=self.core_with_audio("kept"))
        self.assertEqual((code, result["ok"], result["checks"]["audio_kept"]), (0, True, True), printed)

    def test_without_kept_audio_the_keep_is_not_judged(self):
        code, result, printed = self.play("--no-kept-audio", core=self.core_with_audio("never"))
        self.assertEqual((code, result["ok"], result["checks"]["audio_kept"]), (0, True, True), printed)


class DefaultEvidenceFolderTest(StartCase):
    def test_a_new_home_in_a_missing_folder_starts_with_its_evidence_folder_beside_it(self):
        home = self.tmp / "scratch" / "b2" / "home"  # scratch/b2 does not exist yet
        write_wav(self.tmp / "f.wav")
        started = []

        def popen(argv, *_args, **kwargs):
            started.append(argv)
            kwargs["stderr"].close()  # the run's log, which nothing else will close
            raise Launched
        commands = types.ModuleType("subprocess")
        commands.__dict__.update(vars(subprocess))
        commands.Popen = popen
        argv = ["--core", str(self.core), "--home", str(home), "--transcripts", str(self.transcripts),
                "--fixture", str(self.tmp / "f.wav")]
        with mock.patch.object(smoke_memory, "subprocess", commands), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(Launched):
                smoke_memory.main(argv)
        self.assertEqual(started, [[str(self.core), "app"]])
        evidence = [p.name for p in home.parent.iterdir() if p.name.startswith("smoke-memory-")]
        self.assertEqual(len(evidence), 1, list(home.parent.iterdir()))


if __name__ == "__main__":
    unittest.main()
