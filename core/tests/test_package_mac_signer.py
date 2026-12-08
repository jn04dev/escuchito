"""build/package_mac.py: one signer check, for the app and each Mach-O file of its core (TH-3, ADV-6).

PKG-2 is the certificate, not its name: macOS ties the microphone and Bluetooth grants to
the certificate, so a certificate of the same name with another hash loses them (lesson
L5). After the build, the app and every Mach-O file of its core go through the same
check: the certificate that actually signs the file (its leaf, read with ``codesign -d
--extract-certificates``) must be the recorded one, and its designated requirement must
hold it to that certificate alone (no ``or`` and no ``!``; any other hash refused). The
app's identifier stays an extra requirement (``signed_as_pkg2``). With no hash recorded
(``PKG2_CERTIFICATE`` is None until a build on the Mac that holds the identity records
it), the build prints the app's own certificate to record and holds every file of the
core to it. The certificates here are stand-in bytes; the live half needs that Mac.

The designated requirements are held by a seeded sweep of requirements built from parts
(pinned seeds and a fresh one, printed), against an oracle that knows, by construction,
whether each allows another signer.
"""
import hashlib
import random
import unittest
from unittest import mock

from tests.test_package_mac import CERTIFICATE_HASH, MACHO, BuildTools, MainCase, package_mac
from tests.test_run_scratch_roots import SEEDS, _fresh_seed

OTHER = b"0\x82 stand-in leaf certificate of another identity of the same name\n"
OTHER_HASH = hashlib.sha1(OTHER).hexdigest()
CORE = "Contents/Resources/core"


class SignerCase(MainCase):
    def setUp(self):
        super().setUp()
        self.put("out/core/_internal/libpython3.12.dylib", MACHO)
        (self.root / "tauri/Escuchito.app" / CORE / "_internal/libpython3.12.dylib").write_bytes(MACHO.read_bytes())

    def build(self, recorded=CERTIFICATE_HASH, **tools):
        with mock.patch.object(package_mac, "PKG2_CERTIFICATE", recorded):
            return self.main(BuildTools(**tools))

    def assertStops(self, result, *words):
        code, printed = result
        self.assertNotIn(code, (0, None), printed)
        for word in words:
            self.assertIn(word, str(code))


class OneSignerCheckTest(SignerCase):
    def test_the_app_and_its_core_signed_by_the_recorded_certificate_pass(self):
        tools = BuildTools()
        with mock.patch.object(package_mac, "PKG2_CERTIFICATE", CERTIFICATE_HASH.upper()):
            code, printed = self.main(tools)
        self.assertEqual(code, 0, printed)
        read = sorted(c[-1] for c in tools.calls if c[:2] == ["codesign", "-d"] and c[2].startswith("--extract"))
        self.assertEqual(read, sorted(str(p) for p in (self.app, self.app / CORE / "escuchito-core",
                                                       self.app / CORE / "_internal/libpython3.12.dylib")))

    def test_a_library_signed_by_another_certificate_of_the_same_name_is_refused(self):
        """TH-3's case: the library's ``Authority=`` name is PKG-2's, its certificate is not."""
        for recorded in (CERTIFICATE_HASH, None):
            with self.subTest(recorded=recorded):
                self.assertStops(self.build(recorded, certificates={"libpython3.12.dylib": OTHER}),
                                 f"{CORE}/_internal/libpython3.12.dylib", OTHER_HASH)

    def test_a_core_file_signed_by_another_certificate_is_refused_though_its_requirement_names_the_recorded_one(self):
        """TH-3's own case (G1): the requirement names the recorded hash, so only the leaf
        comparison can refuse the file."""
        for end, path in (("libpython3.12.dylib", f"{CORE}/_internal/libpython3.12.dylib"),
                          ("escuchito-core", f"{CORE}/escuchito-core")):
            for recorded in (CERTIFICATE_HASH, None):
                with self.subTest(file=end, recorded=recorded):
                    self.assertStops(self.build(recorded, certificates={end: OTHER},
                                                requirements={end: package_mac_requirement(CERTIFICATE_HASH)}),
                                     path, OTHER_HASH, "signed by certificate")

    def test_an_app_signed_by_another_certificate_is_refused_though_its_requirement_names_the_recorded_one(self):
        """ADV-6's first half: the requirement is a declaration; the leaf is the signer."""
        app = str(self.app)
        self.assertStops(self.build(certificates={app: OTHER},
                                    requirements={app: package_mac_requirement(CERTIFICATE_HASH)}), OTHER_HASH)

    def test_a_requirement_allowing_the_recorded_certificate_or_another_is_refused(self):
        """ADV-6's second half, for the app and for a library of its core."""
        either = ('designated => identifier "com.escuchito.desktop" and (certificate leaf = '
                  f'H"{CERTIFICATE_HASH}" or certificate leaf = H"{OTHER_HASH}")\n')
        for end in (str(self.app), "libpython3.12.dylib"):
            with self.subTest(file=end):
                self.assertStops(self.build(requirements={end: either}), "requirement")

    def test_an_ad_hoc_or_unsigned_library_is_refused(self):
        self.assertStops(self.build(certificates={"escuchito-core": None}), f"{CORE}/escuchito-core")



def package_mac_requirement(cert_hash):
    return f'designated => identifier "com.escuchito.desktop" and certificate leaf = H"{cert_hash}"\n'


class RequirementSweepTest(unittest.TestCase):
    """Oracle, by construction: a requirement holds the signer to the recorded certificate
    alone when it joins its clauses with ``and`` only, negates none, and names at least one
    certificate hash, every one the recorded one (in any case). An ``or`` or a ``!`` inside
    a quoted name, or in the ``Executable=`` path codesign prints, changes nothing."""

    def test_a_generated_sweep_of_requirements(self):
        names = ['identifier "com.escuchito.desktop"', 'identifier "libor or more"', 'identifier "a!b"']
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(300):
                clauses, hashes = [rng.choice(names)], []
                for _ in range(rng.randint(0, 3)):
                    kind = rng.choice(["leaf", "root", "1", "cdhash", "anchor", "info"])
                    digits = rng.choice([CERTIFICATE_HASH, CERTIFICATE_HASH.upper(), OTHER_HASH])
                    if kind == "anchor":
                        clauses.append("anchor apple generic")
                    elif kind == "info":
                        clauses.append('info[CFBundleName] = "this or that"')
                    else:
                        clauses.append(f'cdhash H"{digits}"' if kind == "cdhash"
                                       else f'certificate {kind} = H"{digits}"')
                        hashes.append(digits.lower())
                negated = rng.random() < 0.1
                if negated:
                    clauses[-1] = f"! {clauses[-1]}" if rng.random() < 0.5 else f"!({clauses[-1]})"
                joined_or = len(clauses) > 1 and rng.random() < 0.2
                body = (" or " if joined_or else " and ").join(clauses)
                if rng.random() < 0.3:
                    body = f"({body})"
                text = (f"Executable=/Users/x/Code or more/Escuchito.app\n"
                        + rng.choice(["designated => ", "# designated => "]) + body + rng.choice(["", "\n"]))
                expected_pass = not joined_or and not negated and bool(hashes) and set(hashes) == {CERTIFICATE_HASH}
                with self.subTest(seed=seed, text=text):
                    self.assertEqual(package_mac.requirement_problem(text, CERTIFICATE_HASH) is None, expected_pass)


if __name__ == "__main__":
    unittest.main()
