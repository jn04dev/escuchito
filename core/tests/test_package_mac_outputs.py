"""build/package_mac.py finishes only the app this build made (TH-1), and its disk image is
at its final name only once signed and verified (TH-2, C1).

The packager's app path is fixed, while Tauri puts its app where cargo's target folder is:
a set ``CARGO_TARGET_DIR`` moves it, and so does a ``build.target-dir`` in a cargo config
file. An older app left at the fixed path would then be given the new core, signed again
and imaged as this build's. So a set ``CARGO_TARGET_DIR`` is refused before anything is
built, the app at the fixed path is removed before Tauri's build, and a build that leaves
no app there stops. Neither that removal nor the core's replacement follows a link: an
app, ``Contents`` or ``Contents/Resources`` that is a symlink is refused by name, and
what it points to is left as it was.

The image's name is fixed too, so an earlier build's image would read as this build's after
a stop. It is removed when ``main()`` starts (anything there but a regular file is refused
by name), and the new one is made, signed and verified under a temporary name before it
takes the final name: after a stop at any step, nothing is there and no temporary image is left.

Run as ``test_package_mac_links`` runs ``main()``: synthetic folders, the build's commands
answered by a recorder, and ``npm run build`` writing the app as Tauri does.
"""
import contextlib
import json
import os
import shutil
import subprocess
import unittest
from unittest import mock

from tests.test_package_mac import package_mac
from tests.test_package_mac_links import LinksCase, Timeline

FOLDERS = ("", "Contents", "Contents/Resources")  # the app itself, then the folders it holds the core in


class OutputsCase(LinksCase):
    def snapshot(self, folder):
        return sorted((p.relative_to(folder).as_posix(), p.is_symlink()) for p in folder.rglob("*"))

    def linked_app(self, at, rel):
        """At ``at``, an app whose ``rel`` folder (``""``: the app itself) is a symlink to the same
        folder of an app outside the build, ``kept``, which holds a file of its own."""
        kept = self.root / "kept/Escuchito.app"
        shutil.copytree(self.tauri, kept, symlinks=True)
        (kept / "Contents/Resources/core/keep.txt").write_text("not the build's\n")
        if rel:
            shutil.copytree(self.tauri, at, symlinks=True)
            shutil.rmtree(at / rel)
        else:
            at.parent.mkdir(parents=True, exist_ok=True)
        (at / rel).symlink_to(kept / rel)
        return kept

    def clear(self):
        """Remove what an earlier case left: the app or its link, the outside app, Tauri's other app, the images."""
        for path in (self.app, self.root / "kept", self.root / "elsewhere", self.root / "dmg"):
            if path.is_symlink():
                path.unlink()
            elif path.exists():
                shutil.rmtree(path)

    def write_elsewhere(self):
        """Tauri's build with its target folder moved: the app is written away from ``APP``."""
        self.tauri_build = lambda: shutil.copytree(self.tauri, self.root / "elsewhere/Escuchito.app", symlinks=True)


class CargoTargetTest(OutputsCase):
    def test_a_set_cargo_target_dir_is_refused_by_name_before_anything_is_built(self):
        for value in (str(self.root / "target"), ""):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": value}):
                self.clear()
                tools = Timeline(self.app)
                code, printed = self.main(tools)
                self.assertIn("CARGO_TARGET_DIR", str(code), printed)
                self.assertEqual(tools.calls, [], "the packager ran with CARGO_TARGET_DIR set")


class OlderAppTest(OutputsCase):
    def test_an_older_app_is_removed_and_not_finished_when_tauri_writes_its_app_elsewhere(self):
        shutil.copytree(self.tauri, self.app, symlinks=True)
        (self.app / "Contents/MacOS").mkdir()
        (self.app / "Contents/MacOS/escuchito").write_text("an older shell\n")
        self.write_elsewhere()
        tools = Timeline(self.app)
        code, printed = self.main(tools)
        self.assertIn(f"Tauri's build left no app at {self.app}", str(code), printed)
        self.assertFalse(self.app.exists(), "the older app is still at the packager's path")
        self.assertEqual(tools.calls[-1][:3], ["npm", "run", "build"], "a command ran after Tauri's build")


class LinkedFolderTest(OutputsCase):
    def assert_refused(self, rel, kept, tools, code, printed):
        self.assertIn(f"{self.app / rel} -> {kept / rel}", str(code), printed)
        self.assertEqual((kept / "Contents/Resources/core/keep.txt").read_text(), "not the build's\n")
        self.assertEqual(self.snapshot(kept), sorted(self.snapshot(self.tauri) + [("Contents/Resources/core/keep.txt", False)]))
        self.assertEqual([c for c in tools.calls if c[:3] == ["codesign", "--force", "--options"] or c[0] == "hdiutil"],
                         [], "the app was signed again or imaged")

    def test_a_linked_app_or_folder_left_at_the_apps_path_is_refused_with_nothing_deleted(self):
        self.write_elsewhere()  # so a packager that keeps the old app finishes it
        for rel in FOLDERS:
            with self.subTest(linked=rel or "the app"):
                self.clear()
                kept = self.linked_app(self.app, rel)
                tools = Timeline(self.app)
                code, printed = self.main(tools)
                self.assert_refused(rel, kept, tools, code, printed)
                self.assertTrue((self.app / rel).is_symlink(), "the link was removed")
                self.assertEqual(tools.calls, [], "a command ran past the refusal")

    def test_a_linked_app_or_folder_from_tauris_build_is_refused_and_not_followed_into(self):
        for rel in FOLDERS:
            with self.subTest(linked=rel or "the app"):
                self.clear()
                self.tauri_build = lambda rel=rel: self.kept.append(self.linked_app(self.app, rel))
                self.kept, tools = [], Timeline(self.app)
                code, printed = self.main(tools)
                self.assert_refused(rel, self.kept[0], tools, code, printed)
                self.assertEqual(tools.calls[-1][:3], ["npm", "run", "build"], "a command ran after Tauri's build")


class ImageTest(OutputsCase):
    def final(self):
        conf = json.loads(package_mac.TAURI_CONF.read_text(encoding="utf-8"))
        return self.root / "dmg" / f"{conf['productName']}_{conf['version']}_aarch64.dmg"  # Tauri's name for it

    def earlier_image(self):
        self.final().parent.mkdir(parents=True, exist_ok=True)
        self.final().write_text("an earlier build's image\n")

    def outcome(self, tools):
        try:
            return self.main(tools)[0]
        except (subprocess.CalledProcessError, OSError) as exc:
            return exc

    def changed_identity(self):
        conf = json.loads(package_mac.TAURI_CONF.read_text(encoding="utf-8"))
        conf["bundle"]["macOS"]["signingIdentity"] = "Another Identity"
        changed = self.root / "conf/tauri.conf.json"
        changed.parent.mkdir(exist_ok=True)
        changed.write_text(json.dumps(conf), encoding="utf-8")
        return mock.patch.object(package_mac, "TAURI_CONF", changed)

    def test_a_stop_at_any_step_leaves_nothing_at_the_final_name_and_no_temporary_image(self):
        def failing(*start, image_only=True):
            """``Timeline``'s ``fails``: the command that starts with ``start`` fails (by default, on the image only)."""
            return {"fails": lambda a: a[:len(start)] == list(start) and (a[-1].endswith(".dmg") or not image_only)}
        stops = {"a changed identity": ([], {}, self.changed_identity),  # (the last command run, the tools, the setting)
                 "a set CARGO_TARGET_DIR": ([], {}, lambda: mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": "elsewhere"})),
                 "a SAT-1 miss": (["du"], {"kb": 150_000}, contextlib.nullcontext),
                 "a failed verify of the app": (["codesign", "--verify", "--deep"],
                                                failing("codesign", "--verify", "--deep", image_only=False), contextlib.nullcontext),
                 "a failed signing of the image": (["codesign", "--force"], failing("codesign", "--force", "--sign"),
                                                   contextlib.nullcontext),
                 "a failed verify of the image": (["codesign", "--verify", "--strict"],
                                                  failing("codesign", "--verify", "--strict"), contextlib.nullcontext)}
        for stop, (last, kwargs, setting) in stops.items():
            with self.subTest(stop), setting():
                self.clear()
                self.earlier_image()
                tools = Timeline(self.app, **kwargs)
                self.assertNotIn(self.outcome(tools), (0, None))
                self.assertEqual(tools.calls[-1][:len(last)] if tools.calls else [], last, "the build stopped elsewhere")
                self.assertEqual(list((self.root / "dmg").iterdir()), [], f"an image left after {stop}")

    def test_anything_but_a_regular_file_at_the_final_name_is_refused_by_name_and_left_as_it_is(self):
        kept = self.root / "kept.dmg"
        for kind, make in (("a link", lambda p: p.symlink_to(kept)), ("a folder", lambda p: p.mkdir())):
            with self.subTest(kind):
                self.clear()
                kept.write_text("not the build's\n")
                self.final().parent.mkdir(parents=True, exist_ok=True)
                make(self.final())
                tools = Timeline(self.app)
                outcome = self.outcome(tools)
                self.assertEqual(tools.calls, [], "a command ran past the refusal")
                self.assertIsInstance(outcome, str, "stopped by an error, not refused by name")
                self.assertIn(str(self.final()), outcome)
                self.assertEqual((self.final().is_symlink(), self.final().is_dir()), (kind == "a link", kind == "a folder"))
                self.assertEqual(kept.read_text(), "not the build's\n")

    def test_a_good_build_ends_with_one_signed_image_made_under_a_temporary_name(self):
        self.earlier_image()
        tools = Timeline(self.app)
        code, printed = self.main(tools)
        self.assertEqual(code, 0, printed)
        self.assertEqual(list((self.root / "dmg").iterdir()), [self.final()])
        self.assertEqual(self.final().read_text(), "disk image\nsigned\n")
        self.assertEqual(printed.splitlines()[-1], str(self.final()))
        made = next(c for c in tools.calls if c[:2] == ["hdiutil", "create"])
        source, staged = made[made.index("-srcfolder") + 1], made[-1]
        self.assertNotEqual(staged, str(self.final()), "the image was made at its final name")
        self.assertFalse(staged.startswith(source + "/"), "the image was made inside its source folder")
        self.assertEqual([c for c in tools.calls if c[0] == "codesign" and c[-1] == staged],
                         [["codesign", "--force", "--sign", "Escuchito Spike Self-Signed", staged],
                          ["codesign", "--verify", "--strict", "--verbose=2", staged]])


if __name__ == "__main__":
    unittest.main()
