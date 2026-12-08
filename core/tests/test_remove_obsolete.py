"""``models.remove_obsolete``: removing 0.2.10's models from the shared cache (AUD-8, SAT-34).

The guards of agent lesson L21 (plan review W13), each tested: the cache root is
resolved once (``HF_HUB_CACHE``, else ``~/.cache/huggingface/hub``); only
``<root>/models--<org>--<name>`` built from ``models.store.obsolete_repos()`` is
accepted; each target's type is read with ``lstat`` before acting; a symlink is unlinked,
never followed; the whole run stops, deleting nothing, when the targets outnumber the list
or the list cannot be read; and the confirm lists what will go.

Every test runs with ``HF_HUB_CACHE`` set to a made-up cache in its own temporary folder:
no test leaves it unset, and none can reach a real cache.
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import storage_service
from escuchito_core.models import store

WHISPER = "models--mlx-community--whisper-large-v3-turbo"
QWEN = "models--mlx-community--Qwen3-4B-Instruct-2507-4bit"
# The speech model 1.0.0 uses, by its real repository in the catalogue (L09 deferred row 26).
SPEECH_REPO = store.entry(store.SPEECH_MODEL_ID)["repository"]
PARAKEET = "models--" + SPEECH_REPO.replace("/", "--")


class RemoveObsoleteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="l09-hf-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "hub"
        env = mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        (self.outside / "precious.bin").write_bytes(b"p" * 300)
        whisper = self.root / WHISPER
        (whisper / "blobs").mkdir(parents=True)
        (whisper / "blobs" / "abc").write_bytes(b"w" * 1000)
        (whisper / "refs").mkdir()
        (whisper / "refs" / "main").write_text("rev1")
        (whisper / "snapshots" / "rev1").mkdir(parents=True)
        (whisper / "snapshots" / "rev1" / "weights.safetensors").symlink_to("../../blobs/abc")
        (whisper / "snapshots" / "rev1" / "stray").symlink_to(self.outside / "precious.bin")
        qwen_real = self.outside / "qwen-real"
        qwen_real.mkdir()
        (qwen_real / "blob").write_bytes(b"q" * 500)
        (self.root / QWEN).symlink_to(qwen_real)
        (self.root / PARAKEET / "blobs").mkdir(parents=True)
        (self.root / PARAKEET / "blobs" / "model").write_bytes(b"m" * 50)
        (self.root / "version.txt").write_text("1")
        self.untouched = [self.root / PARAKEET / "blobs" / "model", self.root / "version.txt",
                          self.outside / "precious.bin", qwen_real / "blob"]

    def call(self, params):
        return storage_service.handlers(None)["models.remove_obsolete"](params)

    def preview(self):
        return self.call({"confirm": False})

    def assertNothingRemoved(self):
        self.assertTrue((self.root / WHISPER / "blobs" / "abc").exists())
        self.assertTrue((self.root / QWEN).is_symlink())
        self.assertEqual([p.name for p in self.untouched if not p.exists()], [])

    def test_the_confirm_lists_what_will_go_and_removes_nothing(self):
        plan = self.preview()
        self.assertEqual(plan["root"], str(self.root))
        self.assertEqual([(t["repo"], t["path"], t["kind"], t["bytes"]) for t in plan["targets"]],
                         [("mlx-community/whisper-large-v3-turbo", str(self.root / WHISPER), "directory", 1004),
                          ("mlx-community/Qwen3-4B-Instruct-2507-4bit", str(self.root / QWEN), "symlink", 0)])
        self.assertEqual(plan["total_bytes"], 1004)
        self.assertEqual(self.call(None), plan)
        self.assertNothingRemoved()

    def test_the_confirmed_action_removes_exactly_the_obsolete_entries(self):   # SAT-34
        targets = [t["path"] for t in self.preview()["targets"]]
        done = self.call({"confirm": True, "targets": targets})
        self.assertEqual(done["removed"], targets)
        self.assertEqual(done["freed_bytes"], 1004)
        self.assertFalse(os.path.lexists(self.root / WHISPER))
        self.assertFalse(os.path.lexists(self.root / QWEN))
        self.assertEqual([p.name for p in self.untouched if not p.exists()], [])
        self.assertEqual(self.preview()["targets"], [])

    def test_a_removal_that_fails_part_way_says_what_was_removed(self):
        targets = [t["path"] for t in self.preview()["targets"]]
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if os.path.basename(str(path)) == QWEN:   # by name: the removal unlinks inside the root
                raise PermissionError("denied")
            return real_unlink(path, *args, **kwargs)
        with mock.patch.object(storage_service.os, "unlink", side_effect=unlink):
            with self.assertRaises(ValueError) as caught:
                self.call({"confirm": True, "targets": targets})
        self.assertIn(str(self.root / WHISPER), str(caught.exception))
        self.assertIn("denied", str(caught.exception))
        self.assertTrue((self.root / QWEN).is_symlink())

    def test_a_confirm_that_does_not_match_the_list_removes_nothing(self):
        targets = [t["path"] for t in self.preview()["targets"]]
        for given in ([targets[0]], targets + [str(self.root / PARAKEET)],
                      targets[:1] + [str(self.outside / "qwen-real")],
                      targets[:1] + [str(self.root / ".." / "hub" / QWEN)], [], "all", None):
            with self.subTest(given=given), self.assertRaises(ValueError):
                self.call({"confirm": True, "targets": given})
        self.assertNothingRemoved()

    def test_a_list_that_cannot_be_read_stops_everything(self):
        for repos in (RuntimeError("catalogue unreadable"), ["../escape/x"], ["org/name/extra"],
                      ["org/.."], [""], [5], "mlx-community/whisper-large-v3-turbo", None):
            fake = mock.Mock(side_effect=repos) if isinstance(repos, Exception) else mock.Mock(return_value=repos)
            with self.subTest(repos=repos), mock.patch.object(store, "obsolete_repos", fake):
                with self.assertRaises(ValueError):
                    self.preview()
                with self.assertRaises(ValueError):
                    self.call({"confirm": True, "targets": [str(self.root / WHISPER)]})
        self.assertNothingRemoved()

    def test_more_targets_than_the_list_names_stops_everything(self):
        real = storage_service._targets

        def oversized(root, repos):
            found = real(root, repos)
            return found + [storage_service._Target(SPEECH_REPO,
                                                    root / PARAKEET, "directory", 50)]
        targets = [t["path"] for t in self.preview()["targets"]] + [str(self.root / PARAKEET)]
        with mock.patch.object(storage_service, "_targets", oversized), self.assertRaises(ValueError):
            self.call({"confirm": True, "targets": targets})
        self.assertNothingRemoved()

    def test_an_entry_of_an_unexpected_type_stops_everything(self):
        shutil.rmtree(self.root / WHISPER)
        (self.root / WHISPER).write_bytes(b"a file where a repository should be")
        with self.assertRaises(ValueError):
            self.preview()
        with self.assertRaises(ValueError):
            self.call({"confirm": True, "targets": [str(self.root / WHISPER), str(self.root / QWEN)]})
        self.assertTrue((self.root / QWEN).is_symlink())

    def test_the_root_is_resolved_once_per_call_so_a_changed_root_refuses(self):
        targets = [t["path"] for t in self.preview()["targets"]]
        other = self.tmp / "other-hub"
        shutil.copytree(self.root, other, symlinks=True)
        with mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(other)}), self.assertRaises(ValueError):
            self.call({"confirm": True, "targets": targets})
        self.assertNothingRemoved()
        self.assertTrue((other / WHISPER).exists())

    def listed(self):
        return [t["path"] for t in self.preview()["targets"]]

    def assertRefused(self, targets):
        with self.assertRaises(ValueError):
            self.call({"confirm": True, "targets": targets})

    def test_a_cache_root_retargeted_between_list_and_confirm_removes_nothing(self):
        link = self.tmp / "hub-link"
        link.symlink_to(self.root, target_is_directory=True)
        other = self.tmp / "other-hub"
        shutil.copytree(self.root, other, symlinks=True)
        with mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(link)}):
            targets = self.listed()
            link.unlink()
            link.symlink_to(other, target_is_directory=True)   # the same path, another cache
            self.assertRefused(targets)
        self.assertNothingRemoved()
        self.assertTrue((other / WHISPER / "blobs" / "abc").exists())
        self.assertTrue((other / QWEN).is_symlink())

    def test_a_target_replaced_at_the_same_path_removes_nothing(self):
        targets = self.listed()
        twin = self.tmp / "twin"
        shutil.copytree(self.root / WHISPER, twin, symlinks=True)
        shutil.rmtree(self.root / WHISPER)
        twin.rename(self.root / WHISPER)   # same path, type, size and files; another folder
        self.assertRefused(targets)
        self.assertNothingRemoved()

    def test_a_target_turned_into_a_link_removes_nothing(self):
        targets = self.listed()
        moved = self.tmp / "moved-model"
        (self.root / WHISPER).rename(moved)
        (self.root / WHISPER).symlink_to(moved, target_is_directory=True)
        self.assertRefused(targets)
        self.assertTrue((self.root / WHISPER).is_symlink())
        self.assertTrue((moved / "blobs" / "abc").exists())
        self.assertTrue((self.root / QWEN).is_symlink())
        self.assertEqual([p.name for p in self.untouched if not p.exists()], [])

    def test_the_cache_root_rule(self):
        home = self.tmp / "fake-home"
        self.assertEqual(storage_service.cache_root({"HF_HUB_CACHE": "/synthetic/hub"}, home),
                         Path("/synthetic/hub"))
        self.assertEqual(storage_service.cache_root({}, home), home / ".cache" / "huggingface" / "hub")
        self.assertEqual(storage_service.cache_root({"HF_HUB_CACHE": ""}, home),
                         home / ".cache" / "huggingface" / "hub")
        with self.assertRaises(ValueError):
            storage_service.cache_root({"HF_HUB_CACHE": "relative/hub"}, home)
        self.assertEqual(os.environ["HF_HUB_CACHE"], str(self.root))   # never unset in a test

    def test_only_the_users_confirmed_action_calls_it(self):
        core = Path(storage_service.__file__).parent
        callers = sorted(str(p.relative_to(core)) for p in core.rglob("*.py")
                         if "remove_obsolete(" in p.read_text(encoding="utf-8"))
        self.assertEqual(callers, ["storage_service.py"])


if __name__ == "__main__":
    unittest.main()
