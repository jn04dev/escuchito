"""build/run_scratch.py: every folder the launcher accepts is checked the same way (TH-1, ADV-2).

A folder reaches the launcher from seven sources: the two environment folders, the model
cache (by ``HF_HUB_CACHE`` or ``--hf-cache``), the ``transcripts_dir`` and the watch
folders saved in the scratch home's ``settings.json`` (the saved export folder beats the
variable, plan 5.1), and a place a scratch tool writes (``checked_output``). One table
runs each source against the same places: at, under, above and beside the shared model
cache (under ``$HOME`` and under the account's home, which differ here), each protected
path and V1's home, and a scratch folder holding a link to one of them. Every place but
the ones beside and a plain scratch folder is refused (from the saved ``transcripts_dir``
every place is, since none is the scratch export folder, ruling R29-7), and a folder above a protected
path or the cache is refused before its walk lists anything in them.

The account's home and ``$HOME`` are stand-ins in the test's folder, so no folder walked
is the machine's own cache; the defaults are injected through the guard's seam.
"""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from tests.test_run_scratch import LauncherCase, run_scratch

SOURCES = ("ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR", "HF_HUB_CACHE", "--hf-cache", "saved transcripts_dir",
           "saved watch folder", "checked_output")


class EverySourceCase(LauncherCase):
    def setUp(self):
        super().setUp()
        self.account, self.home_var = self.tmp / "account", self.tmp / "homevar"
        for patch in (mock.patch.dict(os.environ, {"HOME": str(self.home_var)}),
                      mock.patch.object(run_scratch, "_account", lambda: self.account)):
            patch.start()
            self.addCleanup(patch.stop)
        self.caches = [base / ".cache" / "huggingface" / "hub" for base in (self.home_var, self.account)]
        for folder in (*self.caches, self.default_home / "logs", self.default_transcripts / "inbox", self.v1_home):
            folder.mkdir(parents=True)
        for cache in self.caches:
            (cache / "models--x").mkdir()
        self.protected = [*self.caches, self.default_home, self.default_transcripts, self.v1_home]
        self.listed = []
        real_scandir = os.scandir

        def scandir(path):
            self.listed.append(Path(path).resolve())
            return real_scandir(path)
        patch = mock.patch.object(os, "scandir", scandir)
        patch.start()
        self.addCleanup(patch.stop)

    def places(self):
        """Each place, and whether it is refused."""
        scratch = self.tmp / "scratch"
        linked = {}
        for name, target in (("to-cache", self.caches[1]), ("to-home", self.default_home),
                             ("to-v1", self.v1_home), ("to-cache-holder", self.caches[0].parent)):
            folder = scratch / f"links-{name}"
            folder.mkdir(parents=True, exist_ok=True)
            if not (folder / "link").is_symlink():
                (folder / "link").symlink_to(target)
            linked[f"holds a link {name}"] = folder
        table = {"a plain scratch folder": (scratch / "fresh", False)}
        for i, cache in enumerate(self.caches):
            table.update({f"cache {i}": (cache, True), f"under cache {i}": (cache / "models--x", True),
                          f"above cache {i}": (cache.parent, True), f"two above cache {i}": (cache.parent.parent, True),
                          f"beside cache {i}": (cache.parent / "hub-scratch", False)})
        for name, path in (("default home", self.default_home), ("default transcripts", self.default_transcripts),
                           ("V1 home", self.v1_home)):
            table.update({name: (path, True), f"under {name}": (path / "deeper", True),
                          f"above {name}": (path.parent, True),
                          f"beside {name}": (path.parent / (path.name + "-scratch"), False)})
        table.update({place: (folder, True) for place, folder in linked.items()})
        return table

    def run_source(self, source, folder):
        """``scratch_env`` (or ``checked_output``) with ``folder`` given by ``source``."""
        env = self.env()
        if source == "checked_output":
            return run_scratch.checked_output("--out", str(folder))
        if source in ("ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR", "HF_HUB_CACHE"):
            env[source] = str(folder)
            return run_scratch.scratch_env(env)
        if source == "--hf-cache":
            env.pop("HF_HUB_CACHE")
            return run_scratch.scratch_env(env, hf_cache=str(folder))
        self.home.mkdir(parents=True, exist_ok=True)
        key, value = (("transcripts_dir", str(folder)) if source == "saved transcripts_dir"
                      else ("watch_folders", [str(folder)]))
        (self.home / "settings.json").write_text(json.dumps({key: value}))
        try:
            return run_scratch.scratch_env(env)
        finally:
            (self.home / "settings.json").unlink()

    def listed_inside(self):
        keys = [p.resolve().parts for p in self.protected]
        return [p for p in self.listed if any(p.parts[:len(k)] == k for k in keys)]


class EverySourceTableTest(EverySourceCase):
    def test_every_source_against_every_place(self):
        for place, (folder, refused) in self.places().items():
            for source in SOURCES:
                self.listed.clear()
                with self.subTest(source=source, place=place):
                    try:
                        self.run_source(source, folder)
                        got = False
                    except run_scratch.Refused:
                        got = True
                    self.assertEqual(got, refused or source == "saved transcripts_dir")  # R29-7
                    self.assertEqual(self.listed_inside(), [], "a protected folder or the cache was listed")


if __name__ == "__main__":
    unittest.main()
