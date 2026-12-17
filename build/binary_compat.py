#!/usr/bin/env python3
"""Every Mach-O file an app ships runs on the oldest Mac the app declares (REL-1).

Two checks over every regular Mach-O file in the bundle (a symlink is skipped; the file it
names is checked where it lives in the bundle):

1. arm64 only: a thin arm64 file, or a universal file whose every slice is arm64. Escuchito
   ships for Apple Silicon alone (the updater refuses an archive without an arm64
   executable), so an x86_64 slice is dead weight at best, and a file with no arm64 slice
   cannot load at all.
2. Its minimum macOS (``LC_BUILD_VERSION`` minos for macOS, or ``LC_VERSION_MIN_MACOSX``) is
   at or below the app's ``LSMinimumSystemVersion``. dyld refuses to load a library built for
   a newer macOS than the one running, so one library over the line stops the core on every
   Mac between the two versions, while Finder still opens the app. The build Mac can run a
   newer macOS than the Macs it ships to (a package manager's binaries or a compiler's default
   take the build Mac's version), and a release reaches those Macs by itself through the
   automatic updater, so the build and the release staging both refuse it.

A file with no version command passes: dyld loads it on any macOS. A file whose only
``LC_BUILD_VERSION`` commands are for other platforms is refused (dyld will not load it on
macOS); a "zippered" file that also names macOS is judged by its macOS command.

Standard library only, so ``scripts/stage-release.sh`` can run it with any ``python3``.

Usage: python3 build/binary_compat.py <Escuchito.app>
Exit 0: every file passes; 1: a file fails (each named); 2: the check could not run.
"""
from __future__ import annotations

import os
import plistlib
import struct
import sys
from pathlib import Path

MH_MAGIC = 0xFEEDFACE
MH_MAGIC_64 = 0xFEEDFACF
FAT_MAGIC = 0xCAFEBABE
FAT_MAGIC_64 = 0xCAFEBABF
CPU_TYPE_ARM64 = 0x0100000C
CPU_SUBTYPE_MASK = 0x00FFFFFF  # the high byte holds capability bits (pointer authentication's ABI)
CPU_SUBTYPE_ARM64E = 2
CPU_NAMES = {0x0100000C: "arm64", 0x01000007: "x86_64", 0x7: "i386", 0xC: "arm", 0x12: "ppc"}
LC_VERSION_MIN_MACOSX = 0x24
LC_BUILD_VERSION = 0x32
# The older minimum-version commands of other platforms: a file naming only these is not for macOS.
LC_VERSION_MIN_OTHERS = {0x25: "iOS", 0x2F: "tvOS", 0x30: "watchOS"}
PLATFORM_MACOS = 1
# A universal header with more slices than this is not one: Java class files share the
# magic 0xCAFEBABE and put their version (45 and up) where the slice count would be.
MAX_SLICES = 30
MAX_LOAD_COMMANDS_BYTES = 16 * 1024 * 1024

Version = tuple[int, int, int]


class Malformed(ValueError):
    """A file that starts as Mach-O but whose headers do not hold together."""


def parse_version(text: str) -> Version:
    """``"26.0"`` or ``"26.3.2"`` as a comparable tuple."""
    parts = str(text).strip().split(".")
    if not 1 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"not a macOS version: {text!r}")
    numbers = [int(p) for p in parts] + [0] * (3 - len(parts))
    return numbers[0], numbers[1], numbers[2]


def decode_version(packed: int) -> Version:
    """A Mach-O version word (``xxxx.yy.zz`` in nibbles) as a tuple."""
    return packed >> 16, (packed >> 8) & 0xFF, packed & 0xFF


def show(version: Version) -> str:
    major, minor, patch = version
    return f"{major}.{minor}.{patch}" if patch else f"{major}.{minor}"


def _cpu_name(cputype: int, subtype: int = 0) -> str:
    """``arm64e`` (pointer authentication) is told apart from ``arm64``: an app's own code
    cannot load an arm64e-only library on a stock Mac."""
    cputype, subtype = cputype & 0xFFFFFFFF, subtype & CPU_SUBTYPE_MASK
    if cputype == CPU_TYPE_ARM64 and subtype == CPU_SUBTYPE_ARM64E:
        return "arm64e"
    return CPU_NAMES.get(cputype, f"cpu {cputype:#x}")


def _read_at(fh, offset: int, size: int) -> bytes:
    fh.seek(offset)
    data = fh.read(size)
    if len(data) != size:
        raise Malformed(f"truncated at byte {offset}")
    return data


def _slice(fh, offset: int, limit: int) -> tuple[str, Version | None, str | None]:
    """One thin Mach-O image at ``offset``: its architecture, its macOS minimum (None when it
    names none), and a platform fault (only other platforms named), read from its load commands."""
    head = _read_at(fh, offset, 28)
    magic = struct.unpack("<I", head[:4])[0]
    if magic not in (MH_MAGIC, MH_MAGIC_64):
        # A big-endian thin image (PowerPC; no Apple Silicon Mac loads one) or no image at all.
        if struct.unpack(">I", head[:4])[0] in (MH_MAGIC, MH_MAGIC_64):
            return "big-endian " + _cpu_name(*struct.unpack(">ii", head[4:12])), None, None
        raise Malformed(f"no Mach-O header at byte {offset}")
    cputype, subtype, _ftype, ncmds, sizeofcmds = struct.unpack("<iiIII", head[4:24])
    arch = _cpu_name(cputype, subtype)
    header_size = 32 if magic == MH_MAGIC_64 else 28
    if sizeofcmds > MAX_LOAD_COMMANDS_BYTES or offset + header_size + sizeofcmds > limit:
        raise Malformed("load commands run past the end of the image")
    commands = _read_at(fh, offset + header_size, sizeofcmds)
    macos: list[Version] = []
    others: list[int] = []
    at = 0
    for _ in range(ncmds):
        if at + 8 > len(commands):
            raise Malformed("load commands run past their stated size")
        cmd, cmdsize = struct.unpack_from("<II", commands, at)
        if cmdsize < 8 or at + cmdsize > len(commands):
            raise Malformed(f"load command {cmd:#x} has an impossible size {cmdsize}")
        if cmd == LC_BUILD_VERSION:
            if cmdsize < 24:
                raise Malformed(f"a build version command of {cmdsize} bytes")
            platform, minos = struct.unpack_from("<II", commands, at + 8)
            if platform == PLATFORM_MACOS:
                macos.append(decode_version(minos))
            else:
                others.append(f"platform {platform}")
        elif cmd == LC_VERSION_MIN_MACOSX:
            if cmdsize < 16:
                raise Malformed(f"a minimum version command of {cmdsize} bytes")
            macos.append(decode_version(struct.unpack_from("<I", commands, at + 8)[0]))
        elif cmd in LC_VERSION_MIN_OTHERS:
            others.append(LC_VERSION_MIN_OTHERS[cmd])
        at += cmdsize
    if macos:
        return arch, max(macos), None
    if others:
        return arch, None, "built for " + ", ".join(sorted(set(others))) + ", not macOS"
    return arch, None, None


def read_slices(path: Path) -> list[tuple[str, Version | None, str | None]] | None:
    """Each image of ``path`` as ``(arch, macOS minimum or None, platform fault or None)``, or
    None when ``path`` is not a Mach-O file. Raises ``Malformed`` for a broken one."""
    size = path.stat().st_size
    with open(path, "rb") as fh:
        head = fh.read(8)
        if len(head) < 4:
            return None
        le, be = struct.unpack("<I", head[:4])[0], struct.unpack(">I", head[:4])[0]
        if le in (MH_MAGIC, MH_MAGIC_64) or be in (MH_MAGIC, MH_MAGIC_64):
            return [_slice(fh, 0, size)]
        if be not in (FAT_MAGIC, FAT_MAGIC_64) or len(head) < 8:
            return None
        count = struct.unpack(">I", head[4:8])[0]
        if not 1 <= count <= MAX_SLICES:
            return None  # a Java class file, or no universal header
        wide = be == FAT_MAGIC_64
        entry = 32 if wide else 20
        table = _read_at(fh, 8, count * entry)
        found = []
        for i in range(count):
            if wide:
                cputype, subtype, offset, length = struct.unpack_from(">iiQQ", table, i * entry)
            else:
                cputype, subtype, offset, length = struct.unpack_from(">iiII", table, i * entry)
            if offset + length > size or length < 28:
                raise Malformed(f"slice {i} runs past the end of the file")
            arch = _cpu_name(cputype, subtype)
            if arch != "arm64":
                found.append((arch, None, None))  # refused for its architecture; not read further
                continue
            found.append(_slice(fh, offset, offset + length))
        return found


def judge(slices: list[tuple[str, Version | None, str | None]], rel: str, minimum: Version) -> str | None:
    """Why a file of these ``slices`` cannot run on every Mac from ``minimum`` up, or None."""
    archs = sorted({arch for arch, _, _ in slices})
    if archs != ["arm64"]:
        return f"{rel}: holds {', '.join(archs)}; every file must be arm64 only"
    for _arch, needs, fault in slices:
        if fault:
            return f"{rel}: {fault}"
        if needs is not None and needs > minimum:
            return f"{rel}: needs macOS {show(needs)}, newer than the app's minimum {show(minimum)}"
    return None


def declared_minimum(app: Path) -> Version:
    """The app's ``LSMinimumSystemVersion``."""
    info = Path(app) / "Contents/Info.plist"
    with open(info, "rb") as fh:
        plist = plistlib.load(fh)
    value = plist.get("LSMinimumSystemVersion")
    if not isinstance(value, str):
        raise ValueError(f"{info} has no LSMinimumSystemVersion")
    return parse_version(value)


class Report:
    """The check of one app: how many Mach-O files it holds, the newest macOS minimum any of
    them names, the app's own minimum, and each refused file's reason."""

    def __init__(self, count: int, newest: Version | None, minimum: Version, problems: list[str]):
        self.count, self.newest, self.minimum, self.problems = count, newest, minimum, problems

    def line(self) -> str:
        """One line for the build log."""
        newest = show(self.newest) if self.newest else "none named"
        verdict = "pass" if not self.problems else f"{len(self.problems)} refused"
        return (f"REL-1: {self.count} Mach-O files checked (arm64 only), newest minimum macOS {newest}, "
                f"app minimum {show(self.minimum)}: {verdict}")


def check(app: Path) -> Report:
    """Every regular file of ``app`` read once; symlinks are not followed. Raises
    ``OSError`` or ``ValueError`` when the app's minimum cannot be read."""
    app = Path(app)
    minimum = declared_minimum(app)
    count, newest, found = 0, None, []
    for folder, dirs, files in os.walk(app, followlinks=False):
        dirs.sort()
        for name in sorted(files):
            path = Path(folder) / name
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(app).as_posix()
            try:
                slices = read_slices(path)
            except Malformed as exc:
                count += 1
                found.append(f"{rel}: not a readable Mach-O file ({exc})")
                continue
            except OSError as exc:
                found.append(f"{rel}: could not be read ({exc.strerror or exc})")
                continue
            if slices is None:
                continue
            count += 1
            for _arch, needs, _fault in slices:
                if needs is not None and (newest is None or needs > newest):
                    newest = needs
            problem = judge(slices, rel, minimum)
            if problem:
                found.append(problem)
    return Report(count, newest, minimum, found)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: binary_compat.py <Escuchito.app>", file=sys.stderr)
        return 2
    app = Path(argv[0])
    try:
        report = check(app)
    except (OSError, ValueError, plistlib.InvalidFileException) as exc:
        print(f"binary_compat: cannot check {app}: {exc}", file=sys.stderr)
        return 2
    print(report.line())
    for problem in report.problems:
        print(f"  {problem}")
    if report.count == 0:
        print("  no Mach-O file found: this is not a built app", file=sys.stderr)
        return 2
    return 1 if report.problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
