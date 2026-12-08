"""build/fixtures/say_fixture.py: synthetic speech fixtures with a manifest of who speaks when.

Most tests drive `make_fixture` with a fake synthesiser standing in for macOS `say`
(the process boundary): it writes a constant non-zero tone for each word, so the
tests can check the manifest against the audio itself. One test runs the real
command line with the real `say`, and skips where `say` is missing.
"""
import contextlib
import importlib.util
import io
import json
import math
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

FIXTURE_SCRIPT = Path(__file__).resolve().parents[2] / "build" / "fixtures" / "say_fixture.py"


def _load():
    spec = importlib.util.spec_from_file_location("say_fixture", FIXTURE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["say_fixture"] = module  # dataclasses look the module up by name
    spec.loader.exec_module(module)
    return module


say_fixture = _load()
RATE = 16000
TONE = 1000


class FakeSay:
    """Writes `seconds_per_word` of a constant tone per word, at 16 kHz mono 16-bit, a tone
    of its own for each voice. `voice` None is the default voice, `default`. A turn is
    `speak` (logged in `calls` and `frames`); a fallback check is `render` (in `renders`)."""

    def __init__(self, voices, seconds_per_word=0.3, default="Default Voice"):
        self._voices = voices
        self.seconds_per_word = seconds_per_word
        self.default = default
        self.calls = []
        self.frames = []  # the length, in samples, of each utterance written
        self.renders = []
        self._tones = {}

    def voices(self):
        return dict(self._voices)

    def default_voice(self):
        return self.default

    def speak(self, voice, text, out_path):
        self.calls.append((voice, text))
        self.frames.append(self._write(voice, text, out_path))

    def render(self, voice, text, out_path):
        self.renders.append((voice, text))
        self._write(voice, text, out_path)

    def _write(self, voice, text, out_path):
        tone = self._tones.setdefault(self.default if voice is None else voice, TONE + 100 * len(self._tones))
        frames = int(len(text.split()) * self.seconds_per_word * RATE)
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(tone.to_bytes(2, "little", signed=True) * frames)
        return frames


class PacedSay(FakeSay):
    """A FakeSay whose pace, in seconds per word, changes from one call to the next."""

    def __init__(self, voices, paces):
        super().__init__(voices)
        self._paces = iter(paces)

    def speak(self, voice, text, out_path):
        self.seconds_per_word = next(self._paces)
        super().speak(voice, text, out_path)


VOICES = {"Voice A": "en_US", "Voice B": "es_MX", "Voice C": "en_GB"}
# Voices macOS ships as standard, in order of preference: the first voice listed may be a
# novelty voice too slow for the real-say test's 4 s slots (L01's deferred row 17).
STANDARD_VOICES = {"en": ("Samantha", "Alex", "Daniel", "Karen", "Moira"),
                   "es": ("Paulina", "Mónica", "Jorge", "Juan")}


def standard_voice(installed, language):
    """The listed name of an installed standard voice of `language`, or None."""
    for wanted in STANDARD_VOICES[language]:
        for name, locale in sorted(installed.items()):
            if name.split(" (")[0] == wanted and locale.startswith(language + "_"):
                return name
    return None
A = say_fixture.Speaker("Voice A", "en")
B = say_fixture.Speaker("Voice B", "es")


def read_samples(path):
    with wave.open(str(path), "rb") as w:
        params = (w.getnchannels(), w.getsampwidth(), w.getframerate())
        data = w.readframes(w.getnframes())
    samples = [int.from_bytes(data[i:i + 2], "little", signed=True) for i in range(0, len(data), 2)]
    return params, samples


class SayFixtureTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.wav = self.dir / "fixture.wav"

    def make(self, speakers=(A, B), seconds=20.0, turn_seconds=5.0, synth=None, **kw):
        synth = synth or FakeSay(VOICES)
        manifest = say_fixture.make_fixture(self.wav, list(speakers), seconds, turn_seconds, synth=synth, **kw)
        return manifest, synth

    def test_writes_a_16_khz_mono_16_bit_wav_of_exactly_the_requested_length(self):
        self.make(seconds=12.5, turn_seconds=5.0)
        params, samples = read_samples(self.wav)
        self.assertEqual(params, (1, 2, 16000))
        self.assertEqual(len(samples), 200000)

    def test_turns_rotate_through_the_speakers_one_slot_each(self):
        manifest, _ = self.make(speakers=(A, B), seconds=20.0, turn_seconds=5.0)
        self.assertEqual([t["speaker"] for t in manifest["turns"]], ["S1", "S2", "S1", "S2"])
        self.assertEqual([t["start_s"] for t in manifest["turns"]], [0.0, 5.0, 10.0, 15.0])
        self.assertEqual(manifest["speakers"], [
            {"id": "S1", "voice": "Voice A", "say_voice": "Voice A", "language": "en"},
            {"id": "S2", "voice": "Voice B", "say_voice": "Voice B", "language": "es"},
        ])

    def test_the_manifest_marks_exactly_where_there_is_speech(self):
        manifest, _ = self.make(seconds=20.0, turn_seconds=5.0)
        _, samples = read_samples(self.wav)
        speech = [False] * len(samples)
        for turn in manifest["turns"]:
            self.assertLess(turn["start_s"], turn["end_s"])
            for i in range(round(turn["start_s"] * RATE), round(turn["end_s"] * RATE)):
                speech[i] = True
        self.assertEqual([s != 0 for s in samples], speech)

    def test_speech_that_runs_long_is_said_again_shorter_to_fit_its_slot(self):
        slow = FakeSay(VOICES, seconds_per_word=0.6)  # twice as slow as the word count assumes
        manifest, synth = self.make(seconds=10.0, turn_seconds=5.0, synth=slow)
        for turn, slot_end in zip(manifest["turns"], (5.0, 10.0)):
            self.assertLessEqual(turn["end_s"], slot_end)
            # what was kept is a whole utterance: the last text said for the turn
            self.assertAlmostEqual(turn["end_s"] - turn["start_s"], len(turn["text"].split()) * 0.6, places=3)
        self.assertGreater(len(synth.calls), 2)

    def test_the_last_turn_ends_at_the_fixture_length(self):
        manifest, _ = self.make(seconds=12.0, turn_seconds=5.0)
        self.assertEqual([t["start_s"] for t in manifest["turns"]], [0.0, 5.0, 10.0])
        self.assertLessEqual(manifest["turns"][-1]["end_s"], 12.0)
        self.assertEqual(manifest["seconds"], 12.0)

    def test_each_turn_is_said_by_its_speakers_voice_in_its_language(self):
        manifest, synth = self.make(seconds=10.0, turn_seconds=5.0)
        self.assertEqual([voice for voice, _ in synth.calls], ["Voice A", "Voice B"])
        self.assertEqual([t["text"] for t in manifest["turns"]], [text for _, text in synth.calls])
        english, spanish = (set(t["text"].lower().replace(".", "").split()) for t in manifest["turns"])
        self.assertLessEqual(english, set(say_fixture.VOCABULARY["en"]))
        self.assertLessEqual(spanish, set(say_fixture.VOCABULARY["es"]))

    def test_the_same_seed_gives_the_same_words_and_another_seed_does_not(self):
        first, _ = self.make(seed=7)
        again, _ = self.make(seed=7)
        other, _ = self.make(seed=8)
        self.assertEqual(first["turns"], again["turns"])
        self.assertNotEqual(first["turns"], other["turns"])

    def test_a_voice_listed_with_a_qualifier_is_found_by_its_first_name_and_used_by_its_full_one(self):
        # The name checked against `say -v ?` is the name said with (row 4 of L01's deferred list) and is
        # recorded as `say_voice`; `voice` stays the name asked for, which callers look speakers up by.
        synth = FakeSay({"Voice A (English (US))": "en_US", "Voice B": "es_MX"})
        manifest, _ = self.make(seconds=10.0, synth=synth)
        self.assertEqual([voice for voice, _ in synth.calls], ["Voice A (English (US))", "Voice B"])
        self.assertEqual([(s["id"], s["voice"], s.get("say_voice")) for s in manifest["speakers"]],
                         [("S1", "Voice A", "Voice A (English (US))"), ("S2", "Voice B", "Voice B")])

    def test_bad_requests_are_refused_before_anything_is_said(self):
        cases = {
            "not installed": ([say_fixture.Speaker("Voice Z", "en")], 10.0, 5.0),
            "speaks": ([say_fixture.Speaker("Voice A", "es")], 10.0, 5.0),
            "language must be": ([say_fixture.Speaker("Voice A", "fr")], 10.0, 5.0),
            "voice of its own": ([A, A], 10.0, 5.0),
            "at least one": ([], 10.0, 5.0),
            "above 0": ([A], 10.0, 0.0),
        }
        for message, (speakers, seconds, turn) in cases.items():
            with self.subTest(message):
                synth = FakeSay(VOICES)
                with self.assertRaisesRegex(ValueError, message):
                    say_fixture.make_fixture(self.wav, speakers, seconds, turn, synth=synth)
                self.assertEqual(synth.calls, [])

    def test_a_turn_with_no_whole_utterance_that_fits_its_slot_fails_the_request(self):
        # 10.3 s in 5 s slots leaves turn 3 a slot of 0.3 s; one word takes 0.4 s
        synth = FakeSay(VOICES, seconds_per_word=0.4)
        stderr = io.StringIO()
        with mock.patch.object(say_fixture, "SaySynth", return_value=synth), contextlib.redirect_stderr(stderr):
            code = say_fixture.main(["--out", str(self.wav), "--speaker", "Voice A:en", "--speaker", "Voice B:es",
                                     "--seconds", "10.3", "--turn-seconds", "5"])
        self.assertEqual(code, 2)
        for named in ("turn 3", "0.3 s slot", "0.4 s"):
            self.assertIn(named, stderr.getvalue())
        self.assertFalse(self.wav.exists())
        self.assertFalse(self.wav.with_suffix(".json").exists())
        self.assertEqual(list(self.dir.iterdir()), [])  # no partial file left behind either

    def test_a_turn_whose_fourth_and_last_try_fits_keeps_that_utterance_whole(self):
        # calls 1 to 3 (the first try and two shorter ones) run past the 5 s slot; call 4, the
        # last of TRIES and the third shorter try, fits
        synth = PacedSay(VOICES, paces=(0.5, 0.65, 0.9, 0.3))
        manifest, _ = self.make(speakers=(A,), seconds=5.0, turn_seconds=5.0, synth=synth)
        self.assertEqual(len(synth.calls), 4)
        (turn,) = manifest["turns"]
        self.assertEqual(turn["text"], synth.calls[-1][1])  # exactly the words of the utterance kept
        _, samples = read_samples(self.wav)
        self.assertEqual(sum(s != 0 for s in samples), synth.frames[-1])  # all of it, and nothing else
        self.assertEqual(round((turn["end_s"] - turn["start_s"]) * RATE), synth.frames[-1])

    def test_a_turn_whose_every_try_runs_long_fails_and_is_never_cut(self):
        # Four tries of several words each, every one past the 5 s slot: the request fails and
        # nothing is written, rather than the last try cut to fit (L01's deferred row 13).
        synth = PacedSay(VOICES, paces=(0.5, 0.65, 0.9, 1.2))
        with self.assertRaisesRegex(ValueError, "no whole utterance fits"):
            self.make(speakers=(A,), seconds=5.0, turn_seconds=5.0, synth=synth)
        self.assertEqual(len(synth.calls), 4)
        self.assertTrue(all(len(text.split()) > 1 for _, text in synth.calls))
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_no_turn_of_an_ordinary_fixture_is_cut(self):
        manifest, synth = self.make(speakers=(A, B), seconds=22.0, turn_seconds=5.0)
        said = dict(zip((text for _, text in synth.calls), synth.frames))  # text -> samples of its utterance
        _, samples = read_samples(self.wav)
        slot_ends = (5.0, 10.0, 15.0, 20.0, 22.0)
        self.assertEqual(len(manifest["turns"]), len(slot_ends))
        for turn, slot_end in zip(manifest["turns"], slot_ends):
            with self.subTest(start_s=turn["start_s"]):
                start, end = round(turn["start_s"] * RATE), round(turn["end_s"] * RATE)
                self.assertGreaterEqual(end - start, said[turn["text"]])
                self.assertLessEqual(turn["end_s"], slot_end)
                self.assertEqual(sum(s != 0 for s in samples[start:round(slot_end * RATE)]), said[turn["text"]])

    @unittest.skipUnless(shutil.which("say"), "macOS say is not on this host")
    def test_the_command_line_makes_a_fixture_with_the_real_say(self):
        installed = say_fixture.SaySynth().voices()
        english, spanish = standard_voice(installed, "en"), standard_voice(installed, "es")
        if english is None or spanish is None:
            self.skipTest("this Mac has no standard English or no standard Spanish voice for say")
        result = subprocess.run(
            [sys.executable, str(FIXTURE_SCRIPT), "--out", str(self.wav), "--speaker", f"{english}:en",
             "--speaker", f"{spanish}:es", "--seconds", "8", "--turn-seconds", "4", "--seed", "3"],
            capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads(self.wav.with_suffix(".json").read_text(encoding="utf-8"))
        params, samples = read_samples(self.wav)
        self.assertEqual((params, len(samples)), ((1, 2, 16000), 8 * RATE))
        self.assertEqual([t["speaker"] for t in manifest["turns"]], ["S1", "S2"])
        for turn in manifest["turns"]:
            spoken = samples[round(turn["start_s"] * RATE):round(turn["end_s"] * RATE)]
            self.assertGreater(max(abs(s) for s in spoken), 1000, turn["speaker"])

    def test_the_command_line_refuses_an_unknown_voice_with_exit_2(self):
        if not shutil.which("say"):
            self.skipTest("macOS say is not on this host")
        result = subprocess.run(
            [sys.executable, str(FIXTURE_SCRIPT), "--out", str(self.wav), "--speaker", "No Such Voice:en",
             "--seconds", "2", "--turn-seconds", "1"], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not installed", result.stderr)
        self.assertFalse(self.wav.exists())


class LengthRuleSweepTest(unittest.TestCase):
    """The length rule of a request, as a seeded sweep of generated lengths (L01's deferred
    rows 11 and 14): a request whose ``--seconds`` or ``--turn-seconds`` the rule refuses
    raises ValueError before anything is said; any other is not refused up front (it is
    made, or fails later for want of a slot an utterance fits). The rule, written here: a
    finite length of more than half a sample at 16 kHz, so that it rounds (half to even) to
    at least one sample."""

    LENGTHS = (float("nan"), float("inf"), float("-inf"), -1.0, 0.0, 1e-5, 3e-5, 4e-5, 1e-4,
               0.5, 2.0, 5.0, 12.0)

    @staticmethod
    def allowed(length):
        return math.isfinite(length) and length * RATE > 0.5

    def test_refused_exactly_when_the_rule_refuses_and_before_anything_is_said(self):
        for seed in (0, 1, 2, random.SystemRandom().randrange(2 ** 32)):
            rng = random.Random(seed)
            for n in range(60):
                seconds = rng.choice(self.LENGTHS + (rng.uniform(-1.0, 12.0),))
                turn = rng.choice(self.LENGTHS + (rng.uniform(-1.0, 6.0),))
                with tempfile.TemporaryDirectory() as tmp, \
                        self.subTest(seed=seed, n=n, seconds=seconds, turn_seconds=turn):
                    synth = FakeSay(VOICES)
                    wav = Path(tmp) / "fixture.wav"
                    if self.allowed(seconds) and self.allowed(turn):
                        try:
                            say_fixture.make_fixture(wav, [A, B], seconds, turn, synth=synth)
                        except ValueError as error:
                            self.assertIn("no whole utterance fits", str(error))
                    else:
                        with self.assertRaises(ValueError):
                            say_fixture.make_fixture(wav, [A, B], seconds, turn, synth=synth)
                        self.assertEqual((synth.calls, list(Path(tmp).iterdir())), ([], []))

    def test_a_length_that_rounds_to_no_sample_is_refused(self):
        for seconds, turn in ((0.00001, 5.0), (5.0, 0.00001), (0.5 / RATE, 5.0)):
            with self.subTest(seconds=seconds, turn_seconds=turn), tempfile.TemporaryDirectory() as tmp:
                synth = FakeSay(VOICES)
                with self.assertRaisesRegex(ValueError, "one sample"):
                    say_fixture.make_fixture(Path(tmp) / "f.wav", [A], seconds, turn, synth=synth)
                self.assertEqual((synth.calls, list(Path(tmp).iterdir())), ([], []))

    def test_the_command_line_refuses_a_length_that_is_not_finite_with_exit_2(self):
        for bad in ("inf", "nan", "-inf"):
            with self.subTest(seconds=bad), tempfile.TemporaryDirectory() as tmp:
                stderr = io.StringIO()
                with mock.patch.object(say_fixture, "SaySynth", return_value=FakeSay(VOICES)), \
                        contextlib.redirect_stderr(stderr):
                    code = say_fixture.main(["--out", str(Path(tmp) / "f.wav"), "--speaker", "Voice A:en",
                                             f"--seconds={bad}", "--turn-seconds", "5"])
                self.assertEqual(code, 2)
                self.assertIn("finite", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
