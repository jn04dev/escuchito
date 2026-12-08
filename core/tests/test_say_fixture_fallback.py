"""build/fixtures/say_fixture.py refuses a voice that macOS has replaced (lane L36, SAT11-R).

`say` speaks a voice it cannot run in its default voice and exits 0: an installed voice
passed `say -v ?` and still said every turn as the default voice, so a fixture meant to
hold eight voices held seven (the SAT-11 diagnosis of 2026-11-23). The fixture maker says
a short probe in each voice and in the default voice before the turns, and checks each
turn not in the default voice against the default voice's saying of the same words (the
default voice, known by name, is never refused, and its own turns are not checked once
its name is known). Driven here with a fake
synthesiser (`FakeSay`, a tone of its own per voice) in which chosen voices fall back.
"""
import contextlib
import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_say_fixture import VOICES, FakeSay, say_fixture

A, B, C = (say_fixture.Speaker("Voice A", "en"), say_fixture.Speaker("Voice B", "es"),
           say_fixture.Speaker("Voice C", "en"))


class FallingBackSay(FakeSay):
    """A FakeSay in which macOS says each voice of `replaced` as another voice (None: the
    default voice), from its `after`-th turn call on (0: from the first call of all)."""

    def __init__(self, replaced, after=0, **kwargs):
        super().__init__(VOICES, **kwargs)
        self.replaced, self.after = replaced, after

    def _write(self, voice, text, out_path):
        if voice in self.replaced and len(self.calls) >= self.after:
            voice = self.replaced[voice]
        return super()._write(voice, text, out_path)


class TwoRenderingSay(FakeSay):
    """A FakeSay whose default voice, asked for by name, says the probe in a second rendering
    of its own (MacinTalk voices give one now and then), and every other text as it does
    with no voice named."""

    def _write(self, voice, text, out_path):
        if voice == self.default and text == say_fixture.PROBE:
            voice = f"{voice}, second rendering"
        return super()._write(voice, text, out_path)


class FallbackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.wav = self.dir / "fixture.wav"

    def make(self, synth, speakers=(A, B), seconds=20.0):
        return say_fixture.make_fixture(self.wav, list(speakers), seconds, 5.0, synth=synth,
                                        manifest_path=self.dir / "fixture.json")

    def test_a_voice_said_as_the_default_voice_is_refused_by_name_before_any_turn(self):
        synth = FallingBackSay({"Voice B": None})
        with self.assertRaisesRegex(ValueError, r"Voice B falls back to the default voice \(Default Voice\)"):
            self.make(synth)
        self.assertEqual(synth.calls, [])
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_the_first_speaker_said_as_the_default_voice_is_refused_by_name_too(self):
        # The exemption is the default voice's name, not the first place in the turn order.
        synth = FallingBackSay({"Voice A": None})
        with self.assertRaisesRegex(ValueError, r"Voice A falls back to the default voice \(Default Voice\)"):
            self.make(synth)
        self.assertEqual((synth.calls, list(self.dir.iterdir())), ([], []))

    def test_two_voices_said_alike_are_refused_naming_both(self):
        synth = FallingBackSay({"Voice B": "Voice C"})   # replaced by another speaker's voice
        with self.assertRaisesRegex(ValueError, "Voice B and Voice C say the probe alike"):
            self.make(synth, speakers=(A, B, C))
        self.assertEqual((synth.calls, list(self.dir.iterdir())), ([], []))

    def test_a_voice_that_falls_back_part_way_is_refused_at_its_turn_and_nothing_is_written(self):
        # The probe passes; from turn 2 (Voice B's first) on, macOS says Voice B as the default.
        # Turn 2 of 4: the refusal comes at the turn, before turns 3 and 4 are said.
        synth = FallingBackSay({"Voice B": None}, after=2)
        with self.assertRaisesRegex(ValueError, r"turn 2: voice Voice B fell back to the default voice"):
            self.make(synth)
        self.assertEqual(len(synth.calls), 2)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_a_fallback_refusal_leaves_the_last_runs_pair_as_it_was(self):
        for case, synth in (("at the probe", FallingBackSay({"Voice B": None})),
                            ("at a turn", FallingBackSay({"Voice B": None}, after=2))):
            with self.subTest(case):
                last = {self.wav: b"the last run's wav", self.dir / "fixture.json": b"the last run's manifest"}
                for path, content in last.items():
                    path.write_bytes(content)
                with self.assertRaisesRegex(ValueError, "Voice B fell back|Voice B falls back"):
                    self.make(synth)
                self.assertEqual({path: path.read_bytes() for path in self.dir.iterdir()}, last)

    def run_main(self, synth):
        stderr = io.StringIO()
        with mock.patch.object(say_fixture, "SaySynth", return_value=synth), contextlib.redirect_stderr(stderr):
            code = say_fixture.main(["--out", str(self.wav), "--speaker", "Voice A:en", "--speaker", "Voice B:es",
                                     "--seconds", "10", "--turn-seconds", "5"])
        return code, stderr.getvalue()

    def test_a_default_voice_macos_does_not_name_exits_2(self):
        code, stderr = self.run_main(FallingBackSay({"Voice B": None}, default=""))
        self.assertEqual(code, 2)
        self.assertIn("macOS did not name its default voice", stderr)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_a_default_voice_that_cannot_be_asked_for_exits_2(self):
        for error in (subprocess.CalledProcessError(1, ["osascript"]), subprocess.TimeoutExpired(["osascript"], 60),
                      FileNotFoundError(2, "No such file or directory", "osascript")):
            with self.subTest(type(error).__name__):
                synth = FallingBackSay({"Voice B": None})
                synth.default_voice = mock.Mock(side_effect=error)
                code, stderr = self.run_main(synth)
                self.assertEqual(code, 2)
                self.assertIn("osascript", stderr)
                self.assertEqual(list(self.dir.iterdir()), [])

    def test_the_command_line_refuses_a_fallen_back_voice_with_exit_2(self):
        stderr = io.StringIO()
        with mock.patch.object(say_fixture, "SaySynth", return_value=FallingBackSay({"Voice B": None})), \
                contextlib.redirect_stderr(stderr):
            code = say_fixture.main(["--out", str(self.wav), "--speaker", "Voice A:en", "--speaker", "Voice B:es",
                                     "--seconds", "10", "--turn-seconds", "5"])
        self.assertEqual(code, 2)
        self.assertIn("voice Voice B falls back to the default voice", stderr.getvalue())
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_the_default_voice_itself_is_accepted_by_its_listed_name(self):
        # Voice A is macOS's default voice: its probe is the default's because it is that voice.
        manifest = self.make(FakeSay(VOICES, default="Voice A"))
        self.assertEqual([s["say_voice"] for s in manifest["speakers"]], ["Voice A", "Voice B"])
        self.assertEqual(len(manifest["turns"]), 4)

    def test_the_default_voice_is_accepted_by_name_when_its_probe_by_name_differs_from_its_probe_unnamed(self):
        # Voice A is the default voice: its probe gives no match, so only its turns, said alike
        # by name and unnamed, show it is said as the default voice; its name says it is that voice.
        synth = TwoRenderingSay(VOICES, default="Voice A")
        with mock.patch.object(synth, "default_voice", wraps=synth.default_voice) as asked:
            manifest = self.make(synth)
        self.assertEqual([s["say_voice"] for s in manifest["speakers"]], ["Voice A", "Voice B"])
        self.assertEqual(len(manifest["turns"]), 4)
        self.assertEqual(asked.call_count, 1)   # asked at the first match, then known

    def test_the_default_voice_is_never_asked_for_when_no_voice_is_said_as_it(self):
        synth = FakeSay(VOICES)   # the default voice is none of the speakers
        with mock.patch.object(synth, "default_voice", wraps=synth.default_voice) as asked:
            self.make(synth)
        asked.assert_not_called()

    def test_the_checks_cost_one_probe_per_voice_and_one_saying_per_turn_not_in_the_default_voice(self):
        synth = FakeSay(VOICES, default="Voice A")
        manifest = self.make(synth)
        probes = [(None, say_fixture.PROBE), ("Voice A", say_fixture.PROBE), ("Voice B", say_fixture.PROBE)]
        voice_b_turns = [(None, t["text"]) for t in manifest["turns"] if t["speaker"] == "S2"]
        self.assertEqual(synth.renders, probes + voice_b_turns)

    def test_the_turns_checked_are_those_not_in_the_default_voice_wherever_it_speaks(self):
        synth = FakeSay(VOICES, default="Voice B")   # the default voice is the second speaker
        manifest = self.make(synth)
        probes = [(None, say_fixture.PROBE), ("Voice A", say_fixture.PROBE), ("Voice B", say_fixture.PROBE)]
        voice_a_turns = [(None, t["text"]) for t in manifest["turns"] if t["speaker"] == "S1"]
        self.assertEqual(synth.renders, probes + voice_a_turns)


@unittest.skipUnless(shutil.which("say"), "macOS say is not on this host")
class RealDefaultVoiceTest(unittest.TestCase):
    def test_the_default_voice_is_named_as_say_lists_it_and_said_with_no_voice_named(self):
        # The name is what tells the default voice itself from a voice that fell back to it.
        synth = say_fixture.SaySynth()
        name = synth.default_voice()
        self.assertIn(name, synth.voices())
        with tempfile.TemporaryDirectory() as tmp:
            said = []
            for voice in (None, name):
                synth.render(voice, say_fixture.PROBE, Path(tmp) / "probe.wav")
                said.append(say_fixture._read_pcm(Path(tmp) / "probe.wav"))
        self.assertEqual(said[0], said[1])


if __name__ == "__main__":
    unittest.main()
