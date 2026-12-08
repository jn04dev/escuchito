"""build/package_mac.py: which files are signed, and whose certificate signs the app (PKG-2).

Every Mach-O file of the frozen core is found by its first four bytes: thin and fat, 32
and 64 bit, either byte order, so a FAT64 library is signed and verified like the rest
(deferred L14 row 12). Held by a seeded sweep of file headers against the eight magic
values of ``<mach-o/loader.h>`` and ``<mach-o/fat.h>``, written here (pinned seeds and a
fresh one, printed).

PKG-2 is held by the signing certificate itself, not only its name (row 16): the
certificate that signs the app and each Mach-O file of its core must be the one recorded
from the Mac that holds the identity, and each designated requirement must name it alone;
until it is recorded the build prints the app's own, to be recorded
(``test_package_mac_signer`` holds the one check). The certificates here are stand-ins;
the live half needs a build on that Mac.
"""
import hashlib
import random
import unittest
from unittest import mock

from tests.test_package_mac import CERTIFICATE_HASH, BuildTools, MainCase, Tree, package_mac, requirement
from tests.test_run_scratch_roots import SEEDS, _fresh_seed

# MH_MAGIC, MH_CIGAM, MH_MAGIC_64, MH_CIGAM_64, FAT_MAGIC, FAT_CIGAM, FAT_MAGIC_64, FAT_CIGAM_64,
# as the first four bytes of a file.
MAGICS = [bytes.fromhex(h) for h in ("feedface", "cefaedfe", "feedfacf", "cffaedfe",
                                     "cafebabe", "bebafeca", "cafebabf", "bfbafeca")]


class MachOHeaderTest(Tree):
    def test_a_fat64_library_is_found(self):
        for magic in MAGICS[6:]:
            with self.subTest(magic=magic.hex()):
                path = self.put("_internal/libfat64.dylib")
                path.write_bytes(magic + bytes(60))
                self.assertEqual(package_mac.macho_files(self.root), [path])

    def test_a_generated_sweep_of_headers(self):
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(60):
                pick = rng.random()
                if pick < 0.5:
                    head = rng.choice(MAGICS)
                elif pick < 0.8:  # one byte away from a magic value
                    head = bytearray(rng.choice(MAGICS))
                    head[rng.randrange(4)] ^= 1 << rng.randrange(8)
                    head = bytes(head)
                else:
                    head = bytes(rng.randrange(256) for _ in range(rng.randint(0, 4)))
                path = self.put("_internal/lib/candidate.dylib")
                path.write_bytes(head + bytes(rng.randint(0, 40)))
                with self.subTest(seed=seed, head=head.hex()):
                    self.assertEqual(package_mac.macho_files(self.root) == [path], head[:4] in MAGICS)


RECORDED, OTHER = CERTIFICATE_HASH, b"0\x82 stand-in certificate of another identity of the same name\n"
OTHER_HASH = hashlib.sha1(OTHER).hexdigest()


class CertificateHashTest(unittest.TestCase):
    def test_a_requirement_naming_the_recorded_hash_holds(self):
        self.assertIsNone(package_mac.requirement_problem(requirement(RECORDED), RECORDED))

    def test_a_requirement_with_no_certificate_hash_does_not_hold(self):
        self.assertIsNotNone(package_mac.requirement_problem('designated => identifier "com.escuchito.desktop"\n',
                                                             RECORDED))


class CertificateHashSweepTest(unittest.TestCase):
    """A seeded sweep of designated requirements built from parts (pinned seeds and a fresh
    one, printed). Oracle: the requirement holds the signer to the recorded certificate
    when the hash it names is the recorded one, in any case; another hash, or another
    length, does not."""

    def test_a_generated_sweep_of_requirements(self):
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(200):
                kind = rng.choice(["leaf", "root", "1"])
                digits = rng.choice([RECORDED, OTHER_HASH, "".join(rng.choice("0123456789abcdef") for _ in range(40))])
                digits = rng.choice([digits[:39], digits, digits, digits, digits + "0"])
                digits = "".join(c.upper() if rng.random() < 0.3 else c for c in digits)
                text = (f'designated => identifier "com.escuchito.desktop" and certificate {kind} = H"{digits}"'
                        + rng.choice(["", "\n", " and info[x] exists\n"]))
                expected = digits.lower() == RECORDED
                with self.subTest(seed=seed, text=text):
                    self.assertEqual(package_mac.requirement_problem(text, RECORDED) is None, expected)


class RecordedCertificateTest(MainCase):
    def test_the_recorded_certificate_passes(self):
        with mock.patch.object(package_mac, "PKG2_CERTIFICATE", RECORDED):
            code, printed = self.main(BuildTools())
        self.assertEqual(code, 0, printed)

    def test_a_certificate_of_the_same_name_with_another_hash_is_refused(self):
        with mock.patch.object(package_mac, "PKG2_CERTIFICATE", RECORDED):
            code, printed = self.main(BuildTools(certificates={"": OTHER}))
        self.assertNotIn(code, (0, None), printed)
        self.assertIn(OTHER_HASH, str(code))
        self.assertIn(RECORDED, str(code))

    def test_with_none_recorded_the_build_prints_its_hash_to_record(self):
        with mock.patch.object(package_mac, "PKG2_CERTIFICATE", None):
            code, printed = self.main(BuildTools(certificates={"": OTHER}))
        self.assertEqual(code, 0, printed)
        self.assertIn(f"PKG-2 certificate: H\"{OTHER_HASH}\", not recorded yet", printed)


class AppCoreSignedTest(MainCase):
    def test_a_library_of_the_apps_core_signed_by_another_certificate_is_refused(self):
        code, printed = self.main(BuildTools(certificates={"escuchito-core": OTHER}))
        self.assertNotIn(code, (0, None), printed)
        self.assertIn("Contents/Resources/core/escuchito-core", str(code))

    def test_each_mach_o_file_of_the_apps_core_is_read(self):
        tools = BuildTools()
        code, printed = self.main(tools)
        self.assertEqual(code, 0, printed)
        read = [c[-1] for c in tools.calls if c[:2] == ["codesign", "-d"] and c[2].startswith("--extract-certificates")]
        self.assertEqual(set(read), {str(self.app), str(self.app / "Contents/Resources/core/escuchito-core")})


if __name__ == "__main__":
    unittest.main()
