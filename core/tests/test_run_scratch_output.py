"""build/run_scratch.py: a tool's file target spelt into V1's home is refused while the file has
a second name elsewhere (RG8-2), and so is a walked link to it (deferred row 31).

The refusal compare (``disk_bounds.within``) placed a spelling that lands on a file only by
the folder the kernel names for it (``F_GETPATH``): for a file with two names, the one any
process last looked it up by. ``/.nofollow<V1 home>/x.md``, ``/.vol/<dev>/<ino of V1's
home>/x.md`` and ``/.resolve/1<V1 home>/x.md`` have no text the text compare refuses, so
while another process made, looked up and removed a second name of ``x.md`` in a scratch
folder, ``checked_output`` could accept the target, and ``smoke_memory.py --fixture-out``
then renamed its fixture over V1's file. The compare now also places the folder of each
spelling that is a file: a folder has one name, so no lookup moves it. Stand-ins as in
``test_run_scratch_disk``; no real home is read.
"""
import json
import os
from pathlib import Path
from unittest import mock

from tests._audio_home import _say_fixture
from tests.test_run_scratch import run_scratch
from tests.test_run_scratch_allow import AllowCase
from tests.test_run_scratch_disk import vol

TAILS = ("", "/", "/.", "//")


class FixtureTargetNamedElsewhereTest(AllowCase):
    def setUp(self):
        super().setUp()
        self.protected = self.v1_home / "x.md"
        self.protected.write_text("x")
        self.elsewhere = self.scratch / "fresh" / "t-x.md"  # its second name, made by another process

    def spellings(self):
        folder, name = self.v1_home, self.protected.name
        return {"/.nofollow": f"/.nofollow{folder}/{name}", "/.vol of its folder": f"{vol(folder)}/{name}",
                "/.resolve/1": f"/.resolve/1{folder}/{name}"}

    def named_elsewhere(self):
        """``_named`` naming the protected file by its scratch name, as a lookup there makes the kernel do."""
        real = run_scratch.disk_bounds._named

        def named(path):
            return str(self.elsewhere) if os.path.samefile(path, self.protected) else real(path)
        return mock.patch.object(run_scratch.disk_bounds, "_named", named)

    def write(self, target: str):
        """What ``smoke_memory.py --fixture-out`` does with a target it was given: stage beside it, rename over it."""
        fixture, final = _say_fixture(), Path(target)
        staging, fd = fixture._reserve(final, [final])
        os.write(fd, b"FIXTURE")
        os.close(fd)
        fixture._publish([(staging, final)], [final])

    def untouched(self):
        return sorted(os.listdir(self.v1_home)), self.protected.read_text()

    def test_a_target_spelt_into_v1s_home_is_refused_while_the_kernel_names_it_elsewhere(self):
        for form, target in self.spellings().items():
            for tail in TAILS:
                with self.subTest(form=form, tail=tail), self.named_elsewhere():
                    with self.assertRaises(run_scratch.Refused) as caught:
                        run_scratch.checked_output("--fixture-out", target + tail, risk=run_scratch.REPLACED)
                    self.assertIn("V1's home", str(caught.exception))
        self.assertEqual(self.untouched(), (["x.md"], "x"))

    def test_a_target_is_refused_while_another_process_makes_and_removes_its_second_name(self):
        """The race: of 3,000 checks per spelling none may pass, and V1's file must stay as it was."""
        for form, target in self.spellings().items():
            accepted = 0
            self.protected.write_text("x")
            with self.subTest(form), self.linked_meanwhile(self.protected, self.elsewhere) as child:
                for _ in range(3000):
                    try:
                        path = run_scratch.checked_output("--fixture-out", target, risk=run_scratch.REPLACED)
                    except run_scratch.Refused:
                        continue
                    accepted += 1
                    self.write(path)
                alive = child.poll() is None  # the second name was made throughout
                self.assertEqual((accepted, self.untouched(), alive), (0, (["x.md"], "x"), True))

    def test_a_walked_link_to_the_file_by_its_folders_inode_is_refused_while_named_elsewhere(self):
        """Row 31: a link in the export folder, the home or a saved watch folder to
        ``/.vol/<dev>/<ino of V1's home>/x.md``. The kernel follows no link into ``/.vol``, but the
        walk judges a link by its target's place, and that place is V1's home."""
        watch = self.scratch / "watch"
        watch.mkdir()
        (self.home / "settings.json").write_text(json.dumps({"watch_folders": [str(watch)]}))
        for folder in (self.transcripts, self.home, watch):
            link = folder / "lnk"
            link.symlink_to(f"{vol(self.v1_home)}/x.md")
            with self.subTest(str(folder)), self.named_elsewhere():
                self.assertRefused(self.env(), "V1's home")
            link.unlink()
        self.assertEqual(self.untouched(), (["x.md"], "x"))
