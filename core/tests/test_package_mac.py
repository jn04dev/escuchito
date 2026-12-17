"""build/package_mac.py's pieces that run without Tauri or a signing identity.

PyInstaller rewrites the load commands of every library it collects (lesson L22), so
the packager signs each Mach-O file of the frozen core again with the app's identity, the
core's executable last, before the app is signed whole. After the build it reports any
symlink of the frozen core that the bundle holds as a copy, because each one adds its
target's size to SAT-1's reading. PKG-2: the identifier and identity never change.

``main()`` is run with the build's commands answered by a recorder (``du`` gives the size,
``codesign -dv`` the signature's lines, ``--extract-certificates`` a stand-in leaf
certificate and ``-r-`` a designated requirement naming its hash), so its checks run
without Tauri or the identity:
a size at or over SAT-1's limit exits non-zero once the number is printed; an identity in
``tauri.conf.json`` other than PKG-2's is refused before any command runs; and the app's
``Identifier=`` and ``Authority=`` lines must equal PKG-2's values whole.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]


def _load():
    sys.path.insert(0, str(REPO / "build"))
    spec = importlib.util.spec_from_file_location("package_mac", REPO / "build" / "package_mac.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package_mac = _load()
MACHO = Path("/usr/bin/true")  # a Mach-O file every Mac has


def compat(problems=(), count=1):
    """A stand-in for ``binary_compat.check``'s report (REL-1): ``/usr/bin/true`` is the build
    Mac's own binary, built for its macOS, so the real check is tested in test_binary_compat."""
    report = types.SimpleNamespace(problems=list(problems), count=count,
                                   line=lambda: f"REL-1: stand-in, {len(problems)} refused")
    return types.SimpleNamespace(check=lambda _app: report)


class Tree(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def put(self, rel, source=None, text="not code\n"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if source is not None:
            shutil.copyfile(source, path)
        else:
            path.write_text(text)
        return path


class SigningOrderTest(Tree):
    def test_every_mach_o_file_is_found_libraries_first_and_the_executable_last(self):
        core = self.root / "core"
        self.put("core/escuchito-core", MACHO)
        self.put("core/_internal/libpython3.12.dylib", MACHO)
        self.put("core/_internal/sherpa_onnx/lib/libonnxruntime.dylib", MACHO)
        self.put("core/_internal/numpy/__init__.py")
        self.put("core/_internal/licenses/index.json", text="{}")
        (core / "_internal" / "libonnxruntime.dylib").symlink_to("sherpa_onnx/lib/libonnxruntime.dylib")
        found = [p.relative_to(core).as_posix() for p in package_mac.macho_files(core)]
        self.assertEqual(found, ["_internal/sherpa_onnx/lib/libonnxruntime.dylib",
                                 "_internal/libpython3.12.dylib", "escuchito-core"])


class FlattenedLinksTest(Tree):
    def test_a_symlink_the_bundle_holds_as_a_copy_is_reported_with_its_size(self):
        self.put("out/core/_internal/sherpa_onnx/lib/libonnxruntime.dylib", text="x" * 1000)
        self.put("out/core/_internal/transcribe_cpp_native/_native/libggml.dylib", text="y" * 10)
        (self.root / "out/core/_internal/libonnxruntime.dylib").symlink_to("sherpa_onnx/lib/libonnxruntime.dylib")
        (self.root / "out/core/_internal/libggml.dylib").symlink_to("transcribe_cpp_native/_native/libggml.dylib")
        shutil.copytree(self.root / "out/core", self.root / "app/core", symlinks=True)
        (self.root / "app/core/_internal/libonnxruntime.dylib").unlink()
        self.put("app/core/_internal/libonnxruntime.dylib", text="x" * 1000)
        found = package_mac.flattened_links(self.root / "out/core", self.root / "app/core")
        self.assertEqual(found, [("_internal/libonnxruntime.dylib", 1000)])


def signature(identifier="com.escuchito.desktop", authority="Escuchito Spike Self-Signed"):
    return (f"Executable=/Apps/Escuchito.app/Contents/MacOS/escuchito\nIdentifier={identifier}\n"
            "Format=app bundle with Mach-O thin (arm64)\nCodeDirectory v=20500 size=1 flags=0x0(none)\n"
            f"Authority={authority}\nSigned Time=20 Nov 2026\nTeamIdentifier=not set\n")


# A stand-in for the identity's certificate (DER bytes in a real build), and its SHA-1: the
# hash a designated requirement names as H"...".
CERTIFICATE = b"0\x82 stand-in leaf certificate of the identity\n"
CERTIFICATE_HASH = hashlib.sha1(CERTIFICATE).hexdigest()


def requirement(cert_hash, identifier="com.escuchito.desktop"):
    """``codesign -d -r-``'s designated requirement, as codesign makes it for a certificate
    that is its own root."""
    return f'designated => identifier "{identifier}" and certificate root = H"{cert_hash}"\n'


class BuildTools:
    """The commands ``main()`` runs, recorded and answered without building anything. Every
    file is signed by ``CERTIFICATE`` with a requirement naming it, unless ``certificates``
    or ``requirements`` (by the end of a file's path) say otherwise; a certificate of None
    is an ad hoc signature, which carries none."""

    def __init__(self, kb=100_000, signed=None, certificates=None, requirements=None):
        self.kb, self.signed, self.calls = kb, signed or signature(), []
        self.certificates, self.requirements = certificates or {}, requirements or {}

    def _of(self, table, path, default):
        return next((value for end, value in table.items() if path.endswith(end)), default)

    def __call__(self, argv, **_kwargs):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        out = f"{self.kb}\t{argv[-1]}\n" if argv[0] == "du" else ""
        err = self.signed if argv[:2] in (["codesign", "-dv"], ["codesign", "--display"]) else ""  # the app, a file
        leaf = self._of(self.certificates, argv[-1], CERTIFICATE)
        if argv[:2] == ["codesign", "-d"] and argv[2].startswith("--extract-certificates=") and leaf is not None:
            Path(argv[2].split("=", 1)[1] + "0").write_bytes(leaf)
        if argv[:3] == ["codesign", "-d", "-r-"]:
            err = f"Executable={argv[-1]}\n"
            out = self._of(self.requirements, argv[-1], None) or (
                requirement(hashlib.sha1(leaf).hexdigest(), Path(argv[-1]).stem) if leaf is not None
                else f'# designated => cdhash H"{"ab" * 20}"\n')
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr=err)


class MainCase(Tree):
    """``main()`` on synthetic folders. ``tauri`` holds the app as Tauri's build leaves it, each
    symlink of the core a full file; the recorded ``npm run build`` writes it (``tauri_build``)."""

    def setUp(self):
        super().setUp()
        self.put("out/core/escuchito-core", MACHO)
        self.put("out/core/_internal/sherpa_onnx/lib/libonnxruntime.dylib", text="x" * 1000)
        (self.root / "out/core/_internal/libonnxruntime.dylib").symlink_to("sherpa_onnx/lib/libonnxruntime.dylib")
        self.app, self.tauri = self.root / "Escuchito.app", self.root / "tauri/Escuchito.app"
        shutil.copytree(self.root / "out/core", self.tauri / "Contents/Resources/core", symlinks=False)
        for name, value in (("CORE_OUT", self.root / "out/core"), ("APP", self.app), ("DMG_DIR", self.root / "dmg"),
                            ("bundle_check", types.SimpleNamespace(check=lambda _app: [])),
                            ("binary_compat", compat())):
            # create: a packager from before the disk image step has no DMG_DIR to patch
            patch = mock.patch.object(package_mac, name, value, create=True)
            patch.start()
            self.addCleanup(patch.stop)
        environ = mock.patch.dict(os.environ)  # the packager refuses a set CARGO_TARGET_DIR
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("CARGO_TARGET_DIR", None)

    def tauri_build(self):
        """What Tauri's build writes: its app, at the packager's ``APP``, in place of one there
        (Tauri 2.11.4 removes an old bundle that ``exists()``; a link, not what it points to)."""
        if self.app.exists():
            self.app.unlink() if self.app.is_symlink() else shutil.rmtree(self.app)
        shutil.copytree(self.tauri, self.app, symlinks=True)

    def wrote(self, argv):
        """What a command the recorder answered with success leaves on disk: Tauri's build its
        app, ``hdiutil`` its image, and the image's signing a mark in it."""
        if argv[:3] == ["npm", "run", "build"]:
            self.tauri_build()
        elif argv[:2] == ["hdiutil", "create"]:
            Path(argv[-1]).write_text("disk image\n")
        elif argv[:2] == ["codesign", "--force"] and argv[-1].endswith(".dmg"):
            with open(argv[-1], "a", encoding="utf-8") as image:
                image.write("signed\n")

    def main(self, tools):
        def run(argv, **kwargs):
            done = tools(argv, **kwargs)
            if done.returncode == 0:
                self.wrote([str(a) for a in argv])
            return done
        commands = types.ModuleType("subprocess")
        commands.__dict__.update(vars(subprocess))
        commands.run = run
        printed = io.StringIO()
        with mock.patch.object(package_mac, "subprocess", commands), contextlib.redirect_stdout(printed):
            try:
                code = package_mac.main()
            except SystemExit as exc:
                code = exc.code
        return code, printed.getvalue()


class SizeTest(MainCase):
    def test_an_app_under_the_limit_exits_0(self):
        code, printed = self.main(BuildTools(kb=149_999))
        self.assertEqual(code, 0, printed)
        self.assertIn("149,999 KB", printed)

    def test_an_app_at_the_limit_exits_non_zero_after_printing_the_size_and_the_links(self):
        code, printed = self.main(BuildTools(kb=150_000))
        self.assertNotIn(code, (0, None), printed)
        self.assertIn("150,000 KB", printed)
        self.assertIn("symlinks bundled as copies: 0, 0 bytes", printed)  # the core is copied in with its links


class SigningIdentityTest(MainCase):
    IDENTIFIER, IDENTITY = "com.escuchito.desktop", "Escuchito Spike Self-Signed"  # PKG-2, word for word

    def test_the_good_lines_pass(self):
        code, printed = self.main(BuildTools(signed=signature(self.IDENTIFIER, self.IDENTITY)))
        self.assertEqual(code, 0, printed)

    def test_a_changed_identity_in_the_config_is_refused_before_anything_runs(self):
        conf = json.loads(package_mac.TAURI_CONF.read_text(encoding="utf-8"))
        for identifier, identity in ((self.IDENTIFIER + ".dev", self.IDENTITY), (self.IDENTIFIER, self.IDENTITY + " 2"),
                                     ("com.example.other", "Another Identity")):
            with self.subTest(identifier=identifier, identity=identity):
                conf["identifier"], conf["bundle"]["macOS"]["signingIdentity"] = identifier, identity
                changed = self.root / "tauri.conf.json"
                changed.write_text(json.dumps(conf), encoding="utf-8")
                tools = BuildTools(signed=signature(identifier, identity))  # Tauri signs as the config says
                with mock.patch.object(package_mac, "TAURI_CONF", changed):
                    code, printed = self.main(tools)
                self.assertNotIn(code, (0, None), printed)
                self.assertEqual(tools.calls, [], "the packager ran with a changed identity")

    def test_a_longer_identifier_or_authority_is_refused(self):
        for signed in (signature(identifier=self.IDENTIFIER + ".dev"), signature(authority=self.IDENTITY + " 2")):
            with self.subTest(signed=signed):
                code, printed = self.main(BuildTools(signed=signed))
                self.assertNotIn(code, (0, None), printed)


class BinaryCompatTest(MainCase):
    """REL-1: a file the declared Macs cannot run stops the build before any disk image."""

    def test_a_passing_check_is_printed_and_the_build_goes_on(self):
        tools = BuildTools()
        code, printed = self.main(tools)
        self.assertEqual(code, 0, printed)
        self.assertIn("REL-1: stand-in, 0 refused", printed)
        self.assertTrue(any(c[:2] == ["hdiutil", "create"] for c in tools.calls))

    def test_a_refused_file_stops_the_build_before_the_disk_image(self):
        refused = "Contents/Resources/core/_internal/libssl.3.dylib: needs macOS 27.0, newer than the app's minimum 26.0"
        tools = BuildTools()
        with mock.patch.object(package_mac, "binary_compat", compat([refused])):
            code, printed = self.main(tools)
        self.assertNotIn(code, (0, None), printed)
        self.assertIn(refused, str(code))
        self.assertFalse(any(c[:2] == ["hdiutil", "create"] for c in tools.calls), "a disk image was made")

    def test_an_app_with_no_mach_o_file_found_stops_the_build(self):
        tools = BuildTools()
        with mock.patch.object(package_mac, "binary_compat", compat(count=0)):
            code, printed = self.main(tools)
        self.assertNotIn(code, (0, None), printed)
        self.assertFalse(any(c[:2] == ["hdiutil", "create"] for c in tools.calls), "a disk image was made")


class IdentityTest(unittest.TestCase):
    def test_the_packager_runs_the_repository_s_binary_check(self):
        self.assertEqual(Path(package_mac.binary_compat.__file__).resolve(), REPO / "build" / "binary_compat.py")

    def test_the_identifier_and_signing_identity_are_0_2_10s(self):
        self.assertEqual(package_mac.bundle_identity(), ("com.escuchito.desktop", "Escuchito Spike Self-Signed"))


if __name__ == "__main__":
    unittest.main()
