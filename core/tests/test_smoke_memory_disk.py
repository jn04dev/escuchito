"""build/smoke_memory.py: its options by another spelling of a protected folder (FADV-1).

``--home``, ``--transcripts``, ``--out`` and ``--fixture-out`` reach ``run_scratch``'s checks
(``memory_home.checked``, ``checked_output``). Each given as the ``/.vol/<dev>/<ino>``,
``/.nofollow`` or ``/.resolve/1`` spelling of a place in V1's home, or of the folder above
the protected homes, ends the run with exit 2 before anything is created or started.
Stand-ins and the recorded start as in ``test_smoke_memory_start``.
"""
import unittest

from tests.test_run_scratch_disk import FORMS
from tests.test_smoke_memory_start import StartCase


class OptionsByAnotherSpellingTest(StartCase):
    def setUp(self):
        super().setUp()
        self.v1_home = self.tmp / "Real" / "V1Home"
        for folder in (self.v1_home, self.default_home, self.tmp / "scratch"):
            folder.mkdir(parents=True, exist_ok=True)

    def test_each_option_in_v1s_home_or_above_a_protected_home_is_refused(self):
        for form, spell in FORMS.items():
            options = {"--out": ["--out", spell(self.v1_home) + "/evidence"],
                       "--fixture-out": ["--fixture-out", spell(self.v1_home) + "/f.wav"]}
            for name, extra in options.items():
                with self.subTest(form=form, option=name):
                    self.assertEqual(self.start(*extra), 2)
                    self.assertEqual(self.fixtures_made, [])
                    self.assertFalse((self.v1_home / "evidence").exists())
            with self.subTest(form=form, option="--home"):
                self.assertEqual(self.start(home=spell(self.v1_home) + "/home"), 2)
            with self.subTest(form=form, option="--transcripts"):
                self.assertEqual(self.start(transcripts=spell(self.default_home.parent)), 2)
        self.assertEqual(sorted(p.name for p in self.v1_home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
