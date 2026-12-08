#!/usr/bin/env python3
"""Read, check, or set Escuchito's version from one source across every manifest (MIG-5).

Locations governed:
  - core/escuchito_core/__init__.py
  - shell/src-tauri/tauri.conf.json
  - shell/src-tauri/Cargo.toml
  - shell/src-tauri/Cargo.lock (the `escuchito` package entry)
  - shell/package.json
  - shell/package-lock.json (top-level `version` and `packages[""].version`)

Usage:
  python3 scripts/set_version.py --check [--root <repo>]
  python3 scripts/set_version.py <version> [--root <repo>]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.]+)?$")
INIT_RE = re.compile(r'^(__version__\s*=\s*")([^"]+)(")', re.MULTILINE)
CARGO_TOML_RE = re.compile(r'(?ms)^(\[package\].*?^version\s*=\s*")([^"]+)(")')
CARGO_LOCK_RE = re.compile(
    r'(?ms)(\[\[package\]\]\s*\nname\s*=\s*"escuchito"\s*\nversion\s*=\s*")([^"]+)(")'
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def validate_version(version: str) -> str:
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise ValueError(f"invalid version {version!r}: expected N.N.N or N.N.N-suffix")
    return version


def _read_regex(path: Path, pattern: re.Pattern[str], label: str) -> str:
    text = path.read_text(encoding="utf-8")
    match = pattern.search(text)
    if not match:
        raise ValueError(f"could not locate version in {label} ({path})")
    return match.group(2)


def _replace_regex(path: Path, pattern: re.Pattern[str], version: str, label: str) -> None:
    text = path.read_text(encoding="utf-8")
    updated, count = pattern.subn(rf"\g<1>{version}\g<3>", text, count=1)
    if count != 1:
        raise ValueError(f"could not update version in {label} ({path})")
    path.write_text(updated, encoding="utf-8")


def read_versions(root: Path = REPO_ROOT) -> dict[str, str]:
    root = Path(root)
    tauri = json.loads((root / "shell/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
    pkg = json.loads((root / "shell/package.json").read_text(encoding="utf-8"))
    lock = json.loads((root / "shell/package-lock.json").read_text(encoding="utf-8"))
    return {
        "core/escuchito_core/__init__.py": _read_regex(
            root / "core/escuchito_core/__init__.py", INIT_RE, "__init__.py"
        ),
        "shell/src-tauri/tauri.conf.json": str(tauri["version"]),
        "shell/src-tauri/Cargo.toml": _read_regex(
            root / "shell/src-tauri/Cargo.toml", CARGO_TOML_RE, "Cargo.toml"
        ),
        "shell/src-tauri/Cargo.lock": _read_regex(
            root / "shell/src-tauri/Cargo.lock", CARGO_LOCK_RE, "Cargo.lock"
        ),
        "shell/package.json": str(pkg["version"]),
        "shell/package-lock.json": str(lock["version"]),
        'shell/package-lock.json#packages[""]': str(lock["packages"][""]["version"]),
    }


def _write_json_version(path: Path, version: str, *, include_root_package: bool = False) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = version
    if include_root_package:
        data["packages"][""]["version"] = version
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def set_versions(version: str, root: Path = REPO_ROOT) -> dict[str, str]:
    validate_version(version)
    root = Path(root)
    _replace_regex(root / "core/escuchito_core/__init__.py", INIT_RE, version, "__init__.py")
    _write_json_version(root / "shell/src-tauri/tauri.conf.json", version)
    _replace_regex(root / "shell/src-tauri/Cargo.toml", CARGO_TOML_RE, version, "Cargo.toml")
    _replace_regex(root / "shell/src-tauri/Cargo.lock", CARGO_LOCK_RE, version, "Cargo.lock")
    _write_json_version(root / "shell/package.json", version)
    _write_json_version(root / "shell/package-lock.json", version, include_root_package=True)
    return read_versions(root)


def check_versions(root: Path = REPO_ROOT) -> tuple[bool, dict[str, str]]:
    versions = read_versions(root)
    canonical = versions["core/escuchito_core/__init__.py"]
    ok = bool(VERSION_RE.fullmatch(canonical)) and all(v == canonical for v in versions.values())
    return ok, versions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read, check, or set Escuchito version.")
    parser.add_argument("version", nargs="?", help="Version to write across all manifests.")
    parser.add_argument("--check", action="store_true", help="Verify all version locations agree.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root.")
    args = parser.parse_args(argv)
    if args.check and args.version:
        parser.error("use either --check or a version argument, not both")
    if not args.check and not args.version:
        parser.error("provide --check or a version argument")
    if args.check:
        ok, versions = check_versions(args.root)
        for loc, val in versions.items():
            print(f"{loc}: {val}")
        return 0 if ok else 1
    try:
        versions = set_versions(args.version, args.root)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for loc, val in versions.items():
        print(f"{loc}: {val}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
