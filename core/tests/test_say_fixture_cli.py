"""build/fixtures/say_fixture.py's command line: what ``main`` leaves behind and what it
says when a request cannot be met (lane L01's deferred rows 3, 10 and 12), and the voices
its real-``say`` test picks (rows 9 and 17).

``say`` is replaced by the fake synthesiser of ``test_say_fixture``; nothing here runs the
real one.
"""
import contextlib
import io
import json
import os
import random
import shutil
import subprocess
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from tests.test_say_fixture import VOICES, FakeSay, read_samples, say_fixture

REQUEST = ["--speaker", "Voice A:en", "--speaker", "Voice B:es", "--seconds", "10", "--turn-seconds", "5"]


class FailingSay(FakeSay):
    """A fake ``say`` that fails on its second utterance with ``error``."""

    def __init__(self, error):
        super().__init__(VOICES)
        self.error = error

    def speak(self, voice, text, out_path):
        if self.calls:
            raise self.error
        super().speak(voice, text, out_path)


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.wav = self.dir / "fixture.wav"

    def main(self, *args, synth=None):
        stderr = io.StringIO()
        with mock.patch.object(say_fixture, "SaySynth", return_value=synth or FakeSay(VOICES)), \
                contextlib.redirect_stderr(stderr):
            code = say_fixture.main(["--out", str(self.wav), *REQUEST, *args])
        return code, stderr.getvalue()

    def test_a_failure_of_say_or_of_a_write_exits_2_with_a_message_and_leaves_nothing(self):
        errors = (OSError(28, "No space left on device"),
                  subprocess.CalledProcessError(1, ["say"]),
                  subprocess.TimeoutExpired(["say"], 600),
                  RuntimeError("say wrote 2 ch, 16 bit, 22050 Hz"))
        for error in errors:
            with self.subTest(error=type(error).__name__):
                code, stderr = self.main(synth=FailingSay(error))
                self.assertEqual(code, 2, stderr)
                self.assertTrue(stderr.startswith("say_fixture: "), stderr)
                self.assertNotIn("Traceback", stderr)
                self.assertEqual(list(self.dir.iterdir()), [])


    def test_a_manifest_that_cannot_be_written_leaves_no_wav_and_no_partial_file(self):
        code, stderr = self.main("--manifest", str(self.dir / "missing" / "fixture.json"))
        self.assertEqual(code, 2, stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_a_failed_manifest_keeps_the_last_runs_wav_and_manifest_together(self):
        self.wav.write_bytes(b"last run's audio")
        manifest = self.dir / "fixture.json"
        manifest.mkdir()   # a path the new manifest cannot replace
        code, stderr = self.main("--manifest", str(manifest))
        self.assertEqual(code, 2, stderr)
        self.assertEqual(self.wav.read_bytes(), b"last run's audio")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["fixture.json", "fixture.wav"])


def assert_made(test, wav, manifest, kind=None):
    """The WAV's bytes are at `wav` and the manifest's at `manifest`: a whole 10 s WAV of
    REQUEST, and the JSON manifest that describes it."""
    test.assertEqual(Path(wav).read_bytes()[:4], b"RIFF", (kind, wav, manifest))
    params, samples = read_samples(wav)
    test.assertEqual((params, len(samples)), ((1, 2, 16000), 10 * 16000), wav)
    made = json.loads(Path(manifest).read_text(encoding="utf-8"))
    test.assertEqual((made["generator"], made["seconds"]), ("build/fixtures/say_fixture.py", 10.0), manifest)


def failing_replace(target):
    """os.replace, failing once with PermissionError where it would put a file at `target`.
    Returns the patch and the list it appends each injected failure to."""
    real, fired = os.replace, []

    def replace(src, dst, **kwargs):
        if not fired and os.fspath(dst) == os.fspath(target):
            fired.append(os.fspath(dst))
            raise PermissionError(13, "injected failure", os.fspath(dst))
        return real(src, dst, **kwargs)
    return mock.patch.object(say_fixture.os, "replace", replace), fired


class PublicationTest(unittest.TestCase):
    """The WAV and its manifest are published as one pair (fix round 1 of L35, B2 and B3):
    a failure at either output's final rename leaves the last run's pair byte for byte, or
    no pair where there was none, and no staging file; and a name given for one output
    never receives the other's bytes, whatever names the last staging scheme used."""

    LAST_WAV, LAST_MANIFEST = b"last run's audio", b'{"last": "run"}\n'
    setUp, main = CommandLineTest.setUp, CommandLineTest.main

    def test_a_failure_at_either_rename_keeps_the_last_pair_or_leaves_none(self):
        manifest = self.dir / "fixture.json"
        for existing in (True, False):
            for target in (manifest, self.wav):
                with self.subTest(existing=existing, failing=target.name):
                    for p in self.dir.iterdir():
                        p.unlink()
                    if existing:
                        self.wav.write_bytes(self.LAST_WAV)
                        manifest.write_bytes(self.LAST_MANIFEST)
                    patch, fired = failing_replace(target)
                    with patch:
                        code, stderr = self.main("--manifest", str(manifest))
                    self.assertEqual((code, fired), (2, [str(target)]), stderr)
                    self.assertIn("injected failure", stderr)
                    after = {p.name: p.read_bytes() for p in self.dir.iterdir()}
                    expected = {"fixture.wav": self.LAST_WAV, "fixture.json": self.LAST_MANIFEST}
                    self.assertEqual(after, expected if existing else {})

    def test_a_name_that_was_the_other_outputs_staging_name_gets_its_own_bytes(self):
        pairs = ((self.wav, self.dir / "fixture.wav.partial"),     # the WAV's staging name
                 (self.dir / "fixture.json.partial", self.dir / "fixture.json"))  # the manifest's
        for wav, manifest in pairs:
            for existing in (True, False):
                with self.subTest(out=wav.name, manifest=manifest.name, existing=existing):
                    for p in self.dir.iterdir():
                        p.unlink()
                    if existing:
                        wav.write_bytes(self.LAST_WAV)
                        manifest.write_bytes(self.LAST_MANIFEST)
                    stderr = io.StringIO()
                    with mock.patch.object(say_fixture, "SaySynth", return_value=FakeSay(VOICES)), \
                            contextlib.redirect_stderr(stderr):
                        code = say_fixture.main(["--out", str(wav), "--manifest", str(manifest), *REQUEST])
                    self.assertEqual(code, 0, stderr.getvalue())
                    assert_made(self, wav, manifest)
                    self.assertEqual(sorted(p.name for p in self.dir.iterdir()), sorted([wav.name, manifest.name]))

    def test_a_staging_name_drawn_equal_to_a_final_name_is_drawn_again(self):
        # The manifest's staging name is drawn second; the first draw for it names the WAV.
        for spelt in (".say_fixture-0123456789abcdef.partial", ".SAY_FIXTURE-0123456789ABCDEF.PARTIAL"):
            with self.subTest(out=spelt):
                for p in self.dir.iterdir():
                    p.unlink()
                wav, manifest = self.dir / spelt, self.dir / "fixture.json"
                draws = iter(["a" * 16, "0123456789abcdef", "b" * 16, "c" * 16])
                stderr = io.StringIO()
                with mock.patch.object(say_fixture, "SaySynth", return_value=FakeSay(VOICES)), \
                        mock.patch.object(say_fixture.secrets, "token_hex", lambda n: next(draws)), \
                        contextlib.redirect_stderr(stderr):
                    code = say_fixture.main(["--out", str(wav), "--manifest", str(manifest), *REQUEST])
                self.assertEqual(code, 0, stderr.getvalue())
                assert_made(self, wav, manifest)
                self.assertEqual(sorted(p.name for p in self.dir.iterdir()), sorted([wav.name, manifest.name]))


class SameFileSweepTest(unittest.TestCase):
    """Row 10: ``--manifest`` that names the same file as ``--out``, however it is spelt, is
    refused before anything is said; any other pair is made, with the WAV's bytes at the
    WAV's name, the manifest's at the manifest's and no staging file left (fix round 1, B3:
    the spellings include each output's staging name of the last scheme, in either
    direction, and a name shaped like the current ones). A seeded sweep of generated
    spellings, judged by the filesystem itself: the same file is the one where bytes written
    through the manifest's path are read back through the WAV's."""

    @staticmethod
    def same_on_disk(out, manifest):
        Path(out).write_bytes(b"wav")
        Path(manifest).write_bytes(b"manifest")
        return Path(out).read_bytes() == b"manifest"

    @classmethod
    def spell(cls, rng, folder, name, out_text):
        """(kind, out, manifest): `out_text` and a spelling of the manifest, or for
        "manifest-staging" a manifest name and, as the WAV's, the staging name the last
        scheme gave it."""
        kinds = ("same", "dot", "updown", "case", "nfd", "file-link", "folder-link", "hard-link",
                 "other-name", "other-folder", "relative", "wav-staging", "wav-staging-case",
                 "manifest-staging", "staging-shape")
        kind = rng.choice(kinds)
        if kind == "manifest-staging":
            manifest = folder / "fíxture.json"
            return kind, str(manifest) + ".partial", str(manifest)
        return kind, out_text, cls.spell_manifest(kind, folder, name, out_text)

    @staticmethod
    def spell_manifest(kind, folder, name, out_text):
        if kind == "wav-staging":
            return out_text + ".partial"
        if kind == "wav-staging-case":
            return str(folder / (name + ".partial").swapcase())
        if kind == "staging-shape":
            return str(folder / f".{name}.0123456789abcdef.partial")
        if kind == "same":
            return out_text
        if kind == "dot":
            return str(folder) + "/./" + name
        if kind == "updown":
            (folder / "zz").mkdir()
            return str(folder) + "/zz/../" + name
        if kind == "case":
            return str(folder / name.swapcase())
        if kind == "nfd":
            return str(folder / unicodedata.normalize("NFD", name))
        if kind == "file-link":
            (folder / "link.json").symlink_to(folder / name)
            return str(folder / "link.json")
        if kind == "folder-link":
            (folder.parent / "alias").symlink_to(folder)
            return str(folder.parent / "alias" / name)
        if kind == "hard-link":
            (folder / name).write_bytes(b"last run")
            os.link(folder / name, folder / "hard.json")
            return str(folder / "hard.json")
        if kind == "other-name":
            return str(folder / "fíxture.json")
        if kind == "other-folder":
            (folder.parent / "elsewhere").mkdir()
            return str(folder.parent / "elsewhere" / name)
        return os.path.relpath(folder / name)

    def test_the_same_file_under_any_spelling_is_refused_and_any_other_pair_is_made(self):
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        for seed in (0, 1, 2, random.SystemRandom().randrange(2 ** 32)):
            rng = random.Random(seed)
            for n in range(25):
                with tempfile.TemporaryDirectory() as tmp, self.subTest(seed=seed, n=n):
                    folder = Path(tmp).resolve() / "f"
                    folder.mkdir()
                    os.chdir(folder.parent)
                    name = "fíxture.wav"
                    kind, out, manifest = self.spell(rng, folder, name, str(folder / name))
                    files = lambda: [p for p in folder.iterdir() if p.is_file() and not p.is_symlink()]
                    snapshot = {p: p.read_bytes() for p in files()}
                    same = self.same_on_disk(out, manifest)
                    for p in files():   # undo the oracle's writes in place, so links survive
                        if p in snapshot:
                            p.write_bytes(snapshot[p])
                        else:
                            p.unlink()
                    if not same and rng.random() < 0.5:   # a last run's pair to replace
                        Path(out).write_bytes(b"last run's audio")
                        Path(manifest).write_bytes(b'{"last": "run"}')
                    finals = {Path(p).parent.resolve() / Path(p).name for p in (out, manifest)}
                    entries = lambda: {d / n for d in {folder, *(p.parent for p in finals)} for n in os.listdir(d)}
                    before = entries()
                    synth = FakeSay(VOICES)
                    stderr = io.StringIO()
                    with mock.patch.object(say_fixture, "SaySynth", return_value=synth), \
                            contextlib.redirect_stderr(stderr):
                        code = say_fixture.main(["--out", out, "--manifest", manifest, *REQUEST])
                    if same:
                        self.assertEqual((code, synth.calls), (2, []), (kind, manifest, stderr.getvalue()))
                        self.assertIn("same file", stderr.getvalue())
                    else:
                        self.assertEqual(code, 0, (kind, out, manifest, stderr.getvalue()))
                        assert_made(self, out, manifest, kind)
                        self.assertLessEqual(entries() - before, finals, (kind, out, manifest))


@unittest.skipUnless(shutil.which("say"), "macOS say is not on this host")
class RealSayTestVoicesTest(unittest.TestCase):
    """The real-``say`` test of ``test_say_fixture`` picks its voices itself (L01's deferred
    rows 9 and 17): it skips on a Mac with no voice of a language it needs, and it prefers a
    standard voice to the first listed one, which may be a slow novelty voice. Run here
    with the voice list replaced and the command line caught, so nothing is said."""

    def run_real_say_test(self, installed):
        from tests import test_say_fixture
        commands = []

        def caught(command, **kwargs):
            commands.append(command)
            raise unittest.SkipTest("command line caught")
        test = test_say_fixture.SayFixtureTest("test_the_command_line_makes_a_fixture_with_the_real_say")
        result = unittest.TestResult()
        with mock.patch.object(say_fixture.SaySynth, "voices", return_value=installed), \
                mock.patch.object(test_say_fixture.subprocess, "run", caught):
            test.run(result)
        return result, commands

    def test_it_skips_where_no_voice_of_a_language_is_installed(self):
        result, commands = self.run_real_say_test({"Voice A": "en_US"})
        self.assertEqual((len(result.errors), len(result.failures), len(result.skipped)), (0, 0, 1),
                         result.errors)
        self.assertEqual(commands, [])

    def test_it_prefers_a_standard_voice_to_the_first_listed_one(self):
        installed = {"Albert": "en_US", "Bad News": "en_US", "Samantha": "en_US",
                     "Eddy (Spanish (Spain))": "es_ES", "Paulina (Spanish (Mexico))": "es_MX"}
        _, (command,) = self.run_real_say_test(installed)
        self.assertIn("Samantha:en", command)
        self.assertIn("Paulina (Spanish (Mexico)):es", command)


if __name__ == "__main__":
    unittest.main()
