"""build/binary_compat.py (REL-1): every Mach-O file an app ships is arm64 only and needs no
newer macOS than the app's ``LSMinimumSystemVersion``.

The files are built here, byte by byte, as the Mach-O format lays them out (a 64-bit header,
then load commands; a universal file's big-endian slice table in front), so the check runs on
any machine and no test depends on the macOS of the Mac it runs on.
"""
import contextlib
import importlib.util
import io
import os
import plistlib
import struct
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("binary_compat", REPO / "build" / "binary_compat.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bc = _load()

ARM64, X86_64 = 0x0100000C, 0x01000007
PLATFORM_IOS, PLATFORM_MACCATALYST = 2, 6


def packed(version: str) -> int:
    major, minor, patch = (list(map(int, version.split("."))) + [0, 0])[:3]
    return (major << 16) | (minor << 8) | patch


def build_version(minos: str, platform: int = 1) -> bytes:
    """LC_BUILD_VERSION with no tool entries."""
    return struct.pack("<IIIIII", 0x32, 24, platform, packed(minos), packed("27.0"), 0)


def version_min(version: str) -> bytes:
    """LC_VERSION_MIN_MACOSX."""
    return struct.pack("<IIII", 0x24, 16, packed(version), packed("27.0"))


def other_command() -> bytes:
    """LC_UUID, a command the check reads past."""
    return struct.pack("<II", 0x1B, 24) + b"\x11" * 16


def thin(cputype: int = ARM64, commands=(), *, magic: int = 0xFEEDFACF, pad: int = 64, subtype: int = 0) -> bytes:
    """A thin 64-bit Mach-O image: header, load commands, then filler."""
    body = b"".join(commands)
    header = struct.pack("<IiIIIIII", magic, cputype, subtype, 6, len(commands), len(body), 0, 0)
    return header + body + b"\0" * pad


def universal(*images: tuple[int, bytes], wide: bool = False) -> bytes:
    """A universal file of ``(cputype, image)`` slices, each at a 4 KiB boundary; ``wide``
    writes the 64-bit header (FAT_MAGIC_64, 32-byte entries)."""
    table = b""
    data = b""
    offset = 4096
    for cputype, image in images:
        if wide:
            table += struct.pack(">iiQQII", cputype, 0, offset, len(image), 12, 0)
        else:
            table += struct.pack(">iiIII", cputype, 0, offset, len(image), 12)
        data += image + b"\0" * (4096 - len(image) % 4096)
        offset += len(image) + (4096 - len(image) % 4096)
    head = struct.pack(">II", 0xCAFEBABF if wide else 0xCAFEBABE, len(images)) + table
    return head + b"\0" * (4096 - len(head)) + data


class AppCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name) / "Escuchito.app"
        self.info(minimum="26.0")
        self.put("Contents/MacOS/escuchito", thin(commands=[build_version("11.0")]))

    def info(self, **values):
        plist = {"CFBundleIdentifier": "com.escuchito.desktop"}
        if "minimum" in values:
            plist["LSMinimumSystemVersion"] = values["minimum"]
        path = self.app / "Contents/Info.plist"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(plistlib.dumps(plist))

    def put(self, rel: str, data: bytes) -> Path:
        path = self.app / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def problems(self) -> list[str]:
        return bc.check(self.app).problems


class MinimumVersionTest(AppCase):
    def test_a_file_at_or_below_the_app_s_minimum_passes(self):
        for minos in ("11.0", "14.0", "26.0"):
            with self.subTest(minos=minos):
                self.put("Contents/Resources/core/_internal/libx.dylib", thin(commands=[build_version(minos)]))
                self.assertEqual(self.problems(), [])

    def test_a_file_built_for_a_newer_macos_is_refused_by_name(self):
        for minos in ("26.0.1", "26.4", "27.0"):
            with self.subTest(minos=minos):
                self.put("Contents/Resources/core/_internal/libssl.3.dylib",
                         thin(commands=[other_command(), build_version(minos)]))
                found = self.problems()
                self.assertEqual(len(found), 1, found)
                self.assertIn("Contents/Resources/core/_internal/libssl.3.dylib", found[0])
                self.assertIn(f"needs macOS {minos},", found[0])
                self.assertIn("minimum 26.0", found[0])

    def test_the_app_s_own_minimum_sets_the_line(self):
        self.info(minimum="27.0")
        self.put("Contents/Resources/core/libnew.dylib", thin(commands=[build_version("27.0")]))
        self.assertEqual(self.problems(), [])
        self.info(minimum="26.3.2")
        self.assertEqual(len(self.problems()), 1)

    def test_the_older_version_min_command_is_read_too(self):
        self.put("Contents/Resources/core/old.so", thin(commands=[version_min("10.13")]))
        self.assertEqual(self.problems(), [])
        self.put("Contents/Resources/core/old.so", thin(commands=[version_min("27.0")]))
        self.assertEqual(len(self.problems()), 1)

    def test_a_file_that_names_no_version_passes(self):
        self.put("Contents/Resources/core/plain.so", thin(commands=[other_command()]))
        self.assertEqual(self.problems(), [])

    def test_a_file_for_another_platform_only_is_refused(self):
        self.put("Contents/Resources/core/ios.dylib", thin(commands=[build_version("17.0", PLATFORM_IOS)]))
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("not macOS", found[0])

    def test_a_file_naming_only_an_older_other_platform_command_is_refused(self):
        for cmd, name in ((0x25, "iOS"), (0x2F, "tvOS"), (0x30, "watchOS")):
            with self.subTest(platform=name):
                self.put("Contents/Resources/core/old.dylib", thin(commands=[struct.pack("<IIII", cmd, 16, packed("9.0"), 0)]))
                found = self.problems()
                self.assertEqual(len(found), 1, found)
                self.assertIn(f"built for {name}, not macOS", found[0])

    def test_an_undersized_version_command_is_refused(self):
        for command in (struct.pack("<IIII", 0x32, 16, 1, packed("26.0")), struct.pack("<II", 0x24, 8)):
            with self.subTest(command=command.hex()):
                self.put("Contents/Resources/core/short.dylib", thin(commands=[command]))
                found = self.problems()
                self.assertEqual(len(found), 1, found)
                self.assertIn("not a readable Mach-O file", found[0])

    def test_a_zippered_file_is_judged_by_its_macos_command(self):
        commands = [build_version("26.0"), build_version("99.0", PLATFORM_MACCATALYST)]
        self.put("Contents/Resources/core/zippered.dylib", thin(commands=commands))
        self.assertEqual(self.problems(), [])

    def test_the_newest_minimum_and_the_count_are_reported(self):
        self.put("Contents/Resources/core/a.dylib", thin(commands=[build_version("14.0")]))
        self.put("Contents/Resources/core/b.dylib", thin(commands=[build_version("26.0")]))
        report = bc.check(self.app)
        self.assertEqual((report.count, report.newest, report.minimum), (3, (26, 0, 0), (26, 0, 0)))
        self.assertIn("3 Mach-O files", report.line())
        self.assertIn("newest minimum macOS 26.0", report.line())
        self.assertTrue(report.line().endswith(": pass"))


class ArchitectureTest(AppCase):
    def test_an_x86_64_file_is_refused(self):
        self.put("Contents/Resources/core/intel.dylib", thin(X86_64, [build_version("11.0")]))
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("x86_64", found[0])

    def test_a_universal_file_with_an_intel_slice_is_refused(self):
        data = universal((X86_64, thin(X86_64, [build_version("10.13")])), (ARM64, thin(commands=[build_version("11.0")])))
        self.put("Contents/Resources/core/fat.dylib", data)
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("arm64, x86_64", found[0])

    def test_a_universal_file_of_arm64_alone_is_judged_by_its_slice(self):
        self.put("Contents/Resources/core/fat.dylib", universal((ARM64, thin(commands=[build_version("26.0")]))))
        self.assertEqual(self.problems(), [])
        self.put("Contents/Resources/core/fat.dylib", universal((ARM64, thin(commands=[build_version("27.0")]))))
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("needs macOS 27.0", found[0])

    def test_an_arm64e_file_is_refused(self):
        for subtype in (2, 0x80000002):  # arm64e, and arm64e with its ABI capability bit set
            with self.subTest(subtype=hex(subtype)):
                self.put("Contents/Resources/core/pac.dylib", thin(commands=[build_version("26.0")], subtype=subtype))
                found = self.problems()
                self.assertEqual(len(found), 1, found)
                self.assertIn("arm64e", found[0])
        self.put("Contents/Resources/core/pac.dylib", thin(commands=[build_version("26.0")], subtype=0x80000000))
        self.assertEqual(self.problems(), [], "arm64 with only a capability bit is plain arm64")

    def test_a_universal_file_with_an_arm64e_slice_is_refused(self):
        data = universal((ARM64, thin(commands=[build_version("26.0")])),
                         (ARM64, thin(commands=[build_version("26.0")], subtype=2)))
        data = bytearray(data)
        struct.pack_into(">i", data, 8 + 20 + 4, 2)  # the slice table names the subtype too: the second entry's
        self.put("Contents/Resources/core/fat.dylib", bytes(data))
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("arm64, arm64e", found[0])

    def test_a_64_bit_universal_header_is_read(self):
        self.put("Contents/Resources/core/fat64.dylib", universal((ARM64, thin(commands=[build_version("26.0")])), wide=True))
        self.assertEqual(self.problems(), [])
        self.put("Contents/Resources/core/fat64.dylib", universal((ARM64, thin(commands=[build_version("27.0")])), wide=True))
        self.assertIn("needs macOS 27.0", self.problems()[0])
        mixed = universal((X86_64, thin(X86_64)), (ARM64, thin(commands=[build_version("26.0")])), wide=True)
        self.put("Contents/Resources/core/fat64.dylib", mixed)
        self.assertIn("arm64, x86_64", self.problems()[0])

    def test_a_big_endian_file_is_refused(self):
        for cputype in (0x12, ARM64):
            with self.subTest(cputype=hex(cputype)):
                image = struct.pack(">IiiIIIII", 0xFEEDFACF, cputype, 0, 6, 0, 0, 0, 0) + b"\0" * 64
                self.put("Contents/Resources/core/be.dylib", image)
                found = self.problems()
                self.assertEqual(len(found), 1, found)
                self.assertIn("big-endian", found[0])

    def test_a_32_bit_file_is_refused(self):
        image = struct.pack("<IiiIIII", 0xFEEDFACE, 0x7, 0, 6, 0, 0, 0) + b"\0" * 64
        self.put("Contents/Resources/core/i386.so", image)
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("i386", found[0])


class WhatIsReadTest(AppCase):
    def test_files_that_are_not_mach_o_are_not_counted(self):
        self.put("Contents/Resources/core/base_library.zip", b"PK\x03\x04" + b"\0" * 64)
        self.put("Contents/Resources/core/notes.txt", b"plain text\n")
        self.put("Contents/Resources/core/empty", b"")
        report = bc.check(self.app)
        self.assertEqual((report.count, report.problems), (1, []))

    def test_a_java_class_file_is_not_taken_for_a_universal_file(self):
        self.put("Contents/Resources/core/Thing.class", struct.pack(">IHH", 0xCAFEBABE, 0, 52) + b"\0" * 64)
        report = bc.check(self.app)
        self.assertEqual((report.count, report.problems), (1, []))

    def test_symlinks_are_not_followed(self):
        outside = Path(self.app).parent / "outside.dylib"
        outside.write_bytes(thin(X86_64, [build_version("27.0")]))
        link = self.app / "Contents/Resources/core/link.dylib"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside)
        os.symlink(Path(self.app).parent, self.app / "Contents/Resources/loop")
        self.assertEqual(self.problems(), [])

    def test_a_truncated_mach_o_file_is_refused(self):
        whole = thin(commands=[build_version("26.0")], pad=0)
        self.put("Contents/Resources/core/cut.dylib", whole[:40])
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("not a readable Mach-O file", found[0])

    def test_load_commands_that_overrun_are_refused(self):
        image = bytearray(thin(commands=[build_version("26.0")], pad=0))
        struct.pack_into("<I", image, 16, 5)  # five commands stated, one present
        self.put("Contents/Resources/core/overrun.dylib", bytes(image))
        self.assertEqual(len(self.problems()), 1)

    def test_a_universal_slice_past_the_end_is_refused(self):
        data = bytearray(universal((ARM64, thin(commands=[build_version("26.0")]))))
        struct.pack_into(">I", data, 8 + 8, 1 << 30)  # the slice's offset
        self.put("Contents/Resources/core/badfat.dylib", bytes(data))
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("past the end", found[0])


class VersionTest(unittest.TestCase):
    def test_versions_parse_and_compare(self):
        self.assertEqual(bc.parse_version("26"), (26, 0, 0))
        self.assertEqual(bc.parse_version("26.3.2"), (26, 3, 2))
        self.assertLess(bc.parse_version("26.0"), bc.parse_version("26.3.2"))
        self.assertEqual(bc.decode_version(packed("26.3.2")), (26, 3, 2))
        self.assertEqual(bc.show((26, 0, 0)), "26.0")
        self.assertEqual(bc.show((26, 3, 2)), "26.3.2")

    def test_a_bad_version_is_refused(self):
        for text in ("", "26.x", "1.2.3.4", "-1"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                bc.parse_version(text)


class MainTest(AppCase):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bc.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_a_clean_app_exits_0(self):
        code, out, _ = self.run_main(str(self.app))
        self.assertEqual(code, 0)
        self.assertIn("REL-1: 1 Mach-O files", out)

    def test_a_refused_file_exits_1_and_is_named(self):
        self.put("Contents/Resources/core/new.dylib", thin(commands=[build_version("27.0")]))
        code, out, _ = self.run_main(str(self.app))
        self.assertEqual(code, 1)
        self.assertIn("Contents/Resources/core/new.dylib: needs macOS 27.0", out)

    def test_an_app_it_cannot_check_exits_2(self):
        self.info()  # no LSMinimumSystemVersion
        self.assertEqual(self.run_main(str(self.app))[0], 2)
        self.assertEqual(self.run_main(str(self.app.parent / "Missing.app"))[0], 2)
        self.assertEqual(self.run_main()[0], 2)

    def test_an_app_with_no_mach_o_file_exits_2(self):
        (self.app / "Contents/MacOS/escuchito").write_bytes(b"#!/bin/sh\n")
        self.assertEqual(self.run_main(str(self.app))[0], 2)


class ReleaseScriptTest(unittest.TestCase):
    def test_stage_release_runs_the_check_before_it_signs(self):
        script = (REPO / "scripts/stage-release.sh").read_text(encoding="utf-8")
        check = script.index('build/binary_compat.py" "${APP_PATH}"')
        self.assertLess(check, script.index("/usr/bin/ditto -c -k"))
        self.assertLess(check, script.index("sign_payload(make_payload)"))


if __name__ == "__main__":
    unittest.main()
