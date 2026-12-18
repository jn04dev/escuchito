"""Signed release manifest parsing, Ed25519 verification, semver gating, and safe HTTP fetch.

Every check fails closed:
* Manifest size capped at 256 KB; archive size capped at 250 MB.
* Strict HTTPS on pinned GitHub release hosts (plain HTTP allowed only for loopback
  when an explicit feed override targets localhost/127.0.0.1/::1).
* Zero system/environment proxies; redirects verified before connecting.
* Canonical line-oriented signing payload covers bundleId, version, build, minOsVersion,
  arch, filename, url, sha256, sizeBytes, releaseNotesSha256, publishedAt, and keyId.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

from .. import tls
from .ed25519 import verify_ed25519

# Public release mirror hosting signed Escuchito macOS releases.
# Forks can point clients at their own release feed via ESCUCHITO_UPDATE_FEED_URL
# (and publish via scripts/publish-release.sh with ESCUCHITO_RELEASE_REPO).
DEFAULT_FEED_URL = (
    "https://github.com/jn04dev/JN-App-Development/releases/download/"
    "escuchito-latest/escuchito-latest.json"
)
ENV_FEED_URL = "ESCUCHITO_UPDATE_FEED_URL"

EXPECTED_BUNDLE_ID = "com.escuchito.desktop"
EXPECTED_EXECUTABLE = "escuchito"
EXPECTED_APP_NAME = "Escuchito.app"
REQUIRED_ARCH = "arm64"

MAX_MANIFEST_BYTES = 256 * 1024
MAX_ARCHIVE_BYTES = 250 * 1024 * 1024
MAX_RELEASE_NOTES_CHARS = 16_384

ALLOWED_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Pinned Ed25519 release-signing public keys (keyId -> base64(32-byte raw Ed25519 pubkey)).
# The private signing key NEVER lives in this repository (~/.config/escuchito/release-signing-key, 0600).
TRUSTED_PUBLIC_KEYS: Mapping[str, str] = {
    "ed25519-3dc5df4779a9658e": "SoXBs5BRyp5mamiujIE74DHg4Li1eJadYdWbAF9Dqug=",
}

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_OS_VER_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.zip$")
_KEY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class UpdateError(ValueError):
    """Fail-closed refusal from the in-app updater."""


@dataclass(frozen=True)
class UpdateManifest:
    bundle_id: str
    version: str
    build: int
    min_os_version: str
    arch: tuple[str, ...]
    filename: str
    url: str
    sha256: str
    size_bytes: int
    release_notes: str
    published_at: str
    key_id: str
    signature: str

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "version": self.version,
            "build": self.build,
            "min_os_version": self.min_os_version,
            "arch": list(self.arch),
            "filename": self.filename,
            "url": self.url,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "release_notes": self.release_notes,
            "published_at": self.published_at,
            "key_id": self.key_id,
        }


def parse_semver(version: str) -> tuple[int, int, int]:
    if not isinstance(version, str):
        raise UpdateError("Version must be a string.")
    match = _SEMVER_RE.fullmatch(version.strip())
    if not match:
        raise UpdateError(f"Invalid version format: {version!r}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def is_strictly_newer(candidate_version: str, current_version: str) -> bool:
    """True strictly when candidate semver > current semver (anti-downgrade & anti-replay)."""
    return parse_semver(candidate_version) > parse_semver(current_version)


def parse_os_version(version: str) -> tuple[int, int, int]:
    if not isinstance(version, str):
        raise UpdateError("OS version must be a string.")
    match = _OS_VER_RE.fullmatch(version.strip())
    if not match:
        raise UpdateError(f"Invalid macOS version: {version!r}")
    return int(match.group(1)), int(match.group(2) or 0), int(match.group(3) or 0)


def is_os_compatible(host_os: str, min_os: str) -> bool:
    return parse_os_version(host_os) >= parse_os_version(min_os)


def is_loopback_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and host in LOOPBACK_HOSTS


def resolved_feed_url() -> tuple[str, bool]:
    """Return (feed_url, allow_loopback). Loopback HTTP is only enabled by explicit env override."""
    override = os.environ.get(ENV_FEED_URL, "").strip()
    if override:
        allow_loopback = is_loopback_url(override)
        return validate_url(override, allow_loopback=allow_loopback, label="Update feed URL"), allow_loopback
    return DEFAULT_FEED_URL, False


def validate_url(
    url: str,
    *,
    allow_loopback: bool = False,
    allowed_hosts: frozenset[str] = ALLOWED_HOSTS,
    label: str = "Download URL",
) -> str:
    if not isinstance(url, str) or not url.strip() or any(ch in url for ch in "\r\n\x00"):
        raise UpdateError(f"{label} is missing or malformed.")
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").lower()
    if not host or parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise UpdateError(f"{label} contains disallowed components.")
    if parsed.scheme == "https":
        if host in allowed_hosts:
            if parsed.port not in (None, 443):
                raise UpdateError(f"{label} uses a non-standard port.")
            return cleaned
        if allow_loopback and host in LOOPBACK_HOSTS:
            return cleaned
        raise UpdateError(f"{label} host {host!r} is not trusted.")
    if parsed.scheme == "http" and allow_loopback and host in LOOPBACK_HOSTS:
        return cleaned
    raise UpdateError(f"{label} must use HTTPS on a trusted release host.")


def canonical_payload(manifest: UpdateManifest) -> bytes:
    """Deterministic newline-delimited signing payload covering all release metadata."""
    notes_sha256 = hashlib.sha256(manifest.release_notes.encode("utf-8")).hexdigest()
    fields = [
        ("bundleId", manifest.bundle_id),
        ("version", manifest.version),
        ("build", str(manifest.build)),
        ("minOsVersion", manifest.min_os_version),
        ("arch", ",".join(sorted(manifest.arch))),
        ("filename", manifest.filename),
        ("url", manifest.url),
        ("sha256", manifest.sha256),
        ("sizeBytes", str(manifest.size_bytes)),
        ("releaseNotesSha256", notes_sha256),
        ("publishedAt", manifest.published_at),
        ("keyId", manifest.key_id),
    ]
    for name, value in fields:
        if "\n" in value or "\r" in value:
            raise UpdateError(f"Disallowed newline in signed manifest field: {name}")
    lines = ["escuchito-mac-release-v1"] + [f"{k}={v}" for k, v in fields]
    return "\n".join(lines).encode("utf-8")


def _require_str(data: Mapping[str, Any], key: str) -> str:
    val = data.get(key)
    if not isinstance(val, str) or not val.strip():
        raise UpdateError(f"Manifest is missing required field '{key}'.")
    return val.strip()


def _require_positive_int(data: Mapping[str, Any], key: str) -> int:
    val = data.get(key)
    if type(val) is not int or val <= 0:
        raise UpdateError(f"Manifest field '{key}' must be a positive integer.")
    return val


def verify_manifest_signature(
    manifest: UpdateManifest,
    *,
    trusted_keys: Mapping[str, str] = TRUSTED_PUBLIC_KEYS,
) -> None:
    """Re-verify a parsed manifest's Ed25519 signature against trusted public keys."""
    pub_b64 = trusted_keys.get(manifest.key_id)
    if not pub_b64:
        raise UpdateError(f"Update signing key '{manifest.key_id}' is not trusted.")
    try:
        pub_bytes = base64.b64decode(pub_b64, validate=True)
        sig_bytes = base64.b64decode(manifest.signature, validate=True)
    except Exception as exc:  # noqa: BLE001 - malformed base64 fails closed
        raise UpdateError("Update signature encoding is invalid.") from exc
    if len(pub_bytes) != 32 or len(sig_bytes) != 64:
        raise UpdateError("Update signature has an invalid length.")
    if not verify_ed25519(pub_bytes, canonical_payload(manifest), sig_bytes):
        raise UpdateError("Update manifest signature verification failed.")


def parse_and_verify_manifest(
    raw_bytes: bytes,
    *,
    trusted_keys: Mapping[str, str] = TRUSTED_PUBLIC_KEYS,
    allow_loopback: bool = False,
) -> UpdateManifest:
    """Parse JSON manifest bytes and fail-closed verify schema + Ed25519 signature."""
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        raise UpdateError("Update manifest is empty.")
    if len(raw_bytes) > MAX_MANIFEST_BYTES:
        raise UpdateError("Update manifest exceeds the maximum allowed size.")
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError("Update manifest is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise UpdateError("Update manifest must be a JSON object.")

    bundle_id = _require_str(data, "bundleId")
    if bundle_id != EXPECTED_BUNDLE_ID:
        raise UpdateError(f"Unexpected bundle identifier in update manifest: {bundle_id!r}")

    version = _require_str(data, "version")
    parse_semver(version)
    build = _require_positive_int(data, "build")

    min_os_version = _require_str(data, "minOsVersion")
    parse_os_version(min_os_version)

    raw_arch = data.get("arch")
    if isinstance(raw_arch, str):
        arch_list = [raw_arch.strip()]
    elif isinstance(raw_arch, list) and all(isinstance(x, str) and x.strip() for x in raw_arch):
        arch_list = [x.strip() for x in raw_arch]
    else:
        raise UpdateError("Manifest field 'arch' must be a list of architectures.")
    if REQUIRED_ARCH not in arch_list or len(set(arch_list)) != len(arch_list):
        raise UpdateError(f"Update does not support {REQUIRED_ARCH}.")

    filename = _require_str(data, "filename")
    if not _FILENAME_RE.fullmatch(filename):
        raise UpdateError(f"Manifest filename is invalid: {filename!r}")

    url = validate_url(_require_str(data, "url"), allow_loopback=allow_loopback)

    sha256 = _require_str(data, "sha256").lower()
    if not _SHA256_RE.fullmatch(sha256):
        raise UpdateError("Manifest SHA-256 digest is invalid.")

    size_bytes = _require_positive_int(data, "sizeBytes")
    if size_bytes > MAX_ARCHIVE_BYTES:
        raise UpdateError("Update archive size exceeds the 250 MB safety limit.")

    release_notes = data.get("releaseNotes", "")
    if not isinstance(release_notes, str):
        raise UpdateError("Manifest field 'releaseNotes' must be a string.")
    if len(release_notes) > MAX_RELEASE_NOTES_CHARS:
        raise UpdateError("Manifest release notes exceed the maximum allowed length.")

    published_at = _require_str(data, "publishedAt")
    if not _ISO_UTC_RE.fullmatch(published_at):
        raise UpdateError("Manifest publishedAt must be an ISO-8601 UTC timestamp.")

    key_id = _require_str(data, "keyId")
    if not _KEY_ID_RE.fullmatch(key_id):
        raise UpdateError("Manifest keyId is invalid.")

    signature_b64 = _require_str(data, "signature")
    pub_b64 = trusted_keys.get(key_id)
    if not pub_b64:
        raise UpdateError(f"Update signing key '{key_id}' is not trusted.")
    try:
        pub_bytes = base64.b64decode(pub_b64, validate=True)
        sig_bytes = base64.b64decode(signature_b64, validate=True)
    except Exception as exc:  # noqa: BLE001 - malformed base64 fails closed
        raise UpdateError("Update signature encoding is invalid.") from exc
    if len(pub_bytes) != 32 or len(sig_bytes) != 64:
        raise UpdateError("Update signature has an invalid length.")

    manifest = UpdateManifest(
        bundle_id=bundle_id,
        version=version,
        build=build,
        min_os_version=min_os_version,
        arch=tuple(arch_list),
        filename=filename,
        url=url,
        sha256=sha256,
        size_bytes=size_bytes,
        release_notes=release_notes,
        published_at=published_at,
        key_id=key_id,
        signature=signature_b64,
    )
    verify_manifest_signature(manifest, trusted_keys=trusted_keys)
    return manifest


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuses HTTPS->HTTP downgrades and redirects to untrusted hosts before connecting."""

    def __init__(self, *, allow_loopback: bool) -> None:
        super().__init__()
        self._allow_loopback = allow_loopback

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_scheme = urlsplit(req.full_url).scheme
        target = urlsplit(newurl)
        if old_scheme == "https" and target.scheme != "https":
            raise UpdateError("Refused insecure HTTP redirect downgrade.")
        validate_url(newurl, allow_loopback=self._allow_loopback, label="Redirect URL")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_opener(*, allow_loopback: bool = False) -> urllib.request.OpenerDirector:
    """Zero-proxy HTTPS opener with strict redirect verification and certificate checks.

    Trusts ``tls.default_ssl_context()``; when no trusted authority is found, refuses with
    ``UpdateError`` rather than connect unverified."""
    try:
        ctx = tls.default_ssl_context()
    except tls.NoTrustedCertificates as exc:
        raise UpdateError(f"Could not reach update server: {exc}.") from exc
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx),
        _SafeRedirectHandler(allow_loopback=allow_loopback),
    )


def fetch_manifest(
    feed_url: str,
    *,
    trusted_keys: Mapping[str, str] = TRUSTED_PUBLIC_KEYS,
    allow_loopback: bool = False,
    timeout: float = 15.0,
) -> UpdateManifest:
    """Fetch, size-bound, parse, and Ed25519-verify the release manifest."""
    validated_url = validate_url(feed_url, allow_loopback=allow_loopback, label="Update feed URL")
    request = urllib.request.Request(
        validated_url,
        headers={
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "Escuchito-Updater/1.2",
        },
    )
    opener = build_opener(allow_loopback=allow_loopback)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_MANIFEST_BYTES + 1)
    except UpdateError:
        raise
    except urllib.error.HTTPError as exc:
        exc.close()
        raise UpdateError(f"Update server returned HTTP {exc.code}.") from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise UpdateError(f"Could not reach update server: {reason}") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise UpdateError("Update manifest exceeds the maximum allowed size.")
    return parse_and_verify_manifest(raw, trusted_keys=trusted_keys, allow_loopback=allow_loopback)
