"""build/disk_bounds.py: each branch that only one input reaches, held by its own test (RG4-6).

* ``_unlinked``'s limit of 40 links: a V1 home that is a link to itself is refused (ELOOP),
  never a hang; the test runs under an alarm, so a hang fails it.
* ``_place``'s ``ENOENT`` raise: a folder the kernel cannot climb from (no search right, so
  ``..`` in it is refused, both from its spelling and from the path the kernel names for it)
  cannot be placed, so it is refused.
* ``_place``'s one identity for the root: a missing name under the data volume's mount point,
  spelt by its inode, holds a missing V1 home under ``/`` by that name (``/ZZgone``).
* ``_spellings``' resolved spelling: still needed after ``beb27e3``. The launcher passes the
  command the resolved form, and ``resolve()`` reads a climb after ``/.vol`` as text, so
  ``/.vol/<dev>/<ino of Q/qa/qb/qc>/../../../.vol/<dev>/<ino of V1's home>`` is V1's home to the
  command while the kernel, as given, goes to a missing ``Q/.vol/...``; only the resolved
  spelling places it in V1's home.

Stand-ins as in ``test_run_scratch_disk`` (a listing of a protected folder stops the test).
"""
import os
import signal
import unittest
from pathlib import Path
from unittest import mock

from tests.test_run_scratch import run_scratch
from tests.test_run_scratch_disk import DiskCase, vol

DATA_VOLUME = "/System/Volumes/Data"


class Hang(Exception):
    pass


class BranchTest(DiskCase):
    def test_a_v1_home_that_is_a_link_to_itself_is_refused_not_a_hang(self):
        loop = self.tmp / "Real" / "Loop"
        loop.symlink_to(loop)

        def hang(*_):
            raise Hang("the check did not end in 20 s")
        previous = signal.signal(signal.SIGALRM, hang)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        signal.alarm(20)
        try:
            with mock.patch.object(run_scratch.supervisor, "_V1_HOME", loop), \
                    self.assertRaises(run_scratch.Refused) as caught:
                run_scratch.checked_output("--out", str(self.scratch / "fresh"))
        finally:
            signal.alarm(0)
        self.assertIn("cannot be resolved", str(caught.exception))

    def test_a_folder_the_kernel_cannot_climb_from_is_refused(self):
        locked = self.scratch / "locked"
        locked.mkdir()
        locked.chmod(0o600)  # no search right: ``..`` in it is refused
        self.addCleanup(locked.chmod, 0o700)
        with self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.checked_output("--out", str(locked))
        self.assertIn("the folders above it cannot be reached", str(caught.exception))

    def test_a_missing_name_under_the_data_volume_by_its_inode_holds_a_missing_home_under_the_root(self):
        if not os.path.isdir(DATA_VOLUME) or os.path.lexists("/ZZgone"):
            self.skipTest("needs the data volume's mount point and no /ZZgone")
        with mock.patch.object(run_scratch.supervisor, "_V1_HOME", Path("/ZZgone/V1Home")), \
                self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.checked_output("--out", vol(DATA_VOLUME) + "/ZZgone")
        self.assertIn("holds /ZZgone/V1Home", str(caught.exception))

    def test_a_climb_whose_text_is_v1s_home_by_its_inode_is_refused(self):
        inner = self.scratch / "fresh" / "qa" / "qb" / "qc"
        inner.mkdir(parents=True)
        value = vol(inner) + "/../../.." + vol(self.v1_home)
        self.assertEqual(run_scratch._normal("--out", value), vol(self.v1_home))  # what the tool would get
        with self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.checked_output("--out", value)
        self.assertIn("lies under V1's home", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
