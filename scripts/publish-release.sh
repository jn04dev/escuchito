#!/usr/bin/env bash
set -euo pipefail

# One-command Escuchito macOS release pipeline:
#   1. Verifies version parity across all manifests (scripts/set_version.py --check)
#   2. Builds signed arm64 Escuchito.app + .dmg via build/package_mac.py (unless --skip-build)
#   3. Creates Escuchito-v<VERSION>-arm64.zip + Ed25519-signed escuchito-latest.json via scripts/stage-release.sh
#   4. Publishes versioned tag `escuchito-v<VERSION>` and rolling tag `escuchito-latest`
#      to the public release mirror `jn04dev/JN-App-Development` (overridable via
#      `ESCUCHITO_RELEASE_REPO` or `--repo` for forks; prints actions in --dry-run mode).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

NOTES=""
DRY_RUN="0"
SKIP_BUILD="0"
ALLOW_PRIVATE="0"
RELEASE_REPO="${ESCUCHITO_RELEASE_REPO:-jn04dev/JN-App-Development}"
SIGNING_KEY="${ESCUCHITO_RELEASE_SIGNING_KEY:-${HOME}/.config/escuchito/release-signing-key}"
APP_PATH=""
DMG_PATH=""
OUT_DIR=""
BASE_URL=""
BUILD_PYTHON="${ESCUCHITO_BUILD_PYTHON:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --notes)
      [[ $# -ge 2 ]] || { echo "[publish-release] ERROR: --notes requires text" >&2; exit 1; }
      NOTES="$2"; shift 2 ;;
    --dry-run)
      DRY_RUN="1"; shift ;;
    --skip-build)
      SKIP_BUILD="1"; shift ;;
    --allow-private)
      ALLOW_PRIVATE="1"; shift ;;
    --repo)
      [[ $# -ge 2 ]] || { echo "[publish-release] ERROR: --repo requires owner/name" >&2; exit 1; }
      RELEASE_REPO="$2"; shift 2 ;;
    --signing-key)
      [[ $# -ge 2 ]] || { echo "[publish-release] ERROR: --signing-key requires a path" >&2; exit 1; }
      SIGNING_KEY="$2"; shift 2 ;;
    --app)
      [[ $# -ge 2 ]] || { echo "[publish-release] ERROR: --app requires a path" >&2; exit 1; }
      APP_PATH="$2"; shift 2 ;;
    --dmg)
      [[ $# -ge 2 ]] || { echo "[publish-release] ERROR: --dmg requires a path" >&2; exit 1; }
      DMG_PATH="$2"; shift 2 ;;
    --out-dir)
      [[ $# -ge 2 ]] || { echo "[publish-release] ERROR: --out-dir requires a directory" >&2; exit 1; }
      OUT_DIR="$2"; shift 2 ;;
    --base-url)
      [[ $# -ge 2 ]] || { echo "[publish-release] ERROR: --base-url requires a URL" >&2; exit 1; }
      BASE_URL="$2"; shift 2 ;;
    --build-python)
      [[ $# -ge 2 ]] || { echo "[publish-release] ERROR: --build-python requires a python path" >&2; exit 1; }
      BUILD_PYTHON="$2"; shift 2 ;;
    -h|--help)
      cat <<'USAGE'
Usage: ./scripts/publish-release.sh --notes "Release notes..." [options]

Options:
  --notes <text>          Release notes included in signed manifest and GitHub Release
  --dry-run               Build (unless --skip-build), sign, stage, and print gh commands without publishing
  --skip-build            Reuse an already-built signed Escuchito.app (use --app / --dmg to point at it)
  --repo <owner/repo>     GitHub release repository (default: jn04dev/JN-App-Development, must be public)
  --signing-key <path>    Ed25519 private key PEM (default: ~/.config/escuchito/release-signing-key)
  --out-dir <dir>         Staging directory (default: ~/scratch/escuchito-<VERSION>-staged)
  --base-url <url>        Local/LAN feed URL override for offline/local-stage testing
  --build-python <path>   Python interpreter in the arm64 build venv for build/package_mac.py
  --allow-private         Allow publishing to a private repo (not recommended for unauthenticated updater)
USAGE
      exit 0 ;;
    *)
      echo "[publish-release] ERROR: Unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ -n "${BASE_URL}" && "${DRY_RUN}" != "1" ]]; then
  echo "[publish-release] ERROR: --base-url is only permitted with --dry-run (never publish a non-GitHub URL to latest)." >&2
  exit 1
fi

echo "[publish-release] Checking version consistency across manifests..."
python3 "${REPO_ROOT}/scripts/set_version.py" --check --root "${REPO_ROOT}"

VERSION="$(python3 -c 'import json, pathlib, sys; print(json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))["version"])' "${REPO_ROOT}/shell/src-tauri/tauri.conf.json")"
if [[ -z "${NOTES}" ]]; then
  NOTES="Escuchito v${VERSION} macOS Apple Silicon release."
fi
if [[ -z "${OUT_DIR}" ]]; then
  OUT_DIR="${HOME}/scratch/escuchito-${VERSION}-staged"
fi

if [[ "${SKIP_BUILD}" != "1" ]]; then
  if [[ -z "${BUILD_PYTHON}" ]]; then
    if [[ -x "${HOME}/scratch/escuchito-1.1-build-venv/bin/python" ]]; then
      BUILD_PYTHON="${HOME}/scratch/escuchito-1.1-build-venv/bin/python"
    else
      BUILD_PYTHON="python3"
    fi
  fi
  echo "[publish-release] Building signed arm64 Escuchito v${VERSION} with ${BUILD_PYTHON}..."
  "${BUILD_PYTHON}" "${REPO_ROOT}/build/package_mac.py"
fi

STAGE_ARGS=(
  --out-dir "${OUT_DIR}"
  --signing-key "${SIGNING_KEY}"
  --repo "${RELEASE_REPO}"
  --notes "${NOTES}"
)
[[ -n "${APP_PATH}" ]] && STAGE_ARGS+=(--app "${APP_PATH}")
[[ -n "${DMG_PATH}" ]] && STAGE_ARGS+=(--dmg "${DMG_PATH}")
[[ -n "${BASE_URL}" ]] && STAGE_ARGS+=(--base-url "${BASE_URL}")

"${SCRIPT_DIR}/stage-release.sh" "${STAGE_ARGS[@]}"

ZIP_PATH="${OUT_DIR}/Escuchito-v${VERSION}-arm64.zip"
MANIFEST_PATH="${OUT_DIR}/escuchito-latest.json"
STAGED_DMG=""
if [[ -n "${DMG_PATH}" ]]; then
  if [[ ! -f "${DMG_PATH}" ]]; then
    echo "[publish-release] ERROR: Explicitly requested --dmg does not exist: ${DMG_PATH}" >&2
    exit 1
  fi
  STAGED_DMG="${OUT_DIR}/$(basename "${DMG_PATH}")"
elif [[ -f "${OUT_DIR}/Escuchito_${VERSION}_aarch64.dmg" ]]; then
  STAGED_DMG="${OUT_DIR}/Escuchito_${VERSION}_aarch64.dmg"
fi
TAG="escuchito-v${VERSION}"
ROLLING_TAG="escuchito-latest"

PYTHONPATH="${REPO_ROOT}/core${PYTHONPATH:+:${PYTHONPATH}}" python3 - \
  "${MANIFEST_PATH}" "${VERSION}" "${RELEASE_REPO}" "${TAG}" "${DRY_RUN}" "${BASE_URL}" <<'PY'
import json, pathlib, sys
from escuchito_core.updater.manifest import TRUSTED_PUBLIC_KEYS, is_loopback_url, parse_and_verify_manifest
manifest_path, expected_ver, repo, tag, dry_run, base_url = sys.argv[1:]
raw = pathlib.Path(manifest_path).read_bytes()
data = json.loads(raw.decode("utf-8"))
if data.get("version") != expected_ver:
    raise SystemExit(f"[publish-release] ERROR: staged manifest version {data.get('version')!r} != repo version {expected_ver!r}")
expected_prefix = f"https://github.com/{repo}/releases/download/{tag}/"
if dry_run != "1" or not base_url:
    if not str(data.get("url", "")).startswith(expected_prefix):
        raise SystemExit(f"[publish-release] ERROR: staged manifest url {data.get('url')!r} does not start with {expected_prefix!r}")
    parse_and_verify_manifest(raw, trusted_keys=TRUSTED_PUBLIC_KEYS, allow_loopback=False)
else:
    parse_and_verify_manifest(raw, trusted_keys=TRUSTED_PUBLIC_KEYS, allow_loopback=is_loopback_url(str(data.get("url", ""))))
PY

ASSETS=("${ZIP_PATH}" "${MANIFEST_PATH}")
if [[ -f "${STAGED_DMG}" ]]; then
  ASSETS+=("${STAGED_DMG}")
fi

if [[ "${DRY_RUN}" == "1" ]]; then
  echo ""
  echo "[publish-release] DRY RUN complete. Signed manifest:"
  cat "${MANIFEST_PATH}"
  echo ""
  echo "[publish-release] Would publish to ${RELEASE_REPO}:"
  echo "  1) Tag ${TAG}: ${ASSETS[*]}"
  echo "  2) Rolling tag ${ROLLING_TAG}: ${MANIFEST_PATH} ${ZIP_PATH}"
  exit 0
fi

if ! command -v gh >/dev/null 2>&1; then
  echo "[publish-release] ERROR: GitHub CLI (gh) is required to publish releases." >&2
  exit 1
fi

IS_PRIVATE="$(gh repo view "${RELEASE_REPO}" --json isPrivate --jq '.isPrivate')"
if [[ "${IS_PRIVATE}" == "true" && "${ALLOW_PRIVATE}" != "1" ]]; then
  echo "[publish-release] ERROR: ${RELEASE_REPO} is PRIVATE! Unauthenticated in-app updater fetches would get 404." >&2
  echo "[publish-release] Use the public release mirror jn04dev/JN-App-Development (or pass --allow-private)." >&2
  exit 1
fi

echo "[publish-release] Publishing versioned release ${TAG} to ${RELEASE_REPO}..."
if gh release view "${TAG}" -R "${RELEASE_REPO}" >/dev/null 2>&1; then
  gh release upload "${TAG}" "${ASSETS[@]}" --clobber -R "${RELEASE_REPO}"
  gh release edit "${TAG}" --title "Escuchito v${VERSION}" --notes "${NOTES}" -R "${RELEASE_REPO}"
else
  gh release create "${TAG}" "${ASSETS[@]}" \
    --title "Escuchito v${VERSION}" \
    --notes "${NOTES}" \
    -R "${RELEASE_REPO}"
fi

echo "[publish-release] Updating rolling release ${ROLLING_TAG} on ${RELEASE_REPO}..."
if gh release view "${ROLLING_TAG}" -R "${RELEASE_REPO}" >/dev/null 2>&1; then
  gh release upload "${ROLLING_TAG}" "${MANIFEST_PATH}" "${ZIP_PATH}" --clobber -R "${RELEASE_REPO}"
  gh release edit "${ROLLING_TAG}" --title "Escuchito Latest (v${VERSION})" --notes "${NOTES}" -R "${RELEASE_REPO}"
else
  gh release create "${ROLLING_TAG}" "${MANIFEST_PATH}" "${ZIP_PATH}" \
    --title "Escuchito Latest (v${VERSION})" \
    --notes "${NOTES}" \
    -R "${RELEASE_REPO}"
fi

echo "[publish-release] Published ${TAG} and ${ROLLING_TAG} to ${RELEASE_REPO}."
echo "  Feed URL: https://github.com/${RELEASE_REPO}/releases/download/${ROLLING_TAG}/escuchito-latest.json"
