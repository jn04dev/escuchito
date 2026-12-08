"""build/bundle_check.py: a folder link inside the tree is checked as what it exposes (ADV-3, code-review 5).

The frozen core imports through a folder link as through a folder: with ``_internal ->
payload``, ``payload/requests.py`` is the module ``requests``. So a folder link that stays
inside the checked tree is walked under its own name, and every file it exposes is
checked at that path too (deferred L14 row 18's promise: "an internal link checked as
what it exposes"). A folder link to a folder that holds it would expose endless names
(a cycle), so it is refused, not walked. Held by ADV-3's and code-review 5's trees as
negative controls, and by a seeded sweep of trees with file and folder links inside and
outside ``_internal`` (pinned seeds and a fresh one, printed), against an oracle that
names each file by the path the frozen core would import it from.
"""
import os
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.test_bundle_check import CLEAN_MODULES, bundle_check
from tests.test_run_scratch_roots import SEEDS, _fresh_seed

REMOVED_TOPS = {"requests", "regex"}  # two of REM-4's packages, by import name
MODULE_SUFFIXES = (".py", ".pyc", ".so")


class LinkTree(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name)
        self.core = self.top / "core"
        self.put("escuchito-core")

    def put(self, rel, data=b"code"):
        path = self.core / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def link(self, rel, target):
        path = self.core / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(os.path.relpath(self.core / target, path.parent))

    def problems(self):
        return bundle_check.problems(self.core, models=[], modules=CLEAN_MODULES)


class FolderLinkTest(LinkTree):
    def test_adv3_internal_linked_to_a_payload_holding_a_removed_module_is_refused(self):
        self.put("payload/requests.py")
        self.link("_internal", "payload")
        found = self.problems()
        self.assertTrue(any(line.startswith("_internal/requests.py") for line in found), found)

    def test_code_review_5_a_lib_dynload_link_to_a_folder_outside_internal_is_refused(self):
        self.put("_internal/numpy/__init__.py")
        self.put("stash/regex.cpython-312-darwin.so")
        self.link("_internal/python3.12/lib-dynload", "stash")
        found = self.problems()
        self.assertTrue(any("lib-dynload/regex.cpython-312-darwin.so" in line for line in found), found)

    def test_a_folder_link_to_a_clean_folder_passes(self):
        self.put("_internal/Python.framework/Versions/3.12/Python")
        self.link("_internal/Python.framework/Versions/Current", "_internal/Python.framework/Versions/3.12")
        self.link("_internal/Python.framework/Python", "_internal/Python.framework/Versions/Current/Python")
        self.assertEqual(self.problems(), [])

    def test_a_folder_link_to_its_own_ancestor_is_refused_and_the_walk_ends(self):
        self.put("_internal/numpy/__init__.py")
        self.link("_internal/numpy/up", "_internal")
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("_internal/numpy/up", found[0])

    def test_two_folder_links_into_each_other_are_refused_and_the_walk_ends(self):
        self.put("_internal/a/x.py")
        self.put("_internal/b/y.py")
        self.link("_internal/a/to-b", "_internal/b")
        self.link("_internal/b/to-a", "_internal/a")
        self.assertTrue(self.problems())

    def test_internal_linked_to_the_tree_itself_cannot_hide_a_module_at_the_top(self):
        self.put("requests.py")
        self.link("_internal", ".")
        self.assertTrue(self.problems())


def _imported_as_removed(parts):
    """Whether the frozen core would import the file at ``parts`` (relative to the core) as
    a module of a removed package: a module file below ``_internal``, its top name read
    after the last ``lib-dynload`` folder below it."""
    if "_internal" not in parts[:-1] or not parts[-1].endswith(MODULE_SUFFIXES):
        return False
    below = list(parts[parts.index("_internal") + 1:])
    while "lib-dynload" in below[:-1]:
        below = below[below.index("lib-dynload") + 1:]
    top = below[0] if len(below) > 1 else below[0].split(".", 1)[0]
    return top in REMOVED_TOPS


class LinkSweepTest(LinkTree):
    STASHES = (("payload",), ("_internal", "vendor"), ("..", "outside"))
    FILES = (("requests.py",), ("regex.cpython-312-darwin.so",), ("clean.py",), ("clean.cpython-312-darwin.so",),
             ("notes.txt",), ("requests", "__init__.py"), ("cleanpkg", "__init__.py"))
    LINKS = (("_internal",), ("_internal", "python3.12", "lib-dynload"), ("_internal", "extra"), ("other", "mirror"),
             ("_internal", "file"))

    def test_a_generated_sweep_of_trees(self):
        """Oracle: refused when the link leads out of the tree, or a cycle is made, or the
        stash's file is imported as a removed package's module by its own path or by the
        path the link gives it."""
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(60):
                for child in self.top.iterdir():
                    shutil.rmtree(child)
                self.put("escuchito-core")
                stash, file, link = rng.choice(self.STASHES), rng.choice(self.FILES), rng.choice(self.LINKS)
                if link == ("_internal",) and stash[0] == "_internal":
                    stash = ("payload",)
                if link != ("_internal",):
                    self.put("_internal/numpy/__init__.py")
                self.put("/".join(stash + file))
                if link == ("_internal", "file"):  # a link named for the file, or for its package's folder
                    link_at, target, logical = ("_internal",) + file[:1], stash + file[:1], ("_internal",) + file
                else:  # a folder link to the stash
                    link_at, target, logical = link, stash, link + file
                self.link("/".join(link_at), "/".join(target))
                cycle = rng.random() < 0.15 and link != ("_internal",)
                if cycle:
                    self.link("_internal/numpy/back", "_internal")
                out = stash[0] == ".."
                expected = (out or cycle or (not out and _imported_as_removed(stash + file))
                            or _imported_as_removed(logical))
                with self.subTest(seed=seed, stash=stash, file=file, link=link, cycle=cycle):
                    self.assertEqual(bool(self.problems()), expected, self.problems())


if __name__ == "__main__":
    unittest.main()
