"""build/run_scratch.py: the final-round adversarial gate's FADV-1 cases, as a fixed list.

The gate's own list was kept in memory and is not in its report, so this list is rebuilt
from the report's description, and gives its totals (74 cases; 45 wrong at ``c4ed4db`` by the
gate's own count, 47 under ruling R29-7, which refuses 2 of the siblings): a
folder designated as the shared model cache, then as V1's home, each spelt four ways
(canonical, ``/.vol/<dev>/<ino>``, ``/.nofollow``, ``/.resolve/1``) and given by each of the
seven sources (56 cases, all refused); the folder above a protected home, spelt the four
ways, as a home whose walk would list it (4 cases, refused before any listing); and the
sibling beside each designated folder from each source (14 cases: 12 pass, and the 2 given as
a saved ``transcripts_dir`` are refused, since R29-7 allows only the scratch export folder).
"""
import unittest

from tests.test_run_scratch import run_scratch
from tests.test_run_scratch_disk import FORMS, DiskCase

SOURCES = ("ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR", "HF_HUB_CACHE", "--hf-cache", "saved transcripts_dir",
           "saved watch folder", "checked_output")
SPELLINGS = {"canonical": str, **FORMS}


class GateCasesTest(DiskCase):
    def cases(self):
        """(name, source, spelling, refused)"""
        out = []
        for designated, folder in (("the shared cache", self.caches[1]), ("V1's home", self.v1_home)):
            for form, spell in SPELLINGS.items():
                out += [(f"{form} {designated}", source, spell(folder), True) for source in SOURCES]
            sibling = str(folder.parent / f"{folder.name}-sibling")
            out += [(f"beside {designated}", source, sibling, self.sibling_refused(source)) for source in SOURCES]
        out += [(f"{form} above the protected home", "ESCUCHITO_HOME", spell(self.default_home.parent), True)
                for form, spell in SPELLINGS.items()]
        return out

    def sibling_refused(self, source):
        """The gate judged every sibling as passing; ruling R29-7 (this round) refuses a saved
        ``transcripts_dir`` that is not the scratch export folder, a sibling included."""
        return source == "saved transcripts_dir"

    def test_the_gates_cases(self):
        cases = self.cases()
        self.assertEqual(len(cases), 74)
        wrong = []
        for name, source, spelling, refused in cases:
            try:
                self.run_source(source, spelling)
                got = False
            except run_scratch.Refused:
                got = True
            except Exception as exc:  # noqa: BLE001 - a listing or a traceback is wrong too
                got = f"{type(exc).__name__}: {exc}"
            if got != refused:
                wrong.append(f"{name} from {source} ({spelling}): want refused={refused}, got {got}")
        print(f"gate cases: {len(cases)} wrong {len(wrong)}")
        self.assertEqual(wrong, [])


if __name__ == "__main__":
    unittest.main()
