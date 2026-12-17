"""Escuchito signed in-app auto-updater package."""
from __future__ import annotations

from .ed25519 import verify_ed25519
from .manifest import (
    ALLOWED_HOSTS,
    DEFAULT_FEED_URL,
    ENV_FEED_URL,
    EXPECTED_APP_NAME,
    EXPECTED_BUNDLE_ID,
    EXPECTED_EXECUTABLE,
    MAX_ARCHIVE_BYTES,
    TRUSTED_PUBLIC_KEYS,
    UpdateError,
    UpdateManifest,
    canonical_payload,
    fetch_manifest,
    is_os_compatible,
    is_strictly_newer,
    parse_and_verify_manifest,
    parse_semver,
    validate_url,
)
from .guards import idle_blocked_reason, update_blocked_from_app
from .service import UpdaterHooks, bind, command_guard, handlers, is_swapping

__all__ = [
    "ALLOWED_HOSTS",
    "DEFAULT_FEED_URL",
    "ENV_FEED_URL",
    "EXPECTED_APP_NAME",
    "EXPECTED_BUNDLE_ID",
    "EXPECTED_EXECUTABLE",
    "MAX_ARCHIVE_BYTES",
    "TRUSTED_PUBLIC_KEYS",
    "UpdateError",
    "UpdateManifest",
    "UpdaterHooks",
    "bind",
    "canonical_payload",
    "command_guard",
    "fetch_manifest",
    "handlers",
    "idle_blocked_reason",
    "is_os_compatible",
    "is_strictly_newer",
    "is_swapping",
    "parse_and_verify_manifest",
    "parse_semver",
    "update_blocked_from_app",
    "validate_url",
    "verify_ed25519",
]
