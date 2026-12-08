"""The confirmed action's own checks in ``models.remove_obsolete`` (AUD-8, SAT-34), each
pinned on its own (lane L31, L09 deferred rows 14 and 17).

Each change is made after the action has listed the cache again (``_listing``), so the
check it names is the only one that can see it; each test fails when that check is
removed. The made-up cache of ``test_remove_obsolete`` is used, with ``HF_HUB_CACHE``
set to it: no test can reach a real cache.
"""
import os
import shutil
import unittest
from unittest import mock

import tests.test_remove_obsolete as base
from escuchito_core import storage_service

WHISPER, QWEN = base.WHISPER, base.QWEN


class ConfirmedActionChecksTests(unittest.TestCase):
    setUp = base.RemoveObsoleteTests.setUp
    call = base.RemoveObsoleteTests.call
    preview = base.RemoveObsoleteTests.preview
    assertNothingRemoved = base.RemoveObsoleteTests.assertNothingRemoved

    def confirm_after(self, change):
        """Confirm what the preview listed, running ``change`` once the action has listed
        the cache again; the action's answer, or the refusal it raised."""
        targets = [t["path"] for t in self.preview()["targets"]]
        real = storage_service._listing

        def listing_then_change(root):
            now = real(root)
            change()
            return now

        with mock.patch.object(storage_service, "_listing", listing_then_change):
            try:
                return self.call({"confirm": True, "targets": targets})
            except storage_service.ObsoleteRefused as exc:
                return exc

    def test_a_root_replaced_by_another_folder_with_the_same_entries_is_refused(self):
        # The root's identity: the entries are moved, so each keeps its own identity.
        def swap():
            fresh = self.tmp / "fresh-hub"
            fresh.mkdir()
            for name in os.listdir(self.root):
                os.rename(self.root / name, fresh / name)
            self.root.rename(self.tmp / "old-hub")
            fresh.rename(self.root)

        self.assertIsInstance(self.confirm_after(swap), storage_service.ObsoleteRefused)
        self.assertNothingRemoved()

    def test_a_root_turned_into_a_link_to_the_same_folder_is_refused(self):
        # The root is opened without following a link, though the link leads to the very
        # folder the confirm read (its identity is the same).
        def to_link():
            moved = self.tmp / "moved-hub"
            self.root.rename(moved)
            self.root.symlink_to(moved, target_is_directory=True)

        answer = self.confirm_after(to_link)
        self.assertIsInstance(answer, storage_service.ObsoleteRefused)
        moved = self.tmp / "moved-hub"
        self.assertTrue((moved / WHISPER / "blobs" / "abc").exists())
        self.assertTrue((moved / QWEN).is_symlink())

    def test_every_target_is_checked_before_the_first_removal(self):
        # The second target changes; the first is not removed either.
        def relink_second():
            target = os.readlink(self.root / QWEN)
            (self.root / QWEN).unlink()
            (self.root / QWEN).symlink_to(target)

        answer = self.confirm_after(relink_second)
        self.assertIsInstance(answer, storage_service.ObsoleteRefused)
        self.assertNotIn("removed so far: ['", str(answer))
        self.assertTrue((self.root / WHISPER / "blobs" / "abc").exists())

    def test_each_target_is_checked_again_just_before_its_removal(self):
        # Row 17: a later target that changes while an earlier one is removed is refused;
        # the refusal says what was removed, and the next action must list again.
        targets = [t["path"] for t in self.preview()["targets"]]
        real_rmtree = shutil.rmtree
        replaced = self.tmp / "someone-elses"
        replaced.mkdir()

        def rmtree_then_change(*args, **kwargs):
            real_rmtree(*args, **kwargs)
            (self.root / QWEN).unlink()
            (self.root / QWEN).symlink_to(replaced, target_is_directory=True)

        with mock.patch.object(storage_service.shutil, "rmtree", rmtree_then_change), \
                self.assertRaises(storage_service.ObsoleteRefused) as caught:
            self.call({"confirm": True, "targets": targets})
        self.assertIn(f"removed so far: [{str(self.root / WHISPER)!r}]", str(caught.exception))
        self.assertEqual(os.readlink(self.root / QWEN), str(replaced))
        with self.assertRaisesRegex(ValueError, "nothing was confirmed"):
            self.call({"confirm": True, "targets": targets})
        self.assertEqual([t["path"] for t in self.preview()["targets"]], [str(self.root / QWEN)])

    def test_a_confirmed_list_serves_one_action_only(self):
        # The first action is refused for its paths; the list it took is not used again.
        targets = [t["path"] for t in self.preview()["targets"]]
        with self.assertRaises(ValueError):
            self.call({"confirm": True, "targets": targets[:1]})
        with self.assertRaisesRegex(ValueError, "nothing was confirmed"):
            self.call({"confirm": True, "targets": targets})
        self.assertNothingRemoved()


if __name__ == "__main__":
    unittest.main()
