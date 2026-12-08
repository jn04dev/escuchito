"""build/package_mac.py puts the frozen core into the app with its symlinks (SAT-1, NFR-1).

Tauri copies each file symlink of ``build/out/core`` into the app as a full file, which
added 52,308,128 bytes to B1's first signed build (167,060 KB against SAT-1's 150,000).
So after Tauri's build the packager replaces the app's core with a copy that keeps every
symlink and file mode, refuses a link that is absolute or leads out of the core before
anything is signed (an app must not carry a link to the build Mac's disk), and signs the
app again, once and whole, before the checks run on it. Tauri builds the app alone, since
a disk image it made would hold its own copy of the core; the packager makes the image
from the checked app, and none from an app over SAT-1's limit.

``main()`` runs on synthetic folders with ``codesign``, ``npm``, ``du`` and ``hdiutil``
answered by a recorder that writes each command into the build's printed output, so the
output is one timeline of the build.
"""
import json
import os
import shutil
import stat
import subprocess
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.test_package_mac import MACHO, BuildTools, MainCase, package_mac

LINK = "_internal/libonnxruntime.dylib"  # a file symlink MainCase's core holds


class Timeline(BuildTools):
    """``BuildTools`` that prints each command where the build prints, and notes whether the
    app's core held ``LINK`` as a symlink when the command ran. ``ditto`` runs for real; at
    ``hdiutil`` it notes what the disk image's source folder holds."""

    def __init__(self, app, fails=None, **kwargs):
        super().__init__(**kwargs)
        self.app, self.linked, self.fails, self.imaged = app, [], fails or (lambda _argv: False), None

    def __call__(self, argv, **kwargs):
        argv = [str(a) for a in argv]
        print("$ " + " ".join(argv))
        self.linked.append((self.app / "Contents/Resources/core" / LINK).is_symlink())
        if argv[0] == "ditto":
            subprocess.run(argv, check=True)
        if argv[:2] == ["hdiutil", "create"]:
            source = Path(argv[argv.index("-srcfolder") + 1])
            self.imaged = {p.name: os.readlink(p) if p.is_symlink() else p.is_dir() for p in source.iterdir()}
            self.imaged["link kept"] = (source / self.app.name / "Contents/Resources/core" / LINK).is_symlink()
        done = super().__call__(argv, **kwargs)
        if not self.fails(argv):
            return done
        if kwargs.get("check"):
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")


def printing_check(checked):
    """A stand-in for ``bundle_check`` that notes the app it was given, where the build prints."""
    def check(app):
        checked.append(app)
        print(f"bundle_check {app}")
        return []
    return types.SimpleNamespace(check=check)


class LinksCase(MainCase):
    """MainCase's core, with a framework's directory link and file modes of its own, in an
    app the way Tauri's build leaves it: every symlink a full file, every mode 0o644."""

    def setUp(self):
        super().setUp()
        core = self.root / "out/core"
        self.put("out/core/_internal/Python.framework/Versions/3.12/Python", MACHO)
        (core / "_internal/Python.framework/Versions/Current").symlink_to("3.12")
        (core / "_internal/Python.framework/Python").symlink_to("Versions/Current/Python")
        (core / "escuchito-core").chmod(0o755)
        (core / "_internal/sherpa_onnx/lib/libonnxruntime.dylib").chmod(0o600)
        bundled = self.tauri / "Contents/Resources/core"
        shutil.rmtree(bundled)
        shutil.copytree(core, bundled, symlinks=False)
        for path in bundled.rglob("*"):
            if path.is_file():
                path.chmod(0o644)


class BundledCoreTest(LinksCase):
    def test_the_apps_core_keeps_every_relative_symlink_and_file_mode(self):
        code, printed = self.main(Timeline(self.app))
        self.assertEqual(code, 0, printed)
        core, bundled = self.root / "out/core", self.app / "Contents/Resources/core"
        for path in sorted(core.rglob("*")):
            rel = path.relative_to(core)
            with self.subTest(rel=rel.as_posix()):
                copy = bundled / rel
                if path.is_symlink():
                    self.assertTrue(copy.is_symlink(), "a symlink of the core is a full file in the app")
                    self.assertEqual(os.readlink(copy), os.readlink(path))
                else:
                    self.assertEqual(stat.S_IMODE(copy.lstat().st_mode), stat.S_IMODE(path.lstat().st_mode))
        self.assertIn("symlinks bundled as copies: 0, 0 bytes", printed)


class SignAgainTest(LinksCase):
    def signing(self, calls):
        """Each ``codesign`` call that signs (not verifies or reads) a path inside the app."""
        return [c for c in calls if c[0] == "codesign" and "--sign" in c and Path(c[-1]).is_relative_to(self.app)]

    def test_the_app_is_signed_again_once_after_the_copy_with_the_entitlements_tauri_conf_names(self):
        conf = json.loads(package_mac.TAURI_CONF.read_text(encoding="utf-8"))
        conf["bundle"]["macOS"]["entitlements"] = "Other.plist"
        changed = self.root / "conf/tauri.conf.json"
        changed.parent.mkdir()
        changed.write_text(json.dumps(conf), encoding="utf-8")
        tools = Timeline(self.app)
        with mock.patch.object(package_mac, "TAURI_CONF", changed):
            code, printed = self.main(tools)
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.signing(tools.calls), [[
            "codesign", "--force", "--options", "runtime", "--entitlements", str(self.root / "conf/Other.plist"),
            "--sign", "Escuchito Spike Self-Signed", str(self.app)]])  # not --deep: the core's libraries keep sign_core's
        self.assertTrue(tools.linked[tools.calls.index(self.signing(tools.calls)[0])], "signed before the copy")

    def test_a_failed_re_sign_stops_the_build_before_any_check(self):
        checked = []
        tools = Timeline(self.app, fails=lambda argv: argv[:2] == ["codesign", "--force"] and argv[-1] == str(self.app))
        with mock.patch.object(package_mac, "bundle_check", printing_check(checked)):
            with self.assertRaises(subprocess.CalledProcessError):
                self.main(tools)
        self.assertEqual(tools.calls[-1][:2] + tools.calls[-1][-1:], ["codesign", "--force", str(self.app)],
                         "a command ran after the failed re-sign")
        self.assertEqual(checked, [])


class RefusedLinkTest(LinksCase):
    def assert_refused(self, rel, target):
        link = self.root / "out/core" / rel
        link.symlink_to(target)
        try:
            tools = Timeline(self.app)
            code, printed = self.main(tools)
        finally:
            link.unlink()
        self.assertNotIn(code, (0, None), printed)
        self.assertIn(f"core/{rel} -> {target}", str(code))
        self.assertEqual([c for c in tools.calls if c[0] in ("codesign", "npm")], [], "a command ran past the refusal")

    def test_an_absolute_link_is_refused_by_name_with_nothing_signed(self):
        inside = self.root / "out/core/_internal/sherpa_onnx/lib/libonnxruntime.dylib"
        for target in ("/usr/lib/libSystem.B.dylib", str(inside)):  # this Mac's disk, even inside the core
            with self.subTest(target=target):
                self.assert_refused("_internal/libabsolute.dylib", target)

    def test_a_link_out_of_the_core_is_refused_by_name_with_nothing_signed(self):
        (self.root / "out/core/_internal/top").symlink_to("..")  # the core itself: kept
        for target in ("../../elsewhere/lib.dylib", "sherpa_onnx/../../../core-before/lib.dylib",
                       "top/../outside.dylib"):  # through a link, out of the core though it reads as in
            with self.subTest(target=target):
                self.assert_refused("_internal/liboutside.dylib", target)


class OrderTest(LinksCase):
    STEPS = (("$ npm run build", "Tauri"), ("$ codesign --force --options runtime", "sign"),
             ("$ codesign --verify --deep --strict", "verify"), ("$ codesign -dv", "identity"),
             ("bundle_check ", "bundle_check"), ("symlinks bundled as copies: ", "links"), ("SAT-1: ", "SAT-1"))

    def test_the_core_is_copied_then_the_app_signed_then_checked_and_measured(self):
        checked, tools = [], Timeline(self.app)
        with mock.patch.object(package_mac, "bundle_check", printing_check(checked)):
            code, printed = self.main(tools)
        self.assertEqual(code, 0, printed)
        steps = [name for line in printed.splitlines() for start, name in self.STEPS if line.startswith(start)]
        self.assertEqual(steps, ["Tauri", "sign", "verify", "identity", "bundle_check", "links", "SAT-1"], printed)
        self.assertIn("symlinks bundled as copies: 0, 0 bytes", printed)
        self.assertEqual(checked, [self.app])
        built = next(i for i, c in enumerate(tools.calls) if c[:3] == ["npm", "run", "build"])
        signed = next(i for i, c in enumerate(tools.calls) if c[:3] == ["codesign", "--force", "--options"])
        self.assertEqual((tools.linked[built], tools.linked[signed]), (False, True),
                         "the core is copied in after Tauri's build and before the app is signed again")


class DiskImageTest(LinksCase):
    def test_tauri_builds_the_app_alone_so_no_disk_image_holds_its_copy_of_the_core(self):
        tools = Timeline(self.app)
        code, printed = self.main(tools)
        self.assertEqual(code, 0, printed)
        self.assertEqual([c for c in tools.calls if c[:3] == ["npm", "run", "build"]],
                         [["npm", "run", "build", "--", "--bundles", "app"]])

    def test_the_disk_image_is_made_from_the_checked_app_and_signed_and_never_from_one_over_the_limit(self):
        tools = Timeline(self.app)
        with mock.patch.object(package_mac, "bundle_check", printing_check([])):
            code, printed = self.main(tools)
        self.assertEqual(code, 0, printed)
        lines = printed.splitlines()
        imaging = [i for i, line in enumerate(lines) if line.startswith("$ hdiutil create")]
        self.assertEqual(len(imaging), 1, "not one disk image made:\n" + printed)
        self.assertLess(next(i for i, line in enumerate(lines) if line.startswith("SAT-1: ")), imaging[0], printed)
        self.assertEqual(tools.imaged, {"Escuchito.app": True, "Applications": "/Applications", "link kept": True})
        made = next(i for i, c in enumerate(tools.calls) if c[:2] == ["hdiutil", "create"])
        image = Path(tools.calls[made][-1])
        self.assertEqual((image.parent.parent, image.suffix), (self.root / "dmg", ".dmg"))  # made under a temporary name
        after = [c for c in tools.calls[made:] if c[0] == "codesign"]
        self.assertEqual(after, [["codesign", "--force", "--sign", "Escuchito Spike Self-Signed", str(image)],
                                 ["codesign", "--verify", "--strict", "--verbose=2", str(image)]])
        self.assertEqual([p.name for p in (self.root / "dmg").iterdir()], [image.name], "a temporary folder is left behind")
        missed = Timeline(self.app, kb=150_000)
        code, printed = self.main(missed)
        self.assertNotIn(code, (0, None), printed)
        self.assertEqual([c for c in missed.calls if c[0] in ("ditto", "hdiutil")], [], "an image of an app SAT-1 refused")


if __name__ == "__main__":
    unittest.main()
