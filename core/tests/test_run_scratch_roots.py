"""build/run_scratch.py: roots that hold a protected path or lie in the shared model cache.

A folder ``run_scratch`` walks (the home, the export folder, the cache, a place a tool
writes) that holds a protected path or V1's home is refused before the walk, so the walk
never lists a real home (deferred L14 row 28). The home and the export folder are also
refused at or under the real shared model cache (row 23). Each rule is held by a seeded
sweep of generated spellings against an oracle written here (pinned seeds and a fresh one,
printed). The defaults are injected through the guard's seam, as in ``test_run_scratch``.
"""
import os
import random
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.models import store
from tests.test_run_scratch import LauncherCase, run_scratch

SEEDS = (0, 1, 2)


def _fresh_seed():
    seed = random.SystemRandom().randrange(2 ** 32)
    print(f"sweep seeds {SEEDS} and fresh {seed}")
    return seed


def _respell(rng, parts, detour=True):
    """The same folder written another way: any letter's case changed, a ``detour/..`` step
    added (``detour`` must then exist where it is added)."""
    out = []
    for part in parts:
        if rng.random() < 0.3:
            part = "".join(c.upper() if rng.random() < 0.5 else c.lower() for c in part)
        if detour and rng.random() < 0.15:
            out += ["detour", ".."]
        out.append(part)
    return out


def _key(parts):
    return [p.casefold() for p in parts]


class HoldingRootTest(LauncherCase):
    def setUp(self):
        super().setUp()
        for folder in (self.default_home / "logs", self.default_transcripts / "inbox", self.v1_home):
            folder.mkdir(parents=True)
        (self.tmp / "detour").mkdir()
        self.protected = [self.default_home, self.default_transcripts, self.v1_home]
        self.listed = []
        real_scandir = os.scandir

        def scandir(path):
            self.listed.append(Path(path))
            return real_scandir(path)
        patch = mock.patch.object(os, "scandir", scandir)
        patch.start()
        self.addCleanup(patch.stop)

    def listed_a_protected_folder(self):
        keys = [_key(p.parts) for p in self.protected]
        return [p for p in self.listed if any(_key(p.parts)[:len(k)] == k for k in keys)]

    def test_an_export_folder_holding_the_default_home_is_refused_before_its_walk(self):
        self.assertRefused(self.env(ESCUCHITO_TRANSCRIPTS_DIR=str(self.tmp / "Real")), "ESCUCHITO_TRANSCRIPTS_DIR",
                           str(self.default_home))
        self.assertEqual(self.listed_a_protected_folder(), [])

    def test_a_generated_sweep_of_roots(self):
        """Oracle: a root is refused when, compared by parts with case folded, it is at,
        under or above a protected path; above one, no protected folder is ever listed."""
        candidates = [[], ["Real"], ["Real", "AppHome"], ["Real", "AppHome", "logs"], ["Real", "Exports"],
                      ["Real", "V1Home"], ["Real", "AppHome-scratch"], ["Real", "Exports2"], ["Rea"],
                      ["scratch"], ["scratch", "transcripts"], ["Real", "V1Home", "deeper"]]
        protected = [_key(p.relative_to(self.tmp).parts) for p in self.protected]
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(40):
                parts = rng.choice(candidates)
                root = self.tmp.joinpath(*_respell(rng, parts))
                key = _key(parts)
                expected = any(key[:len(k)] == k or k[:len(key)] == key for k in protected)
                self.listed.clear()
                with self.subTest(seed=seed, root=str(root)):
                    try:
                        run_scratch.scratch_env(self.env(ESCUCHITO_TRANSCRIPTS_DIR=str(root)))
                        refused = False
                    except run_scratch.Refused:
                        refused = True
                    self.assertEqual(refused, expected)
                    self.assertEqual(self.listed_a_protected_folder(), [])


class RootsOffTheSharedCacheTest(LauncherCase):
    """The shared cache is read under a stand-in account home in the test's folder, so a
    folder that passes, and is walked, is never the machine's own cache."""

    def setUp(self):
        super().setUp()
        account = self.tmp / "account"
        for patch in (mock.patch.dict(os.environ, {"HOME": str(account)}),
                      mock.patch.object(run_scratch, "_account", lambda: account)):
            patch.start()
            self.addCleanup(patch.stop)
        with mock.patch.dict(os.environ, {"HOME": str(account)}, clear=True):
            self.real = store.shared_cache()
        self.assertEqual(self.real, account / ".cache" / "huggingface" / "hub")
        self.real.mkdir(parents=True)

    def test_a_home_in_the_shared_cache_is_refused(self):
        self.assertRefused(self.env(ESCUCHITO_HOME=str(self.real / "home")), "ESCUCHITO_HOME", "shared model cache")

    def test_a_generated_sweep_of_homes_and_export_folders(self):
        """Oracle: refused when, by parts with case folded, the folder is the shared cache,
        lies under it or holds it (ADV-2's ancestor case); a folder beside it passes."""
        base = self.real.parent
        candidates = [[self.real.name], [self.real.name, "home"], [self.real.name, "models--x", "snapshots"],
                      [], [self.real.name + "-scratch"], ["hu"], ["elsewhere", self.real.name]]
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(40):
                parts, which = rng.choice(candidates), rng.choice(["ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR"])
                folder = base.joinpath(*_respell(rng, parts, detour=False))
                expected = _key(parts)[:1] in ([self.real.name.casefold()], [])
                with self.subTest(seed=seed, which=which, folder=str(folder)):
                    try:
                        run_scratch.scratch_env(self.env(**{which: str(folder)}))
                        refused = False
                    except run_scratch.Refused as exc:
                        refused = "shared model cache" in str(exc)
                    self.assertEqual(refused, expected)


if __name__ == "__main__":
    unittest.main()
