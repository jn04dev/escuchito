#!/usr/bin/env python3
"""Check the licence notices the app ships (PKG-3) against their recorded sha256 values.

The notices live in ``shell/ui/third_party/licences/``: one folder per component and an
``index.json``, which the Licences screen reads, listing each component and each of its
files with the file's sha256. ``problems`` reports every file that is missing, changed,
outside the folder or not listed. ONNX Runtime's ``LICENSE`` and ``ThirdPartyNotices.txt``
are also pinned here, to the values read from Microsoft's own package (ortnotice lane,
2026-11-19): ``sherpa-onnx-core`` ships that library with no licence file, so the app
supplies its text, and an edit of the text with a matching edit of the index is refused
all the same. If ``sherpa-onnx-core`` is ever re-pinned, the library changes and these two
values are read again.

Which notices are taken from a wheel, and from which wheel file (the package and the
file's path in its ``RECORD``), is fixed here in ``WHEEL_SOURCED``, not read from the
index: the index is the screen's file, and an edit of it must not switch the check off
(TH-2, ADV-5). ``wheel_problems`` compares each of those shipped files with the installed
wheel's ``RECORD`` hash, so an edit of a notice together with its sha256 in the index is
refused too, and a re-pinned wheel whose notice changed is noticed. The index names the
same wheel file for each (``wheel``), so its entry that drops, changes or moves that
provenance is refused, as is an entry naming a wheel for a notice not listed here.

``build/package_core.py`` calls ``problems`` and ``wheel_problems`` and stops before it
freezes anything.

    python3 build/notices.py [<licences folder>]    # exit 0 when clean, 1 with each problem
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import Callable

LICENCES = Path(__file__).resolve().parents[1] / "shell" / "ui" / "third_party" / "licences"
INDEX = "index.json"
PINNED = {
    "onnxruntime/LICENSE": "2f07c72751aed99790b8a4869cf2311df85a860b22ded05fa22803587a48922c",
    "onnxruntime/ThirdPartyNotices.txt": "0e07b95f3a8d6230037707c5c4a2b554d12c4cb67369669ac255635528ffcee2",
}
# Each notice that must come from a wheel: (package, the file's path in its RECORD). A
# re-pinned wheel changes its paths here.
_TCPP, _SHERPA = "transcribe_cpp_native-0.4.2.dist-info/licenses/", "sherpa_onnx-2.0.1.dist-info/licenses/LICENSE"
_NUMPY = "numpy-2.4.6.dist-info/licenses/"
WHEEL_SOURCED: dict[str, tuple[str, str]] = {
    "transcribe-cpp/LICENSE": ("transcribe-cpp-native", _TCPP + "LICENSE"),
    "transcribe-cpp/ggml-LICENSE": ("transcribe-cpp-native", _TCPP + "ggml/LICENSE"),
    "transcribe-cpp/silero_vad-LICENSE": ("transcribe-cpp-native", _TCPP + "src/third_party/silero_vad/LICENSE"),
    "transcribe-cpp/miniz-LICENSE": ("transcribe-cpp-native", _TCPP + "src/third_party/miniz/LICENSE"),
    "sherpa-onnx/LICENSE": ("sherpa-onnx", _SHERPA),
    "3dspeaker-campplus/LICENSE": ("sherpa-onnx", _SHERPA),
    "bleak/LICENSE": ("bleak", "bleak-3.0.2.dist-info/licenses/LICENSE"),
    "pyobjc/LICENSE.txt": ("pyobjc-framework-cocoa", "pyobjc_framework_cocoa-12.2.1.dist-info/licenses/LICENSE.txt"),
    "sounddevice/LICENSE": ("sounddevice", "sounddevice-0.5.5.dist-info/licenses/LICENSE"),
    "portaudio/README.md": ("sounddevice", "_sounddevice_data/portaudio-binaries/README.md"),
    "cffi/LICENSE": ("cffi", "cffi-2.1.0.dist-info/licenses/LICENSE"),
    "pycparser/LICENSE": ("pycparser", "pycparser-3.0.dist-info/licenses/LICENSE"),
    "pyinstaller/COPYING.txt": ("pyinstaller", "pyinstaller-6.21.0.dist-info/licenses/COPYING.txt"),
    **{f"numpy/{rel}": ("numpy", _NUMPY + rel) for rel in (
        "LICENSE.txt", "numpy/_core/include/numpy/libdivide/LICENSE.txt",
        "numpy/_core/src/common/pythoncapi-compat/COPYING", "numpy/_core/src/highway/LICENSE",
        "numpy/_core/src/multiarray/dragon4_LICENSE.txt", "numpy/_core/src/npysort/x86-simd-sort/LICENSE.md",
        "numpy/_core/src/umath/svml/LICENSE", "numpy/fft/pocketfft/LICENSE.md", "numpy/linalg/lapack_lite/LICENSE.txt",
        "numpy/ma/LICENSE", "numpy/random/LICENSE.md", "numpy/random/src/distributions/LICENSE.md",
        "numpy/random/src/mt19937/LICENSE.md", "numpy/random/src/pcg64/LICENSE.md",
        "numpy/random/src/philox/LICENSE.md", "numpy/random/src/sfc64/LICENSE.md", "numpy/random/src/splitmix64/LICENSE.md")},
}
_NONE = object()  # an index entry with no ``wheel`` field


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def problems(root: Path = LICENCES) -> list[str]:
    """Every way the folder differs from its index and the pins; empty when it ships as is."""
    root = Path(root)
    try:
        components = json.loads((root / INDEX).read_text(encoding="utf-8"))["components"]
        listed = {item["path"]: item["sha256"] for c in components for item in c["files"]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"{INDEX}: cannot be read ({exc})"]
    found = []
    base = root.resolve()
    for rel, recorded in listed.items():
        path = (root / rel).resolve()
        if path == base or base not in path.parents:
            found.append(f"{rel}: lies outside the notices folder")
        elif not path.is_file():
            found.append(f"{rel}: missing")
        elif _sha256(path) != recorded:
            found.append(f"{rel}: sha256 {_sha256(path)} differs from the index's {recorded}")
    for rel, pin in PINNED.items():
        path = root / rel
        if rel not in listed:
            found.append(f"{rel}: not listed in {INDEX}")
        if path.is_file() and _sha256(path) != pin:
            found.append(f"{rel}: sha256 {_sha256(path)} differs from the pinned {pin}")
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        if rel != INDEX and rel not in listed:
            found.append(f"{rel}: not listed in {INDEX}")
    return found


def installed_record(package: str, file: str) -> str:
    """The sha256 the installed ``package``'s ``RECORD`` gives ``file`` (urlsafe base64, as
    ``RECORD`` writes it); ``LookupError`` when the package or the file is not there."""
    try:
        files = distribution(package).files or []
    except PackageNotFoundError:
        raise LookupError(f"{package} is not installed") from None
    for path in files:
        if path.as_posix() == file and path.hash is not None and path.hash.mode == "sha256":
            return path.hash.value
    raise LookupError(f"{package}'s RECORD gives no sha256 for {file}")


def wheel_problems(root: Path = LICENCES, *, record_of: Callable[[str, str], str] = installed_record) -> list[str]:
    """For each notice of ``WHEEL_SOURCED``: an index that does not list it, or whose
    entries for it do not all name its wheel file exactly; a wheel or ``RECORD`` entry that
    cannot be found; or a shipped file that differs from that ``RECORD`` hash. And each
    other index entry that names a wheel. Each problem starts with the notice's path."""
    root = Path(root)
    try:
        components = json.loads((root / INDEX).read_text(encoding="utf-8"))["components"]
        named = [(item["path"], item.get("wheel", _NONE)) for c in components for item in c["files"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return [f"{INDEX}: cannot be read ({exc})"]
    found = [f"{rel}: {INDEX} names a wheel for it, but the build holds it to none (add it to WHEEL_SOURCED)"
             for rel, wheel in named if wheel is not _NONE and rel not in WHEEL_SOURCED]
    for rel, (package, file) in WHEEL_SOURCED.items():
        given = [wheel for path, wheel in named if path == rel]
        if not given:
            found.append(f"{rel}: not listed in {INDEX}; it ships from {file} in {package}")
        elif any(wheel != {"package": package, "file": file} for wheel in given):
            found.append(f"{rel}: {INDEX} does not name its wheel file, {file} in {package}")
        try:
            recorded = record_of(package, file)
        except LookupError as exc:
            found.append(f"{rel}: {exc}")
            continue
        path = root / rel
        shipped = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).rstrip(b"=").decode() \
            if path.is_file() else None
        if shipped != recorded:
            found.append(f"{rel}: differs from {file} in {package}'s RECORD ({recorded})")
    return found


def main(argv: list[str]) -> int:
    found = problems(Path(argv[0]) if argv else LICENCES)
    for line in found:
        print(line, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
