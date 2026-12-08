"""build/: every call into the launcher's compare is listed with the test that holds it (FADV-1).

A folder reaches ``_within`` (and through it the disk compare, ``disk_bounds``) only by the
calls listed here, found by reading every module under ``build/``: the compare itself,
``_normal``, ``checked_folder``, ``checked_output``, ``scratch_env`` and ``disk_bounds``'s
``within``, ``same``, ``lies_in`` and their ``_given`` (the allow checks, RG4-1), and
``row_in``, which calls ``lies_in`` for a store row (RG5-1). Each is listed with the test that
runs alternate spellings (``/.vol``, ``/.nofollow``, ``/.resolve/1``) through it. A new caller, or one gone, fails
here until it is listed with its test.
"""
import ast
import collections
import importlib
import unittest
from pathlib import Path

BUILD = Path(__file__).resolve().parents[2] / "build"
NAMES = {"_within", "_normal", "checked_folder", "checked_output", "scratch_env", "within", "same", "lies_in", "_given", "row_in"}
DISK, EXPORT = "tests.test_run_scratch_disk", "tests.test_run_scratch_export"
ALLOW = "tests.test_run_scratch_allow"
SMOKE = "tests.test_smoke_memory_disk.OptionsByAnotherSpellingTest"

# (file, the function the call is in, what it calls): (how many such calls, the test that holds them)
CALLERS = {
    ("run_scratch.py", "_check_folder", "_within"): (1, f"{DISK}.EverySourceEveryFormTest"),  # V1's home
    ("run_scratch.py", "_check_off_cache", "_within"): (1, f"{DISK}.EverySourceEveryFormTest"),  # the cache
    ("run_scratch.py", "_check_link", "_within"): (2, f"{DISK}.EverySourceEveryFormTest"),  # a link in a walk
    ("run_scratch.py", "_check_links", "_within"): (1, f"{DISK}.RootAboveByAnotherSpellingTest"),  # row 28
    ("run_scratch.py", "_check_store", "disk_bounds.row_in"): (1, f"{ALLOW}.StoreRowsAsGivenTest"),  # row 13
    ("run_scratch.py", "_within", "disk_bounds.within"): (1, "tests.test_run_scratch_paths.PathSweepTest"),
    ("run_scratch.py", "checked_folder", "_normal"): (1, "tests.test_run_scratch_nul.NulIsRefusedTest"),
    # the home, the export folder, the cache (HF_HUB_CACHE, --hf-cache), the saved transcripts_dir, the watch folders
    ("run_scratch.py", "scratch_env", "checked_folder"): (5, f"{DISK}.EverySourceEveryFormTest"),
    ("run_scratch.py", "scratch_env", "disk_bounds.same"): (1, f"{EXPORT}.TheScratchFolderPassesTest"),
    ("run_scratch.py", "checked_output", "checked_folder"): (1, f"{DISK}.OutputFileByAnotherSpellingTest"),
    ("run_scratch.py", "main", "scratch_env"): (1, f"{EXPORT}.AnotherFolderIsRefusedTest"),
    ("disk_bounds.py", "same", "_given"): (2, f"{ALLOW}.SavedExportFolderAsGivenTest"),
    ("disk_bounds.py", "lies_in", "_given"): (2, f"{DISK}.StoreRowsByAnotherSpellingTest"),
    ("disk_bounds.py", "row_in", "lies_in"): (2, f"{ALLOW}.StoreRowsAsGivenTest"),  # RG5-1; its folder, RG7-1
    ("memory_home.py", "checked", "run_scratch.scratch_env"): (1, SMOKE),
    ("smoke_memory.py", "run", "run_scratch.checked_output"): (1, SMOKE),
    ("smoke_memory.py", "main", "run_scratch.checked_output"): (1, SMOKE),
    # the tools' --home and --transcripts (or their state folders) become the two variables
    ("smoke_app.py", "main", "run_scratch.scratch_env"): (1, f"{DISK}.EverySourceEveryFormTest"),
    ("smoke_trash.py", "run", "run_scratch.scratch_env"): (1, f"{DISK}.EverySourceEveryFormTest"),
    ("smoke_engine.py", "run", "run_scratch.scratch_env"): (1, f"{DISK}.EverySourceEveryFormTest"),
    ("smoke_engine.py", "run", "run_scratch.checked_output"): (1, f"{DISK}.EverySourceEveryFormTest"),  # beside the home
}


def callers() -> dict:
    found = collections.Counter()
    for path in sorted(BUILD.rglob("*.py")):
        def walk(node, function):
            for child in ast.iter_child_nodes(node):
                inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
                if isinstance(child, ast.Call):
                    call = child.func
                    if isinstance(call, ast.Name) and call.id in NAMES:
                        found[(str(path.relative_to(BUILD)), inner, call.id)] += 1
                    elif (isinstance(call, ast.Attribute) and isinstance(call.value, ast.Name)
                          and call.value.id in ("run_scratch", "disk_bounds") and call.attr in NAMES):
                        found[(str(path.relative_to(BUILD)), inner, f"{call.value.id}.{call.attr}")] += 1
                walk(child, inner)
        walk(ast.parse(path.read_text(encoding="utf-8")), "<module>")
    return dict(found)


class CallersTest(unittest.TestCase):
    def test_every_caller_is_listed_with_its_test(self):
        self.assertEqual(callers(), {caller: count for caller, (count, _) in CALLERS.items()})

    def test_each_listed_test_exists(self):
        for caller, (_, test) in CALLERS.items():
            module, name = test.rsplit(".", 1)
            with self.subTest(caller=caller):
                self.assertTrue(hasattr(importlib.import_module(module), name), test)


if __name__ == "__main__":
    unittest.main()
