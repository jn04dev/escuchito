#!/usr/bin/env bash
set -euo pipefail

# Stage and Ed25519-sign an Escuchito arm64 macOS release bundle into a staging directory:
#   - Escuchito.app
#   - Escuchito-v<VERSION>-arm64.zip
#   - Escuchito_<VERSION>_aarch64.dmg (when present)
#   - escuchito-latest.json (signed with ~/.config/escuchito/release-signing-key, 0600)
#
# Never touches /Applications/Escuchito.app or commits any private key material.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

APP_PATH="${REPO_ROOT}/shell/src-tauri/target/release/bundle/macos/Escuchito.app"
DMG_PATH=""
OUT_DIR=""
SIGNING_KEY="${ESCUCHITO_RELEASE_SIGNING_KEY:-${HOME}/.config/escuchito/release-signing-key}"
# Public release mirror hosting signed Escuchito macOS releases (overridable via
# ESCUCHITO_RELEASE_REPO or --repo for forks).
RELEASE_REPO="${ESCUCHITO_RELEASE_REPO:-jn04dev/JN-App-Development}"
NOTES=""
BASE_URL=""
BUILD_OVERRIDE=""
SKIP_CODESIGN="0"
ALLOW_UNPINNED_KEY="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app)
      [[ $# -ge 2 ]] || { echo "[stage-release] ERROR: --app requires a path" >&2; exit 1; }
      APP_PATH="$2"; shift 2 ;;
    --dmg)
      [[ $# -ge 2 ]] || { echo "[stage-release] ERROR: --dmg requires a path" >&2; exit 1; }
      DMG_PATH="$2"; shift 2 ;;
    --out-dir)
      [[ $# -ge 2 ]] || { echo "[stage-release] ERROR: --out-dir requires a directory" >&2; exit 1; }
      OUT_DIR="$2"; shift 2 ;;
    --signing-key)
      [[ $# -ge 2 ]] || { echo "[stage-release] ERROR: --signing-key requires a path" >&2; exit 1; }
      SIGNING_KEY="$2"; shift 2 ;;
    --repo)
      [[ $# -ge 2 ]] || { echo "[stage-release] ERROR: --repo requires owner/name" >&2; exit 1; }
      RELEASE_REPO="$2"; shift 2 ;;
    --notes)
      [[ $# -ge 2 ]] || { echo "[stage-release] ERROR: --notes requires text" >&2; exit 1; }
      NOTES="$2"; shift 2 ;;
    --base-url)
      [[ $# -ge 2 ]] || { echo "[stage-release] ERROR: --base-url requires a URL" >&2; exit 1; }
      BASE_URL="$2"; shift 2 ;;
    --build)
      [[ $# -ge 2 ]] || { echo "[stage-release] ERROR: --build requires an integer" >&2; exit 1; }
      BUILD_OVERRIDE="$2"; shift 2 ;;
    --skip-codesign)
      SKIP_CODESIGN="1"; shift ;;
    --allow-unpinned-key)
      ALLOW_UNPINNED_KEY="1"; shift ;;
    -h|--help)
      echo "Usage: $0 [--app <Escuchito.app>] [--dmg <path>] [--out-dir <dir>] [--signing-key <pem>] [--repo <owner/repo>] [--notes <text>] [--base-url <url>] [--build <int>]"
      exit 0 ;;
    *)
      echo "[stage-release] ERROR: Unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ ! -d "${APP_PATH}" || -L "${APP_PATH}" ]]; then
  echo "[stage-release] ERROR: Missing or symlinked Escuchito.app at ${APP_PATH}" >&2
  exit 1
fi

if [[ ! -f "${SIGNING_KEY}" || -L "${SIGNING_KEY}" ]]; then
  echo "[stage-release] ERROR: Missing or symlinked Ed25519 signing key at ${SIGNING_KEY}" >&2
  echo "[stage-release] Generate outside repo: mkdir -p ~/.config/escuchito && chmod 0700 ~/.config/escuchito && openssl genpkey -algorithm ED25519 -out ~/.config/escuchito/release-signing-key && chmod 0600 ~/.config/escuchito/release-signing-key" >&2
  exit 1
fi

INFO_PLIST="${APP_PATH}/Contents/Info.plist"
if [[ ! -f "${INFO_PLIST}" || -L "${INFO_PLIST}" ]]; then
  echo "[stage-release] ERROR: Missing Contents/Info.plist inside ${APP_PATH}" >&2
  exit 1
fi

VERSION="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "${INFO_PLIST}")"
BUNDLE_ID="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "${INFO_PLIST}")"
MIN_OS="$(/usr/libexec/PlistBuddy -c 'Print :LSMinimumSystemVersion' "${INFO_PLIST}")"

if [[ "${BUNDLE_ID}" != "com.escuchito.desktop" ]]; then
  echo "[stage-release] ERROR: Unexpected CFBundleIdentifier '${BUNDLE_ID}'" >&2
  exit 1
fi

if [[ "${SKIP_CODESIGN}" != "1" ]]; then
  /usr/bin/codesign --verify --deep --strict "${APP_PATH}"
fi

# REL-1: every Mach-O file arm64 only and needing no newer macOS than LSMinimumSystemVersion.
# A release reaches every Mac through the automatic updater, so nothing a declared Mac
# cannot load is ever signed into the feed.
python3 "${REPO_ROOT}/build/binary_compat.py" "${APP_PATH}"

if [[ -z "${OUT_DIR}" ]]; then
  OUT_DIR="${HOME}/scratch/escuchito-${VERSION}-staged"
fi
if [[ -z "${OUT_DIR}" || "${OUT_DIR}" == "/" || "${OUT_DIR}" == "${HOME}" || "${OUT_DIR}" == "/Applications" || "${OUT_DIR}" == "${HOME}/Applications" ]]; then
  echo "[stage-release] ERROR: Unsafe --out-dir: '${OUT_DIR}' (never targets /, \$HOME, or Applications)" >&2
  exit 1
fi
python3 - "${OUT_DIR}" <<'PY'
import os, pathlib, sys
out = pathlib.Path(sys.argv[1])
forbidden = [
    pathlib.Path("/"),
    pathlib.Path.home(),
    pathlib.Path("/Applications"),
    pathlib.Path.home() / "Applications",
]
resolved_out = os.path.realpath(out)
for bad in forbidden:
    if resolved_out == os.path.realpath(bad):
        raise SystemExit(f"[stage-release] ERROR: Unsafe --out-dir aliases protected folder {bad}: {out}")
    if out.exists() and bad.exists():
        try:
            if os.path.samefile(out, bad):
                raise SystemExit(f"[stage-release] ERROR: Unsafe --out-dir is the same directory as {bad}: {out}")
        except OSError:
            pass
# Also guard against firmlink/mount aliases of installed Escuchito.app itself.
dest_app = out / "Escuchito.app"
for installed in (pathlib.Path("/Applications/Escuchito.app"), pathlib.Path.home() / "Applications" / "Escuchito.app"):
    if dest_app.exists() and installed.exists():
        try:
            if os.path.samefile(dest_app, installed):
                raise SystemExit(f"[stage-release] ERROR: Destination Escuchito.app aliases installed {installed}")
        except OSError:
            pass
PY

if [[ -n "${DMG_PATH}" && ! -f "${DMG_PATH}" ]]; then
  echo "[stage-release] ERROR: Explicitly requested --dmg does not exist: ${DMG_PATH}" >&2
  exit 1
fi
if [[ -z "${DMG_PATH}" ]]; then
  CANDIDATE_DMG="${REPO_ROOT}/shell/src-tauri/target/release/bundle/dmg/Escuchito_${VERSION}_aarch64.dmg"
  if [[ -f "${CANDIDATE_DMG}" ]]; then
    DMG_PATH="${CANDIDATE_DMG}"
  fi
fi

if [[ -z "${NOTES}" ]]; then
  NOTES="Escuchito v${VERSION} macOS Apple Silicon release."
fi

mkdir -p "${OUT_DIR}"
ZIP_NAME="Escuchito-v${VERSION}-arm64.zip"
TMP_ZIP="${OUT_DIR}/.${ZIP_NAME}.tmp.$$"
TMP_MANIFEST="${OUT_DIR}/.escuchito-latest.json.tmp.$$"
cleanup() {
  rm -f "${TMP_ZIP}" "${TMP_MANIFEST}"
}
trap cleanup EXIT

/usr/bin/ditto -c -k --sequesterRsrc --keepParent "${APP_PATH}" "${TMP_ZIP}"
chmod 0644 "${TMP_ZIP}"

if [[ -n "${BASE_URL}" ]]; then
  DOWNLOAD_URL="${BASE_URL%/}/${ZIP_NAME}"
else
  DOWNLOAD_URL="https://github.com/${RELEASE_REPO}/releases/download/escuchito-v${VERSION}/${ZIP_NAME}"
fi

PYTHONPATH="${REPO_ROOT}/core${PYTHONPATH:+:${PYTHONPATH}}" python3 - \
  "${TMP_ZIP}" "${TMP_MANIFEST}" "${SIGNING_KEY}" "${VERSION}" "${MIN_OS}" \
  "${ZIP_NAME}" "${DOWNLOAD_URL}" "${NOTES}" "${BUILD_OVERRIDE}" "${ALLOW_UNPINNED_KEY}" <<'PY'
import base64
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from escuchito_core.updater.manifest import (
    EXPECTED_BUNDLE_ID,
    TRUSTED_PUBLIC_KEYS,
    UpdateManifest,
    canonical_payload,
    is_loopback_url,
    parse_and_verify_manifest,
)

zip_path = pathlib.Path(sys.argv[1])
manifest_out = pathlib.Path(sys.argv[2])
key_path = pathlib.Path(sys.argv[3])
version = sys.argv[4].strip()
min_os = sys.argv[5].strip()
filename = sys.argv[6].strip()
download_url = sys.argv[7].strip()
notes = sys.argv[8].strip()
build_override = sys.argv[9].strip()
allow_unpinned_key = sys.argv[10] == "1"

key_stat = os.lstat(key_path)
if not stat.S_ISREG(key_stat.st_mode):
    raise SystemExit(f"Signing key is not a regular file: {key_path}")
if key_stat.st_uid != os.geteuid():
    raise SystemExit(f"Signing key is not owned by current user: {key_path}")
if (stat.S_IMODE(key_stat.st_mode) & 0o077) != 0:
    raise SystemExit(f"Signing key mode {oct(stat.S_IMODE(key_stat.st_mode))} is too open; run chmod 0600 {key_path}")

m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version)
if not m:
    raise SystemExit(f"Invalid release semver: {version!r}")
build = int(build_override) if build_override else (int(m.group(1)) * 10000 + int(m.group(2)) * 100 + int(m.group(3)))
if build <= 0:
    raise SystemExit(f"Invalid build number: {build}")

hasher = hashlib.sha256()
with zip_path.open("rb") as fh:
    while chunk := fh.read(65536):
        hasher.update(chunk)
sha256_hex = hasher.hexdigest()
size_bytes = zip_path.stat().st_size
published_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sign_payload(payload_builder):
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        priv = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        if not isinstance(priv, ed25519.Ed25519PrivateKey):
            raise SystemExit("Signing key is not an Ed25519 private key")
        pub = priv.public_key()
        pub_raw = pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        key_id = "ed25519-" + hashlib.sha256(pub_raw).hexdigest()[:16]
        payload = payload_builder(key_id)
        sig = priv.sign(payload)
        pub.verify(sig, payload)
        return key_id, base64.b64encode(sig).decode("ascii"), base64.b64encode(pub_raw).decode("ascii")
    except ImportError:
        openssl = shutil.which("/opt/homebrew/bin/openssl") or shutil.which("openssl") or "openssl"
        pub_der = subprocess.check_output([openssl, "pkey", "-in", str(key_path), "-pubout", "-outform", "DER"])
        pub_raw = pub_der[-32:]
        key_id = "ed25519-" + hashlib.sha256(pub_raw).hexdigest()[:16]
        payload = payload_builder(key_id)
        with tempfile.TemporaryDirectory() as td:
            msg_f = pathlib.Path(td) / "msg.bin"
            sig_f = pathlib.Path(td) / "sig.bin"
            msg_f.write_bytes(payload)
            subprocess.check_call([openssl, "pkeyutl", "-sign", "-inkey", str(key_path), "-rawin", "-in", str(msg_f), "-out", str(sig_f)])
            sig = sig_f.read_bytes()
        return key_id, base64.b64encode(sig).decode("ascii"), base64.b64encode(pub_raw).decode("ascii")


def make_payload(key_id: str) -> bytes:
    draft = UpdateManifest(
        bundle_id=EXPECTED_BUNDLE_ID,
        version=version,
        build=build,
        min_os_version=min_os,
        arch=("arm64",),
        filename=filename,
        url=download_url,
        sha256=sha256_hex,
        size_bytes=size_bytes,
        release_notes=notes,
        published_at=published_at,
        key_id=key_id,
        signature="",
    )
    return canonical_payload(draft)


key_id, sig_b64, pub_b64 = sign_payload(make_payload)
manifest_obj = {
    "bundleId": EXPECTED_BUNDLE_ID,
    "version": version,
    "build": build,
    "minOsVersion": min_os,
    "arch": ["arm64"],
    "filename": filename,
    "url": download_url,
    "sha256": sha256_hex,
    "sizeBytes": size_bytes,
    "releaseNotes": notes,
    "publishedAt": published_at,
    "keyId": key_id,
    "signature": sig_b64,
}
raw = (json.dumps(manifest_obj, indent=2) + "\n").encode("utf-8")

# Self-verify against the app's PINNED TRUSTED_PUBLIC_KEYS so we never stage/publish
# a manifest signed by a key deployed clients reject (override requires --allow-unpinned-key).
verify_keys = {key_id: pub_b64} if allow_unpinned_key else TRUSTED_PUBLIC_KEYS
if not allow_unpinned_key and TRUSTED_PUBLIC_KEYS.get(key_id) != pub_b64:
    raise SystemExit(
        f"[stage-release] ERROR: signing key {key_id} is not pinned in "
        f"core/escuchito_core/updater/manifest.py TRUSTED_PUBLIC_KEYS "
        f"(pass --allow-unpinned-key only for dry-run/test signing)."
    )
parse_and_verify_manifest(raw, trusted_keys=verify_keys, allow_loopback=is_loopback_url(download_url))
manifest_out.write_bytes(raw)
os.chmod(manifest_out, 0o644)
print(f"[stage-release] Signed Escuchito v{version} (build {build}), {size_bytes} bytes, sha256={sha256_hex}, keyId={key_id}")
PY

# Stage Escuchito.app cleanly alongside zip + manifest (skip copy if APP_PATH is already inside OUT_DIR).
DEST_APP="${OUT_DIR}/Escuchito.app"
REAL_APP="$(cd "$(dirname "${APP_PATH}")" && pwd)/$(basename "${APP_PATH}")"
REAL_DEST_APP="$(cd "${OUT_DIR}" && pwd)/Escuchito.app"
if [[ "${REAL_APP}" != "${REAL_DEST_APP}" ]]; then
  TMP_APP="${OUT_DIR}/.Escuchito.app.tmp.$$"
  rm -rf "${TMP_APP}"
  /usr/bin/ditto "${APP_PATH}" "${TMP_APP}"
  rm -rf "${DEST_APP}"
  mv -f "${TMP_APP}" "${DEST_APP}"
fi

if [[ -n "${DMG_PATH}" && -f "${DMG_PATH}" ]]; then
  DEST_DMG="${OUT_DIR}/$(basename "${DMG_PATH}")"
  REAL_DMG="$(cd "$(dirname "${DMG_PATH}")" && pwd)/$(basename "${DMG_PATH}")"
  REAL_DEST_DMG="$(cd "${OUT_DIR}" && pwd)/$(basename "${DMG_PATH}")"
  if [[ "${REAL_DMG}" != "${REAL_DEST_DMG}" ]]; then
    cp -p "${DMG_PATH}" "${DEST_DMG}"
  fi
fi

# Atomic cutover: zip first, then manifest so a reader never sees a manifest pointing at a partial zip.
mv -f "${TMP_ZIP}" "${OUT_DIR}/${ZIP_NAME}"
mv -f "${TMP_MANIFEST}" "${OUT_DIR}/escuchito-latest.json"
trap - EXIT

echo "[stage-release] Staged signed Escuchito v${VERSION} in ${OUT_DIR}:"
echo "  App:      ${DEST_APP}"
echo "  ZIP:      ${OUT_DIR}/${ZIP_NAME}"
if [[ -n "${DMG_PATH}" && -f "${OUT_DIR}/$(basename "${DMG_PATH}")" ]]; then
  echo "  DMG:      ${OUT_DIR}/$(basename "${DMG_PATH}")"
fi
echo "  Manifest: ${OUT_DIR}/escuchito-latest.json"
