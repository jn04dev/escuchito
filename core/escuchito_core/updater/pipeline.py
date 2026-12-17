"""The download-and-verify half of an install, shared by ``updater.install`` and the idle auto-updater.

One function does the work both paths need before the swap: stream the archive the signed
manifest names into a private staging folder, check its SHA-256 against the manifest, then
hand it to ``hooks.verify_extract_fn`` (``installer.verify_and_extract``: size, digest again,
safe extraction, Info.plist, arm64 slice, ``codesign --verify --deep --strict``, bundle id and
leaf certificate). Neither caller has a second trust path: the auto-updater's staged bundle is
the same ``verify_and_extract`` result the manual button swaps in.

Failures are split in two so the auto-updater can fail closed without retrying blindly:

* ``VerificationError``: the bytes or the app inside them failed an integrity or signature
  check. Retrying the same version cannot help and might mask tampering, so the auto-updater
  records the version and waits for a newer manifest.
* Anything else (a dropped connection, a full disk): transient, retried with backoff.

Both are ``UpdateError`` with the same words as before, so the manual path's messages are
unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .manifest import UpdateError, UpdateManifest

SHA_MISMATCH = "Downloaded update failed SHA-256 integrity verification."


class VerificationError(UpdateError):
    """The archive or the app inside it failed an integrity or signature check."""


class SwapDeferred(UpdateError):
    """The final active-work check refused the swap. Nothing failed: try again when idle."""


@dataclass(frozen=True)
class Staged:
    """A downloaded, fully verified bundle waiting in its private staging folder."""

    manifest: UpdateManifest
    staging_dir: Path
    staged_app: Path
    target_app: Path
    prepared_at: float  # time.monotonic() when verification finished

    @property
    def version(self) -> str:
        return self.manifest.version

    def matches(self, manifest: Optional[UpdateManifest]) -> bool:
        """True while ``manifest`` still names exactly the archive this bundle came from."""
        return (
            manifest is not None
            and manifest.version == self.manifest.version
            and manifest.sha256 == self.manifest.sha256
            and manifest.size_bytes == self.manifest.size_bytes
        )


def download_and_verify(
    job: Any,
    hooks: Any,
    manifest: UpdateManifest,
    target_app: Path,
    staging_dir: Path,
    *,
    on_progress: Optional[Callable[[int, int], None]] = None,
    on_verifying: Callable[[], None] = lambda: None,
) -> Optional[Path]:
    """Download ``manifest``'s archive into ``staging_dir`` and verify it; returns the staged app.

    Returns None when ``job`` was cancelled during the download. Raises ``VerificationError``
    for a digest or verification failure, and the original exception for anything else.
    """
    _feed_url, allow_loopback = hooks.feed_url()
    zip_path = staging_dir / manifest.filename
    job.progress(stage="downloading", version=manifest.version, done=0, total=manifest.size_bytes)
    actual_sha = hooks.stream_download_fn(
        manifest.url,
        zip_path,
        expected_size=manifest.size_bytes,
        allow_loopback=allow_loopback,
        on_progress=on_progress,
        is_cancelled=job.cancelled.is_set,
    )
    if job.cancelled.is_set():
        return None
    if actual_sha != manifest.sha256:
        raise VerificationError(SHA_MISMATCH)

    on_verifying()
    try:
        return hooks.verify_extract_fn(
            zip_path,
            staging_dir,
            manifest,
            target_app=target_app,
            host_os=hooks.host_os(),
        )
    except UpdateError as exc:
        raise VerificationError(str(exc)) from exc
