"""SAT-20: scripts/check_frozen_paths.sh, run against throwaway git repositories.

Each test builds a small repository in a temporary folder with the frozen layout
of spec section 5, copies the checked-in script into it, commits a change and
reads what the script prints. The script's contract: arguments base and head;
nothing on stdout and exit 0 when the range is clean; one line per finding and
exit 1 otherwise; exit 2 when it cannot run.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_frozen_paths.sh"

# Sizes at 5a743e6 (plan 5.2 item 2).
WORKER = ("core/escuchito_core/worker.py", 26692)
TRANSCRIBE = ("core/escuchito_core/pipeline/transcribe.py", 24918)
FRONT_END = (
    ("shell/ui/app.js", 117714),
    ("shell/ui/styles.css", 56896),
    ("shell/ui/resources/en.js", 31472),
    ("shell/ui/resources/es.js", 34637),
)
SMALL_FILES = (
    "core/escuchito_core/capture/mic.py",
    "core/escuchito_core/capture/resample.py",
    "core/escuchito_core/capture/device_sync/pipeline.py",
    "core/escuchito_core/pipeline/publish.py",
    "core/escuchito_core/supervisor.py",
    "core/escuchito_core/empty_service.py",
    "core/escuchito_core/recognition_service.py",
    "core/escuchito_core/startup.py",
    "core/escuchito_core/commands.py",
    "core/escuchito_core/runtime.py",
    "core/escuchito_core/fs_durability.py",
    "core/escuchito_core/app_service.py",
)


# Plan 5.2 item 1's frozen paths, one file each (a folder by a file inside it), written out
# here rather than read from the script, so a mistyped path in the script fails a subtest.
FROZEN_FILES = (
    "core/escuchito_core/capture/mic.py",
    "core/escuchito_core/capture/device_sync/pipeline.py",
    "core/escuchito_core/pipeline/publish.py",
    "core/escuchito_core/supervisor.py",
    "core/escuchito_core/empty_service.py",
    "core/escuchito_core/recognition_service.py",
    "core/escuchito_core/startup.py",
    "core/escuchito_core/commands.py",
    "core/escuchito_core/runtime.py",
    "core/escuchito_core/fs_durability.py",
)


class FrozenPathsRepo:
    """A throwaway repository holding the frozen layout and the script."""

    def __init__(self, root: Path):
        self.root = root
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.git("init", "-q", "-b", "main")
        for rel in SMALL_FILES:
            self.write(rel, "x = 1\n")
        for rel, size in (WORKER, TRANSCRIBE) + FRONT_END:
            self.write(rel, "x" * size)
        script = root / "scripts" / "check_frozen_paths.sh"
        script.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SCRIPT, script)
        self.base = self.commit("base")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def check(self, base: str, head: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", "scripts/check_frozen_paths.sh", base, head], cwd=self.root,
                              env=self.env, capture_output=True, text=True, timeout=60)


class CheckFrozenPathsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = FrozenPathsRepo(Path(tmp.name))

    def assertClean(self, result):
        self.assertEqual((result.stdout, result.returncode), ("", 0), result.stderr)

    def assertFindings(self, result, count):
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), count, result.stdout)
        self.assertEqual(result.returncode, 1, result.stderr)
        return lines

    def test_a_range_that_changes_nothing_frozen_prints_nothing(self):
        self.repo.write("core/escuchito_core/app_service.py", "x = 2\n")
        self.repo.write("core/escuchito_core/new_module.py", "y = 1\n")
        head = self.repo.commit("change unfrozen files")
        self.assertClean(self.repo.check(self.repo.base, head))

    def test_a_change_to_one_frozen_file_prints_one_line_naming_it(self):
        self.repo.write("core/escuchito_core/supervisor.py", "x = 2\n")
        head = self.repo.commit("touch a frozen file")
        [line] = self.assertFindings(self.repo.check(self.repo.base, head), 1)
        self.assertIn("core/escuchito_core/supervisor.py", line)

    def test_a_file_deep_inside_a_frozen_folder_is_frozen(self):
        self.repo.write("core/escuchito_core/capture/device_sync/pipeline.py", "x = 2\n")
        head = self.repo.commit("touch a nested frozen file")
        [line] = self.assertFindings(self.repo.check(self.repo.base, head), 1)
        self.assertIn("capture/device_sync/pipeline.py", line)

    def test_a_new_file_in_a_frozen_folder_is_reported(self):
        # The plan adds no file under capture/ or pipeline/ (plan 5.2 item 1).
        self.repo.write("core/escuchito_core/pipeline/extra.py", "y = 1\n")
        head = self.repo.commit("add beside a frozen file")
        [line] = self.assertFindings(self.repo.check(self.repo.base, head), 1)
        self.assertIn("core/escuchito_core/pipeline/extra.py", line)

    def test_a_deleted_frozen_file_is_reported(self):
        (self.repo.root / "core/escuchito_core/runtime.py").unlink()
        head = self.repo.commit("delete a frozen file")
        [line] = self.assertFindings(self.repo.check(self.repo.base, head), 1)
        self.assertIn("core/escuchito_core/runtime.py", line)

    def test_resample_and_transcribe_are_not_frozen(self):
        self.repo.write("core/escuchito_core/capture/resample.py", "x = 2\n")
        self.repo.write(TRANSCRIBE[0], "x" * (TRANSCRIBE[1] - 10))
        head = self.repo.commit("change the two open files")
        self.assertClean(self.repo.check(self.repo.base, head))

    def test_each_changed_frozen_file_has_its_own_line(self):
        self.repo.write("core/escuchito_core/commands.py", "x = 2\n")
        self.repo.write("core/escuchito_core/capture/mic.py", "x = 2\n")
        head = self.repo.commit("touch two frozen files")
        self.assertFindings(self.repo.check(self.repo.base, head), 2)

    def test_worker_and_transcribe_at_their_baselines_print_nothing(self):
        self.repo.write("core/escuchito_core/app_service.py", "x = 3\n")
        head = self.repo.commit("baselines untouched")
        self.assertClean(self.repo.check(self.repo.base, head))

    def test_worker_or_transcribe_over_its_baseline_prints_a_line_each(self):
        for rel, size in (WORKER, TRANSCRIBE):
            self.repo.write(rel, "x" * (size + 1))
        head = self.repo.commit("grow both")
        lines = self.assertFindings(self.repo.check(self.repo.base, head), 2)
        self.assertIn(f"{WORKER[0]} is {WORKER[1] + 1} bytes, over its baseline of {WORKER[1]}", lines[0])
        self.assertIn(f"{TRANSCRIBE[0]} is {TRANSCRIBE[1] + 1} bytes, over its baseline of {TRANSCRIBE[1]}",
                      lines[1])

    def test_a_front_end_baseline_file_that_grew_prints_a_line(self):
        rel, size = FRONT_END[2]
        self.repo.write(rel, "x" * (size + 5))
        head = self.repo.commit("grow a language file")
        [line] = self.assertFindings(self.repo.check(self.repo.base, head), 1)
        self.assertIn(f"{rel} is {size + 5} bytes, over its baseline of {size}", line)

    def test_front_end_baseline_files_that_shrank_or_went_print_nothing(self):
        self.repo.write(FRONT_END[0][0], "x" * 10)
        (self.repo.root / FRONT_END[1][0]).unlink()
        (self.repo.root / WORKER[0]).unlink()
        head = self.repo.commit("shrink and remove")
        self.assertClean(self.repo.check(self.repo.base, head))

    def test_each_frozen_file_alone_prints_one_line_naming_it(self):
        # L01's deferred row 5: the script's whole list, one subtest per frozen file.
        for rel in FROZEN_FILES:
            with self.subTest(path=rel):
                self.repo.write(rel, "x = 2\n")
                head = self.repo.commit(f"touch {rel}")
                [line] = self.assertFindings(self.repo.check(self.repo.base, head), 1)
                self.assertEqual(line, f"frozen path changed: {rel} (+1 -1)")
                self.repo.write(rel, "x = 1\n")
                self.repo.commit(f"restore {rel}")

    def test_each_baseline_file_alone_grown_by_one_byte_prints_one_line(self):
        for rel, size in (WORKER, TRANSCRIBE) + FRONT_END:
            with self.subTest(path=rel):
                self.repo.write(rel, "x" * (size + 1))
                head = self.repo.commit(f"grow {rel}")
                [line] = self.assertFindings(self.repo.check(self.repo.base, head), 1)
                self.assertEqual(line, f"size over baseline: {rel} is {size + 1} bytes, over its baseline of {size}")
                self.repo.write(rel, "x" * size)
                self.repo.commit(f"restore {rel}")

    def test_a_baseline_path_missing_at_the_base_fails_loudly(self):
        # A mistyped baseline path would otherwise pass silently: it is missing at the base.
        for rel, _ in (WORKER,) + FRONT_END[1:2]:
            with self.subTest(path=rel):
                (self.repo.root / rel).unlink()
                base = self.repo.commit(f"a base without {rel}")
                result = self.repo.check(base, base)
                self.assertEqual((result.stdout, result.returncode), ("", 2))
                self.assertIn(rel, result.stderr)
                self.repo.write(rel, "x" * dict((WORKER,) + FRONT_END)[rel])
                self.repo.commit(f"restore {rel}")

    def test_a_baseline_file_that_cannot_be_read_at_head_fails_loudly(self):
        # L01's deferred row 15: a damaged object store fails the check, never skips the file.
        rel, size = FRONT_END[0]
        self.repo.write(rel, "y" * (size - 1))
        head = self.repo.commit("a blob only the head holds")
        blob = self.repo.git("rev-parse", f"{head}:{rel}")
        (self.repo.root / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        result = self.repo.check(self.repo.base, head)
        self.assertEqual((result.stdout, result.returncode), ("", 2))
        self.assertIn(rel, result.stderr)

    def test_sizes_are_read_at_head_not_from_the_working_tree(self):
        head = self.repo.commit("nothing")
        self.repo.write(WORKER[0], "x" * (WORKER[1] + 100))  # uncommitted
        self.assertClean(self.repo.check(self.repo.base, head))

    def test_an_unknown_ref_fails_loudly_and_prints_no_finding(self):
        for base, head in (("no-such-ref", "HEAD"), (self.repo.base, "no-such-ref")):
            result = self.repo.check(base, head)
            self.assertEqual((result.stdout, result.returncode), ("", 2))
            self.assertIn("no-such-ref", result.stderr)

    def test_a_wrong_argument_count_fails_with_usage(self):
        result = subprocess.run(["bash", "scripts/check_frozen_paths.sh", "HEAD"], cwd=self.repo.root,
                                env=self.repo.env, capture_output=True, text=True, timeout=60)
        self.assertEqual((result.stdout, result.returncode), ("", 2))
        self.assertIn("usage", result.stderr)


if __name__ == "__main__":
    unittest.main()
