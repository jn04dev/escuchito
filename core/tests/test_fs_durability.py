"""Directory-entry durability policy, and what each call site does without the primitive.

These tests exist because the portability hazard is INVISIBLE to this suite otherwise: it
runs on macOS, and win-smoke CI is build-and-import only with a path filter that changes
under core/ never trigger. The platform is therefore simulated, by patching
``fs_durability.directory_sync_supported`` -- NOT by deleting ``os.O_DIRECTORY``, which
would mutate the process-global ``os`` module while this suite runs daemon threads and
detached asyncio tasks that could observe the gap.

The policy split is the thing under test. Publish SKIPs (the sync is a durability
improvement; refusing would mean no Windows user could publish at all). The device drain
RAISES (the sync is a safety precondition for destroying the only on-device copy). Both
directions are pinned so neither can quietly become the other.
"""
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from escuchito_core import fs_durability
from escuchito_core.capture.device_sync import manifest
from escuchito_core.pipeline import publish
from escuchito_core.fs_durability import (
    DirectorySyncUnsupported,
    Unsupported,
    fsync_directory,
)


def unsupported_platform():
    """Present the platform as having no directory-sync primitive."""
    return unittest.mock.patch.object(
        fs_durability, "directory_sync_supported", lambda: False
    )


class FsDurabilityPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_sync_runs_and_reports_true_where_supported(self):
        self.assertTrue(fsync_directory(self.root, on_unsupported=Unsupported.SKIP))
        self.assertTrue(fsync_directory(self.root, on_unsupported=Unsupported.RAISE))

    def test_skip_policy_reports_false_instead_of_raising(self):
        with unsupported_platform():
            self.assertFalse(
                fsync_directory(self.root, on_unsupported=Unsupported.SKIP)
            )

    def test_raise_policy_refuses_rather_than_proceeding_unproven(self):
        with unsupported_platform():
            with self.assertRaises(DirectorySyncUnsupported):
                fsync_directory(self.root, on_unsupported=Unsupported.RAISE)

    def test_on_unsupported_has_no_default(self):
        # A default is how one call site's policy silently becomes another's -- which is
        # the exact failure that produced this module. Keep it un-defaultable.
        with self.assertRaises(TypeError):
            fsync_directory(self.root)

    def test_a_non_directory_path_fails_loudly_rather_than_syncing_something_else(self):
        # The open-coded copies this replaced used a bare O_RDONLY, which would happily
        # open a FILE and fsync it while the caller believed it had synced a directory.
        regular_file = self.root / "not-a-directory"
        regular_file.write_text("x", encoding="utf-8")
        with self.assertRaises(NotADirectoryError):
            fsync_directory(regular_file, on_unsupported=Unsupported.RAISE)


class DrainRefusesWithoutDurabilityTests(unittest.TestCase):
    """The device drain must REFUSE, not degrade, where it cannot prove the marker durable.

    ``CMD_READ`` destroys the on-device copy on the strength of that marker. Silently
    skipping the sync would delete the only other copy of a recording against a directory
    entry that a power loss can roll back -- exactly the class of loss the marker exists
    to prevent. Refusing is the correct degradation, and it is what makes the Windows gap
    a visible, tracked limitation instead of a silent data-loss path.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_marker_write_refuses_where_the_entry_cannot_be_made_durable(self):
        marker = self.root / "pull.marker"
        with unsupported_platform():
            with self.assertRaises(DirectorySyncUnsupported):
                manifest._write_marker_payload(marker, {"state": "pending"})

        # What matters is that it RAISED, so no caller advances to CMD_READ and no device
        # audio is destroyed. The marker itself may survive the failure: the install
        # completes before the sync does, and compensation removes only the temp. That is
        # the conservative direction -- a marker present but unproven is strictly safer
        # than one absent, since reconciliation treats a pending marker as work to redo.
        # Asserted here rather than left implicit so a future change that starts DELETING
        # the installed marker on this path has to justify itself.
        self.assertNotIn(
            manifest._TMP_SUFFIX,
            "".join(p.name for p in self.root.iterdir()),
        )

    def test_makedirs_durable_refuses_rather_than_creating_unproven_ancestors(self):
        target = self.root / "a" / "b" / "c"
        with unsupported_platform():
            with self.assertRaises(DirectorySyncUnsupported):
                manifest.makedirs_durable(target)

    def test_a_retry_after_a_failed_sync_refuses_again_instead_of_skipping(self):
        # The RAISE policy is only fail-CLOSED if a retry re-attempts the sync. mkdir
        # succeeds before the sync is attempted, so leaving the directory behind would
        # make the next call's `while not probe.exists()` walk treat it as pre-existing
        # and skip it entirely -- a caller that simply retries would then obtain an
        # unproven directory tree and proceed to destroy the on-device copy against it.
        # Every attempt must refuse, not just the first.
        target = self.root / "a" / "b" / "c"
        with unsupported_platform():
            for attempt in range(3):
                with self.assertRaises(
                    DirectorySyncUnsupported,
                    msg=f"attempt {attempt + 1} did not refuse",
                ):
                    manifest.makedirs_durable(target)

        # And it left nothing unproven behind for a later caller to trust.
        self.assertEqual(list(self.root.iterdir()), [])


class InstallTempCleanupTests(unittest.TestCase):
    """The cross-filesystem install must not strand a `.tmp-` artifact in the vault.

    Adding the staged-content fsync created a failure point BETWEEN making the
    destination-side temp and consuming it. The no-clobber branch already had a
    ``finally`` covering that; the overwrite branch did not, so a sync error left a
    visible ``.tmp-<name>`` beside the user's transcripts permanently.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.staged = self.root / "staged.md"
        self.staged.write_text("transcript", encoding="utf-8")
        self.final = self.root / "out" / "Notes.md"
        self.final.parent.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _force_cross_filesystem(self):
        """Make the same-filesystem primitive fail, driving the copy+temp path."""
        real_replace = os.replace

        def replace(src, dst):
            if Path(src) == self.staged:
                raise OSError("simulated cross-filesystem rename")
            return real_replace(src, dst)

        return unittest.mock.patch.object(publish.os, "replace", replace)

    def test_overwrite_install_leaves_no_temp_when_the_content_sync_fails(self):
        self.final.write_text("previous", encoding="utf-8")
        calls = []

        def fsync_file(path):
            calls.append(Path(path))
            if Path(path).name.startswith(".tmp-"):
                raise OSError("simulated fsync failure on the destination temp")

        with self._force_cross_filesystem():
            with unittest.mock.patch.object(publish, "_fsync_file", fsync_file):
                with self.assertRaises(OSError):
                    publish.atomic_publish(self.staged, self.final, overwrite=True)

        self.assertTrue(calls, "the destination temp was never fsynced")
        leftovers = [p.name for p in self.final.parent.iterdir()
                     if p.name.startswith(".tmp-")]
        self.assertEqual(leftovers, [], f"stranded temp files: {leftovers}")


if __name__ == "__main__":
    unittest.main()
