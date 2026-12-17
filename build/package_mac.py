#!/usr/bin/env python3
"""Build a self-contained Escuchito.app and drag-to-Applications DMG. Run on the Mac that
holds the signing identity, with the arm64 build venv.

0. The app an earlier build left at the app's fixed path is removed, and a set
   ``CARGO_TARGET_DIR`` is refused, before anything is built: Tauri writes the app under
   cargo's target folder, so with it moved the packager would finish an older app. A
   ``build.target-dir`` in a cargo config file moves it too; the build then stops, since
   Tauri left no app at the fixed path. No folder is removed or replaced through a link.
1. ``build/package_core.py`` freezes the core (it checks the pins and the notices first,
   and the frozen core's content after). A symlink of the frozen core that is absolute,
   or that leads out of the core, stops the build by name before anything is signed: an
   app must not carry a link to the disk of the Mac that built it.
2. Every Mach-O file of the frozen core is signed again with the app's identity and
   verified, the core's executable last. PyInstaller rewrites the load commands of every
   library it collects, which invalidates the publisher's signature, and signs them ad hoc;
   a library whose install name was edited must be signed again before the app is
   signed whole (PKG-2, lesson L22). Never ad hoc in place of the identity (lesson L5).
3. The shell is built and signed by Tauri (``npm run build -- --bundles app``), with the
   identifier and identity of 0.2.10 from ``shell/src-tauri/tauri.conf.json`` (PKG-2).
   The app only: a disk image Tauri made would hold the copy of the core that step 4 replaces.
4. Tauri copies each file symlink of the core into the app as a full file (B1: eight
   links, 52,308,128 bytes, SAT-1 missed). So the app's core is replaced with a copy of
   the frozen core that keeps every symlink and file mode, and the app is signed again,
   once and whole, as Tauri signs it: the same identity, the hardened runtime and the
   entitlements file ``tauri.conf.json`` names. The core's libraries keep their signatures.
5. The app is verified (``codesign --verify --deep --strict``; its ``Identifier=`` line
   and its first ``Authority=`` line equal PKG-2's values whole; and one signer check,
   ``signer_problem``, for the app and each Mach-O file of its core: the certificate that
   actually signs it is ``PKG2_CERTIFICATE``, or the app's own, printed to record, while
   none is recorded, and its designated requirement allows that certificate alone), checked by
   ``build/bundle_check.py`` (MOD-1, REM-4, SAT-19, SAT-22), checked by
   ``build/binary_compat.py`` (REL-1: every Mach-O file arm64 only and needing no newer
   macOS than the app's ``LSMinimumSystemVersion``), and measured: ``du -sk``
   (SAT-1, under 150,000), and every symlink of the frozen core that the bundle holds as
   a copy, with the bytes each adds. A size at or over the limit exits 1 once both are
   printed, so the number still reaches the operator (plan 7.2, R14-3) and a calling script
   stops (ruling P6-R).
6. Only then, from the checked app, the disk image: the app beside an ``Applications``
   link, made by the system's ``hdiutil``, signed with the same identity and verified,
   all under a temporary name; only then is it moved onto its final name. An earlier
   build's image at that name is removed when the build starts, so after a stop at any
   step no image there reads as this build's.

PKG-2's two values are constants here, not read from the file they protect: the packager
refuses to start when ``tauri.conf.json`` names others, since a changed identity loses the
microphone and Bluetooth permissions on install (lesson L5).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "build"))
import bundle_check  # noqa: E402 - build/bundle_check.py
import binary_compat  # noqa: E402 - build/binary_compat.py

CORE_OUT = ROOT / "build/out/core"
TAURI_CONF = ROOT / "shell/src-tauri/tauri.conf.json"
APP = ROOT / "shell/src-tauri/target/release/bundle/macos/Escuchito.app"
BUNDLED_CORE = "Contents/Resources/core"  # where tauri.conf.json's resources put the core
DMG_DIR = ROOT / "shell/src-tauri/target/release/bundle/dmg"  # where Tauri put its disk image
SIZE_LIMIT_KB = 150_000  # SAT-1, NFR-1
IDENTIFIER = "com.escuchito.desktop"  # PKG-2: MUST NOT change (lesson L5)
SIGNING_IDENTITY = "Escuchito Spike Self-Signed"  # PKG-2: MUST NOT change (lesson L5)
# PKG-2's certificate, by its SHA-1, the hash a designated requirement names (``H"..."``):
# macOS ties the microphone and Bluetooth grants to it, not to the name, so a new
# certificate of the same name loses them. None until it is read from a build on the Mac
# that holds the identity (deferred L14 row 16); until then each build prints its own.
PKG2_CERTIFICATE: str | None = None
# A requirement's hashes, quoted strings and comments, read left to right in its one line: a
# hash only where a token starts with H", a string as codesign prints it (Apple's lexer takes
# only \"; its printer writes \" and \\), and a comment (/* */, // or #) running over quotes.
# On that line neither a string nor a comment can hide an operator or supply a hash (RG1-1).
# The printer writes a line break in a name raw, so a requirement can run onto the next line:
# that is refused, not read (RG2-1).
_LEXEMES = re.compile(r'(?<![\w.])H"([0-9a-fA-F]*)"|"(?:[^"\\]|\\.)*"|/\*.*?\*/|//.*|#.*')
# Mach-O magic numbers, thin and fat, 32 and 64 bit, either byte order.
_MACHO = {b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",
          b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"}


def _conf() -> dict:
    return json.loads(TAURI_CONF.read_text(encoding="utf-8"))


def bundle_identity() -> tuple[str, str]:
    """The app's identifier and signing identity, as the shell's configuration gives them."""
    conf = _conf()
    return conf["identifier"], conf["bundle"]["macOS"]["signingIdentity"]


def entitlements_path() -> Path:
    """The entitlements file the shell's configuration names, from the folder that holds the
    configuration, as Tauri reads it when it signs the app."""
    return TAURI_CONF.parent / _conf()["bundle"]["macOS"]["entitlements"]


def _is_macho(path: Path) -> bool:
    with path.open("rb") as handle:
        return handle.read(4) in _MACHO


def macho_files(core: Path) -> list[Path]:
    """The frozen core's Mach-O files (not symlinks), deepest first, its executable last."""
    files = [p for p in Path(core).rglob("*") if p.is_file() and not p.is_symlink() and _is_macho(p)]
    return sorted(files, key=lambda p: (p.parent == Path(core), -len(p.relative_to(core).parts), str(p)))


def sign_core(core: Path, identity: str) -> int:
    """Sign every Mach-O file of the frozen core with ``identity`` and verify each."""
    files = macho_files(core)
    for path in files:
        subprocess.run(["codesign", "--force", "--sign", identity, "--timestamp=none", str(path)], check=True)
        subprocess.run(["codesign", "--verify", "--strict", str(path)], check=True)
    return len(files)


def flattened_links(core: Path, bundled_core: Path) -> list[tuple[str, int]]:
    """Each symlink of ``core`` that ``bundled_core`` holds as a regular file, with its size."""
    found = []
    for link in sorted(p for p in Path(core).rglob("*") if p.is_symlink()):
        rel = link.relative_to(core)
        copy = Path(bundled_core) / rel
        if copy.is_file() and not copy.is_symlink():
            found.append((rel.as_posix(), copy.stat().st_size))
    return found


def outward_links(core: Path) -> list[str]:
    """Each symlink of ``core`` that is absolute, or that resolves (through any link on the
    way) outside ``core``, as ``core/<path> -> <target>``. An app must not carry a link to
    the disk of the Mac that built it."""
    root = Path(core).resolve()
    found = []
    for link in sorted(p for p in Path(core).rglob("*") if p.is_symlink()):
        target = os.readlink(link)
        if os.path.isabs(target) or not link.resolve().is_relative_to(root):
            found.append(f"core/{link.relative_to(core).as_posix()} -> {target}")
    return found


def refuse_linked(app: Path, outcome: str) -> None:
    """Stop, naming each, when ``app``, its ``Contents`` or its ``Contents/Resources`` is a
    symlink: the packager removes and replaces folders there, never through a link."""
    linked = [f"{p} -> {os.readlink(p)}" for p in (Path(app), Path(app) / "Contents", Path(app) / "Contents/Resources")
              if p.is_symlink()]
    if linked:
        raise SystemExit(f"{app} is, or holds, a symlink where the packager removes or replaces a folder, and it "
                         f"follows no link. {outcome}\n  " + "\n  ".join(linked))


def dmg_path() -> Path:
    """The disk image's one final name, as Tauri named its own (the build is arm64 only)."""
    conf = _conf()
    return DMG_DIR / f"{conf['productName']}_{conf['version']}_aarch64.dmg"


def clear_outputs(app: Path, dmg: Path) -> None:
    """Remove what an earlier build left at this packager's two outputs: the app at ``app``, so
    a build whose app Tauri writes elsewhere has none there to finish, and the image at ``dmg``,
    so a stop at any step leaves none there. A linked app folder, and anything but a regular
    file at ``dmg``, are refused by name, with nothing deleted."""
    refuse_linked(app, "Nothing was deleted or built.")
    if Path(dmg).is_symlink() or (Path(dmg).exists() and not Path(dmg).is_file()):
        raise SystemExit(f"{dmg} is not a regular file, so not an image this packager made. Nothing was deleted or built.")
    Path(dmg).unlink(missing_ok=True)
    if Path(app).exists():
        shutil.rmtree(app)


def bundle_core(core: Path, app: Path) -> Path:
    """Replace the copy of ``core`` that Tauri put in ``app``, where each file symlink is a
    full file, with a copy that keeps every symlink and every file mode as ``core`` has them."""
    refuse_linked(app, "Nothing was signed again.")
    if not Path(app).is_dir():
        raise SystemExit(f"Tauri's build left no app at {app}: cargo's target folder is elsewhere (a build.target-dir "
                         "in a cargo config file?), and the packager finishes only the app it built. Nothing was signed again.")
    bundled = Path(app) / BUNDLED_CORE
    if not bundled.is_dir() or bundled.is_symlink():
        raise SystemExit(f"{app} holds no core at {bundled}: Tauri's build did not copy it. Nothing was signed again.")
    shutil.rmtree(bundled)  # Tauri's copy, made by this build; never user data
    shutil.copytree(core, bundled, symlinks=True)
    return bundled


def sign_app(app: Path, identity: str, entitlements: Path) -> None:
    """Sign ``app`` once, whole, as Tauri signs it: the hardened runtime and the shell's
    entitlements. Not ``--deep``: the core's libraries keep the signatures ``sign_core`` gave them."""
    subprocess.run(["codesign", "--force", "--options", "runtime", "--entitlements", str(entitlements),
                    "--sign", identity, str(app)], check=True)


def make_dmg(app: Path, identity: str) -> Path:
    """A drag-to-Applications disk image of the signed ``app`` at ``dmg_path()``, signed with
    ``identity`` and verified. ``ditto`` copies the app into the image's source folder with
    its symlinks and its signature whole. The image is made, signed and verified in a
    temporary folder beside that one, then moved onto its final name, so the final name
    never holds an image that is unsigned or failed its verify; a stop leaves neither folder."""
    dmg = dmg_path()
    DMG_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DMG_DIR) as staging:
        made = Path(staging) / dmg.name
        with tempfile.TemporaryDirectory(dir=DMG_DIR) as source:
            subprocess.run(["ditto", str(app), str(Path(source) / app.name)], check=True)
            (Path(source) / "Applications").symlink_to("/Applications")
            subprocess.run(["hdiutil", "create", "-volname", app.stem, "-srcfolder", source, "-fs", "HFS+",
                            "-format", "UDZO", "-ov", str(made)], check=True)
        subprocess.run(["codesign", "--force", "--sign", identity, str(made)], check=True)
        subprocess.run(["codesign", "--verify", "--strict", "--verbose=2", str(made)], check=True)
        os.replace(made, dmg)
    return dmg


def _signature(app: Path) -> str:
    return subprocess.run(["codesign", "-dv", "--verbose=2", str(app)], check=True,
                          capture_output=True, text=True).stderr


def signed_as_pkg2(signature: str) -> bool:
    """``codesign -dv``'s ``Identifier=`` line, and its first ``Authority=`` line (the
    signing certificate; the chain follows it), equal PKG-2's values whole."""
    lines = signature.splitlines()
    return ([line for line in lines if line.startswith("Identifier=")] == [f"Identifier={IDENTIFIER}"]
            and [line for line in lines if line.startswith("Authority=")][:1] == [f"Authority={SIGNING_IDENTITY}"])


def leaf_certificate(path: Path) -> str | None:
    """The SHA-1 of the certificate that actually signs ``path`` (the leaf, the first that
    ``codesign --extract-certificates`` writes), lower case; None when it carries none
    (unsigned, or signed ad hoc)."""
    with tempfile.TemporaryDirectory() as folder:
        prefix = Path(folder) / "certificate"
        done = subprocess.run(["codesign", "-d", f"--extract-certificates={prefix}", str(path)],
                              capture_output=True, text=True)
        leaf = Path(f"{prefix}0")
        return hashlib.sha1(leaf.read_bytes()).hexdigest() if done.returncode == 0 and leaf.is_file() else None


def requirement_problem(requirement: str, certificate: str) -> str | None:
    """Why the ``designated =>`` line of ``codesign -d -r-``'s output does not hold the
    signer to ``certificate`` alone: it is missing, cannot be read (it runs past its line,
    as at a line break codesign prints raw in a name), allows another signer (an ``or`` or
    a ``!`` outside a quoted name and a comment), names no certificate hash outside a
    comment, or names another (a ``cdhash`` too). None when it holds."""
    rows = requirement.splitlines()
    lines = [row.split("designated =>", 1)[1] for row in rows if row.lstrip("# ").startswith("designated =>")]
    if len(lines) != 1:
        return "is missing"
    hashes = {m[1].lower() for m in _LEXEMES.finditer(lines[0]) if m[1] is not None}
    bare = _LEXEMES.sub(" ", lines[0])
    if '"' in bare:
        return "cannot be read (a quoted name runs past its line)"
    if not all(re.match(r"Executable=|[# ]*\w+ =>", row) for row in rows if row.strip()):
        return "cannot be read (it runs past its line)"
    if re.search(r"\bor\b|!", bare):
        return "allows another signer"
    if hashes != {certificate.lower()}:
        return f"names {', '.join(sorted(hashes)) or 'no certificate'}, not PKG-2's alone"
    return None


def _requirement(path: Path) -> str:
    done = subprocess.run(["codesign", "-d", "-r-", str(path)], capture_output=True, text=True)
    return done.stdout + done.stderr if done.returncode == 0 else ""


def signer_problem(path: Path, certificate: str | None) -> str | None:
    """The one signer check, for the app and each Mach-O file of its core (TH-3, ADV-6):
    why ``path`` is not signed by ``certificate`` (a SHA-1) alone. The certificate that
    actually signs it must be that one (a name is not enough), and its designated
    requirement must allow that one alone (``requirement_problem``)."""
    actual = leaf_certificate(path)
    if actual is None or certificate is None:
        return f"{path}: signed by no certificate (unsigned or ad hoc)"
    if actual != certificate.lower():
        return f'{path}: signed by certificate H"{actual}", not PKG-2\'s H"{certificate.lower()}"'
    problem = requirement_problem(_requirement(path), certificate)
    return f"{path}: its designated requirement {problem}" if problem else None


def pkg2_certificate(app: Path, recorded: str | None) -> str | None:
    """The certificate the app and its core are held to: the recorded one, or, while none
    is, the app's own, printed to be recorded (deferred L14 row 16)."""
    if recorded is not None:
        return recorded.lower()
    own = leaf_certificate(app)
    named = f'H"{own}"' if own else "none (the app carries no certificate)"
    print(f"PKG-2 certificate: {named}, not recorded yet (deferred L14 row 16): record it as PKG2_CERTIFICATE")
    return own


def main() -> int:
    clear_outputs(APP, dmg_path())
    configured = bundle_identity()
    if configured != (IDENTIFIER, SIGNING_IDENTITY):
        raise SystemExit(f"{TAURI_CONF} names {configured[0]!r} signed by {configured[1]!r}; PKG-2 says "
                         f"{IDENTIFIER!r} by {SIGNING_IDENTITY!r}, and they never change (lesson L5). Nothing was built.")
    if "CARGO_TARGET_DIR" in os.environ:
        raise SystemExit(f"CARGO_TARGET_DIR is set ({os.environ['CARGO_TARGET_DIR']!r}): Tauri would write the app there, "
                         f"and the packager finishes only the app at {APP}. Unset it. Nothing was built.")
    identity, entitlements = SIGNING_IDENTITY, entitlements_path()
    env = os.environ.copy()
    toolchains = [str(Path.home() / ".rustup/toolchains/stable-aarch64-apple-darwin/bin"), "/opt/homebrew/opt/rustup/bin"]
    env["PATH"] = os.pathsep.join(toolchains + [env.get("PATH", "")])
    subprocess.run([sys.executable, str(ROOT / "build/package_core.py")], check=True)
    refused = outward_links(CORE_OUT)
    if refused:
        raise SystemExit(f"{CORE_OUT} holds symlinks that are absolute or lead out of the core; an app must not "
                         "carry a link to this Mac's disk. Nothing was signed:\n  " + "\n  ".join(refused))
    print(f"signed {sign_core(CORE_OUT, identity)} Mach-O files of the frozen core with {identity}")
    subprocess.run(["npm", "run", "check"], cwd=ROOT / "shell", env=env, check=True)
    subprocess.run(["npm", "run", "build", "--", "--bundles", "app"], cwd=ROOT / "shell", env=env, check=True)
    bundle_core(CORE_OUT, APP)
    sign_app(APP, identity, entitlements)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(APP)], check=True)
    signature = _signature(APP)
    if not signed_as_pkg2(signature):
        raise SystemExit(f"{APP} is not signed as {IDENTIFIER} by {SIGNING_IDENTITY} (PKG-2):\n{signature}")
    certificate = pkg2_certificate(APP, PKG2_CERTIFICATE)
    unsigned = [problem for path in [APP, *macho_files(APP / BUNDLED_CORE)] if (problem := signer_problem(path, certificate))]
    if unsigned:
        raise SystemExit(f"Not signed by PKG-2's certificate alone; a certificate of the same name with another hash "
                         "loses the microphone and Bluetooth grants (lesson L5):\n  " + "\n  ".join(unsigned))
    problems = bundle_check.check(APP)
    if problems:
        raise SystemExit("The app holds what must not ship:\n  " + "\n  ".join(problems))
    compat = binary_compat.check(APP)
    print(compat.line())
    if compat.problems or not compat.count:
        raise SystemExit("The app holds files that cannot run on every Mac it declares (REL-1), or none was "
                         "found; no disk image was made:\n  " + "\n  ".join(compat.problems or ["no Mach-O file"]))
    flattened = flattened_links(CORE_OUT, APP / BUNDLED_CORE)
    for rel, size in flattened:
        print(f"symlink bundled as a copy: core/{rel} ({size:,} bytes)")
    print(f"symlinks bundled as copies: {len(flattened)}, {sum(s for _, s in flattened):,} bytes")
    kb = int(subprocess.run(["du", "-sk", str(APP)], check=True, capture_output=True, text=True).stdout.split()[0])
    print(f"SAT-1: du -sk {APP} = {kb:,} KB, limit under {SIZE_LIMIT_KB:,}: {'pass' if kb < SIZE_LIMIT_KB else 'MISS'}")
    print(APP)
    if kb >= SIZE_LIMIT_KB:
        return 1
    print(make_dmg(APP, identity))
    return 0


if __name__ == "__main__":
    sys.exit(main())
