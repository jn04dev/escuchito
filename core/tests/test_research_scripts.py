"""The research scripts under ``build/research`` start with only the inputs they use (lane
L24's deferred rows 1 to 3).

They are records of what was measured and are not shipped; these tests run none of their
measurements. A runner's jobs go to a fake ``python`` under a scratch probe folder, which
writes each command line it is given to a log and does nothing else.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RESEARCH = Path(__file__).resolve().parents[2] / "build" / "research"
FAKE_PYTHON = '#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done >> "$FAKE_LOG"\necho "<end>" >> "$FAKE_LOG"\n'
VARIABLES = ("RESEARCH_PROBE_DIR", "RESEARCH_FIELD_DIR", "RESEARCH_MEETING_WAV", "RESEARCH_MEMO_WAV",
             "RESEARCH_MEETING_VTT", "RESEARCH_APP_PYTHON", "RESEARCH_APP_SRC", "RESEARCH_PLAYWRIGHT")


class ResearchCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.probe = self.root / "probe"
        python = self.probe / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(FAKE_PYTHON)
        python.chmod(0o755)
        self.log = self.root / "fake.log"
        for folder in ("results/engine/meta", "results/engine/logs", "results/speaker/meta",
                       "results/speaker/logs"):
            (self.probe / folder).mkdir(parents=True)

    def env(self, **values):
        env = {k: v for k, v in os.environ.items() if k not in VARIABLES}
        env.update(FAKE_LOG=str(self.log), RESEARCH_PROBE_DIR=str(self.probe), **values)
        return env

    def commands(self):
        """Each command line the fake python was given, as a list of its arguments."""
        if not self.log.exists():
            return []
        text = self.log.read_text().split("<end>\n")
        return [chunk.splitlines() for chunk in text if chunk]


class VariablesReadWhereUsedTest(ResearchCase):
    """Row 1: a script that does not use the field folder starts without it."""

    def import_alone(self, folder, module):
        code = f"import sys; sys.path.insert(0, {str(RESEARCH / folder)!r}); import {module}"
        return subprocess.run([sys.executable, "-c", code], env=self.env(), capture_output=True,
                              text=True, timeout=120)

    def test_the_shared_speaker_module_imports_without_the_field_folder(self):
        done = self.import_alone("speaker", "spk_common")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_engine_scorer_imports_without_the_field_folder(self):
        done = self.import_alone("engine", "score")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_language_runs_need_no_app_and_no_meeting_inputs(self):
        memo = self.root / "memo.wav"
        done = subprocess.run(["/bin/bash", str(RESEARCH / "engine" / "run_all.sh"), "langid"],
                              env=self.env(RESEARCH_FIELD_DIR=str(self.root / "field"),
                                           RESEARCH_MEMO_WAV=str(memo)),
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        runs = [c for c in self.commands() if any(a.endswith("run_langid.py") for a in c)]
        self.assertEqual(len(runs), 2, self.commands())
        self.assertIn(str(memo), runs[1])

    def test_a_runner_stops_before_its_first_job_when_an_input_it_uses_is_unset(self):
        for script, args in ((RESEARCH / "speaker" / "spk_chain2.sh", ()),
                             (RESEARCH / "engine" / "run_all.sh", ("langid", "W-mlx"))):
            with self.subTest(script=script.name):
                self.log.unlink(missing_ok=True)
                env = self.env() if script.name == "spk_chain2.sh" else self.env(
                    RESEARCH_FIELD_DIR=str(self.root / "field"), RESEARCH_MEMO_WAV="memo.wav")
                done = subprocess.run(["/bin/bash", str(script), *args], env=env, capture_output=True,
                                      text=True, timeout=120)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("(README.md)", done.stderr)
                self.assertEqual(self.commands(), [])


@unittest.skipUnless(shutil.which("node"), "node is not on this host")
class ListeningCheckUsageTest(ResearchCase):
    """Row 2: the listening page check names its inputs, and exits 2, when one is missing."""

    def test_a_missing_input_prints_the_usage_line_and_exits_2(self):
        script = RESEARCH / "engine" / "listening_check.mjs"
        page = self.root / "index.html"
        page.write_text("<html></html>")
        for env, args in ((self.env(), (str(page),)),
                          (self.env(RESEARCH_PLAYWRIGHT=str(self.root / "index.mjs")), ())):
            with self.subTest(args=args):
                done = subprocess.run([shutil.which("node"), str(script), *args], env=env,
                                      capture_output=True, text=True, timeout=120)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn("Usage: RESEARCH_PLAYWRIGHT=", done.stderr)


class PathsWithSpacesTest(ResearchCase):
    """Row 3: the speaker runners pass their own folder's paths, and the probe folder's, as
    whole arguments, so a checkout or a probe folder whose path has a space works."""

    def setUp(self):
        super().setUp()
        spaced = self.root / "a checkout" / "research"
        for folder in ("speaker", "engine"):
            shutil.copytree(RESEARCH / folder, spaced / folder)
        self.speaker = spaced / "speaker"
        self.measure = str(spaced / "speaker" / ".." / "engine" / "measure.py")
        probe = self.root / "a probe"
        self.probe.rename(probe)
        self.probe = probe

    def run_script(self, name, *args):
        return subprocess.run(["/bin/bash", str(self.speaker / name), *args], capture_output=True, text=True,
                              env=self.env(RESEARCH_FIELD_DIR=str(self.root / "a field")), timeout=120)

    def test_the_queue_passes_each_path_whole(self):
        done = self.run_script("spk_run_queue.sh", "S-sort:pilot", "S-pya-3ds:field-B")
        self.assertEqual(done.returncode, 0, done.stderr)
        (sort, pya) = self.commands()
        self.assertEqual(sort[:2], ["-I", self.measure])
        self.assertIn(str(self.speaker / "spk_run_sortformer.py"), sort)
        self.assertIn(str(self.probe / "pilot" / "B-580-880.wav"), sort)
        self.assertIn(str(self.speaker / "spk_run_pyannote.py"), pya)
        self.assertIn(str(self.root / "a field" / "session-B" / "session-B.wav"), pya)

    def test_the_chain_passes_each_path_whole(self):
        for folder in ("voiceprints", "voiceprints-pilot"):
            (self.probe / "results" / "speaker" / folder).mkdir(exist_ok=True)
        done = self.run_script("spk_chain2.sh")
        self.assertEqual(done.returncode, 0, done.stderr)
        first = self.commands()[0]
        self.assertEqual(first[:2], ["-I", self.measure])
        self.assertIn(str(self.speaker / "spk_voiceprints.py"), first)
        self.assertGreater(len(self.commands()), 3)  # the queue it starts ran too


if __name__ == "__main__":
    unittest.main()
