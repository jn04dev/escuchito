#!/usr/bin/env python3
"""Freeze the core with its native audio helpers. Run with the arm64 build venv.

Before anything is built: the installed versions must equal the pins of the files the app
is built from (PKG-1), numpy must be the one Apple Silicon wheel the engine file's hash
allows, and the licence notices must match their recorded sha256 values (PKG-3). After the
build, ``build/bundle_check.py`` refuses a frozen core that holds an old engine package,
a model file or ``escuchito_core.jev`` (REM-4, MOD-1, SAT-19), where PyInstaller left it,
before it is moved to ``build/out/core``, the folder Tauri bundles the core from.
"""
from __future__ import annotations
import argparse
from importlib.metadata import PackageNotFoundError, distribution, version
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from typing import Callable, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "build"))
import bundle_check  # noqa: E402 - build/bundle_check.py
import notices  # noqa: E402 - build/notices.py

# The files the app is built from, in the install order core/requirements.txt gives. The
# test-only file is not one of them: nothing it pins may ship (REM-5).
PIN_FILES = (ROOT / "core/requirements-engine.txt", ROOT / "core/requirements.txt",
             ROOT / "core/requirements-build.txt")
# The smaller of numpy 2.4.6's two Apple Silicon wheels, the one the engine file's hash
# names (T0-3): numpy-2.4.6-cp312-cp312-macosx_14_0_arm64.whl.
NUMPY_TAG = "cp312-cp312-macosx_14_0_arm64"
# The packages the frozen core carries in full: the engine, the speaker pipeline and numpy.
COLLECT_ALL = ("transcribe_cpp", "transcribe_cpp_native", "sherpa_onnx", "numpy")
# The app's minimum macOS (shell/src-tauri/tauri.conf.json), for the summary helper.
HELPER_TARGET = "arm64-apple-macosx26.0"
_PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read_pins(files: Iterable[Path]) -> dict[str, str]:
    """``{normalised name: version}`` of every requirement line; each must be ``name==version``."""
    pins = {}
    for path in files:
        for line in Path(path).read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            match = _PIN.match(line.split()[0])
            if match is None:
                raise ValueError(f"{path}: not an exact pin: {line}")
            pins[_norm(match[1])] = match[2]
    return pins


def _numpy_wheel() -> str:
    return distribution("numpy").read_text("WHEEL") or ""


def environment_problems(pins: Mapping[str, str], *, version_of: Callable[[str], str] = version,
                         numpy_wheel: Callable[[], str] = _numpy_wheel) -> list[str]:
    """Every pinned package not installed at its pin, and a numpy of another build."""
    found = []
    for name, pinned in sorted(pins.items()):
        try:
            installed = version_of(name)
        except PackageNotFoundError:
            found.append(f"{name}: not installed (pinned {pinned})")
            continue
        if installed != pinned:
            found.append(f"{name}: installed {installed}, pinned {pinned}")
    tags = [line.split(":", 1)[1].strip() for line in numpy_wheel().splitlines() if line.startswith("Tag:")]
    if NUMPY_TAG not in tags:
        found.append(f"numpy: installed wheel {', '.join(tags) or 'with no tag'}, allowed {NUMPY_TAG} "
                     "(build the environment fresh, engine file first)")
    return found


def _stop_on(problems: list[str], what: str) -> None:
    if problems:
        raise SystemExit(f"{what}:\n  " + "\n  ".join(problems))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--without-ffmpeg", action="store_true", help="Development only; output cannot ingest compressed files")
    parser.add_argument("--without-summary-helper", action="store_true",
                        help="Development only (a Mac without the FoundationModels macros); output cannot summarise")
    args = parser.parse_args()
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise SystemExit("This build requires the Apple Silicon Python environment")
    _stop_on(environment_problems(read_pins(PIN_FILES)), "The build environment does not match the pins")
    _stop_on(notices.problems() + notices.wheel_problems(),
             f"The licence notices in {notices.LICENCES} do not match their index or their wheels")
    out = ROOT / "build/out"
    out.mkdir(parents=True, exist_ok=True)
    ffmpeg = ROOT / "build/vendor/ffmpeg/bin/ffmpeg"
    opus = ROOT / "build/vendor/opus/libopus.dylib"
    if not opus.exists():
        raise SystemExit("Run build/vendor_audio.py first (libopus is missing)")
    if not ffmpeg.exists() and not args.without_ffmpeg:
        raise SystemExit("Run build/vendor_audio.py first (ffmpeg is missing)")
    audio_notices = (
        ROOT / "build/vendor/ffmpeg/COPYING.LGPLv2.1",
        ROOT / "build/vendor/ffmpeg/LICENSE.md",
        ROOT / "build/vendor/opus/LICENSE.txt",
        ROOT / "build/vendor/opus/VERSION.txt",
        ROOT / "build/ffmpeg.md",
    )
    missing_notices = [path for path in audio_notices if not path.is_file()]
    if missing_notices:
        raise SystemExit("Missing bundled audio notices: " + ", ".join(map(str, missing_notices)))
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--name", "escuchito-core",
           "--distpath", str(out / "frozen"), "--workpath", str(out / "pyinstaller"),
           "--specpath", str(out), "--paths", str(ROOT / "core"),
           "--runtime-hook", str(ROOT / "build/frozen_runtime.py"),
           "--add-data", f"{ROOT / 'core/escuchito_core/db/schema.sql'}:escuchito_core/db",
           "--add-data", f"{ROOT / 'core/escuchito_core/models/catalog.json'}:escuchito_core/models",
           "--add-data", f"{notices.LICENCES}:licenses",
           "--add-data", f"{ROOT / 'build/vendor/ffmpeg/COPYING.LGPLv2.1'}:licenses/ffmpeg",
           "--add-data", f"{ROOT / 'build/vendor/ffmpeg/LICENSE.md'}:licenses/ffmpeg",
           "--add-data", f"{ROOT / 'build/vendor/opus/LICENSE.txt'}:licenses/opus",
           "--add-data", f"{ROOT / 'build/vendor/opus/VERSION.txt'}:licenses/opus",
           "--add-data", f"{ROOT / 'build/ffmpeg.md'}:licenses/escuchito",
           "--add-binary", f"{opus}:bin", "--exclude-module", "torch", "--exclude-module", "pytest"]
    if not args.without_summary_helper:
        # review.helper_path finds it here when the core runs from source.
        summary_helper = ROOT / "build/escuchito-summarize"
        subprocess.run(["xcrun", "swiftc", "-parse-as-library", "-target", HELPER_TARGET,
                        str(ROOT / "build/summarize.swift"), "-o", str(summary_helper)], check=True)
        cmd += ["--add-binary", f"{summary_helper}:bin"]
    for module in COLLECT_ALL:
        cmd += ["--collect-all", module]
    for module in ("escuchito_core", "bleak.backends.corebluetooth"):
        cmd += ["--collect-submodules", module]
    for module in ("sounddevice", "_cffi_backend", "Foundation", "CoreBluetooth", "objc"):
        cmd += ["--hidden-import", module]
    if ffmpeg.exists():
        cmd += ["--add-binary", f"{ffmpeg}:bin"]
    cmd.append(str(ROOT / "build/core_entry.py"))
    env = os.environ.copy()
    env.setdefault("PYINSTALLER_CONFIG_DIR", str(out / "pyinstaller-cache"))
    subprocess.run(cmd, check=True, cwd=ROOT, env=env)
    source = out / "frozen/escuchito-core"
    destination = out / "core"
    # Checked where PyInstaller left it, so a refused core never reaches the folder Tauri
    # bundles from; an earlier core there stays as it was.
    _stop_on(bundle_check.check(source), f"The frozen core in {source} holds what must not ship")
    # Destination is exclusively generated by this script and never holds user data.
    if destination.exists():
        from datetime import datetime, timezone
        destination.rename(out / ("core-before-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")))
    shutil.copytree(source, destination, symlinks=True)
    print(destination / "escuchito-core")


if __name__ == "__main__":
    main()
