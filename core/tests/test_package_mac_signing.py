"""build/package_mac.py signs what PKG-2 says, with the identity, and stops on every check (PKG-2, MOD-1).

Each test here fails when one safety step of the packager is removed or weakened
(deferred L14 row 17, the signing commands first): every Mach-O file of the frozen core is
signed with the identity, never ad hoc, and verified, the executable last; the app's own
first ``Authority=`` line is PKG-2's even when its core's files are; and a problem
``bundle_check`` finds stops the build before any disk image. ``main()`` runs on
``MainCase``'s synthetic folders with every command answered by a recorder.
"""
import types
import unittest
from unittest import mock

from tests.test_package_mac import MACHO, BuildTools, MainCase, package_mac, signature

IDENTITY = "Escuchito Spike Self-Signed"  # PKG-2, word for word


class AppAuthorityTools(BuildTools):
    """The app's ``codesign -dv`` names ``authority``; each file's ``codesign --display`` PKG-2's."""

    def __init__(self, authority, **kwargs):
        super().__init__(**kwargs)
        self.authority = authority

    def __call__(self, argv, **kwargs):
        done = super().__call__(argv, **kwargs)
        if [str(a) for a in argv[:2]] == ["codesign", "-dv"]:
            done.stderr = signature(authority=self.authority)
        return done


class CoreSigningTest(MainCase):
    def setUp(self):
        super().setUp()
        self.put("out/core/_internal/libpython3.12.dylib", MACHO)

    def test_every_mach_o_file_of_the_frozen_core_is_signed_with_the_identity_and_verified_the_executable_last(self):
        tools = BuildTools()
        code, printed = self.main(tools)
        self.assertEqual(code, 0, printed)
        core = self.root / "out/core"
        files = [str(core / "_internal/libpython3.12.dylib"), str(core / "escuchito-core")]
        signing = [c for c in tools.calls if c[:2] == ["codesign", "--force"] and c[-1].startswith(str(core))]
        self.assertEqual(signing, [["codesign", "--force", "--sign", IDENTITY, "--timestamp=none", f] for f in files])
        verifying = [c for c in tools.calls if c[:3] == ["codesign", "--verify", "--strict"] and c[-1].startswith(str(core))]
        self.assertEqual(verifying, [["codesign", "--verify", "--strict", f] for f in files])

    def test_an_app_signed_by_another_authority_is_refused_though_its_core_files_are_pkg2s(self):
        code, printed = self.main(AppAuthorityTools(IDENTITY + " 2"))
        self.assertNotIn(code, (0, None), printed)
        code, printed = self.main(AppAuthorityTools("-"))  # an ad hoc signature names no authority of PKG-2's
        self.assertNotIn(code, (0, None), printed)


class BundleProblemTest(MainCase):
    def test_a_problem_bundle_check_finds_stops_the_build_before_any_image(self):
        found = types.SimpleNamespace(check=lambda _app: ["Contents/Resources/core/_internal/model.gguf: a model file"])
        tools = BuildTools()
        with mock.patch.object(package_mac, "bundle_check", found):
            code, printed = self.main(tools)
        self.assertIn("model.gguf", str(code), printed)
        self.assertFalse([c for c in tools.calls if c[:2] == ["hdiutil", "create"]])


if __name__ == "__main__":
    unittest.main()
