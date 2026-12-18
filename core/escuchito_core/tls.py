"""The certificate authorities every HTTPS connection of the core trusts.

The frozen core carries its own OpenSSL, built with its default certificate file and folder
at the build Mac's paths (a package manager's prefix). A Mac without that package manager has
neither, so OpenSSL would trust no authority and refuse every HTTPS connection with
``CERTIFICATE_VERIFY_FAILED``. No CA bundle ships in the app (``certifi`` is excluded), so
when OpenSSL's defaults find nothing and the user named no trust store (``SSL_CERT_FILE``,
``SSL_CERT_DIR``), the core uses the root certificates every macOS install carries at
``/etc/ssl/cert.pem``.

Verification is never weakened: every context this module returns checks the certificate
chain and the host name, and when no trusted authority can be found it raises
``NoTrustedCertificates`` rather than connect unverified.

Standard library only: ``escuchito_core.updater`` imports it, and the release scripts load
that package with a plain ``python3`` (REL-2).
"""
from __future__ import annotations

import os
import re
import ssl
import sys

# The root certificates macOS installs and keeps updated (the same set the system trusts).
MACOS_CA_FILE = "/etc/ssl/cert.pem"

# OpenSSL reads a certificate folder only through files named for each subject's hash
# (``<8 hex digits>.<n>``, the layout ``openssl rehash`` writes).
_HASHED_NAME = re.compile(r"[0-9a-f]{8}\.\d+")


class NoTrustedCertificates(ssl.SSLError):
    """No trusted certificate authority was found, so no HTTPS connection is made."""


def default_ssl_context() -> ssl.SSLContext:
    """A client context that verifies the server's certificate and host name.

    It trusts OpenSSL's defaults when they hold at least one authority. When they hold none
    and nothing names another (``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` unset), on macOS it
    trusts the system's root certificates instead. Raises ``NoTrustedCertificates`` when
    neither holds any, and when a trust store named by those variables holds none: an
    explicit choice is never widened."""
    ctx = ssl.create_default_context()
    if _holds_authorities(ctx):
        return _strict(ctx)
    if _system_roots_apply():
        roots = _macos_roots()
        if roots is not None:
            return _strict(roots)
    if _explicit_choice():
        raise NoTrustedCertificates(
            "the certificate authorities named by SSL_CERT_FILE or SSL_CERT_DIR could not be "
            "loaded, so the secure connection was not made")
    raise NoTrustedCertificates(
        "no trusted certificate authorities were found on this Mac, so the secure "
        "connection was not made")


def system_ca_file_fallback() -> str | None:
    """``MACOS_CA_FILE`` when OpenSSL's own defaults hold no authority and nothing names
    another (``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` unset); otherwise ``None``. The same
    test ``default_ssl_context()`` makes.

    The frozen core's start sets ``SSL_CERT_FILE`` to it, so any HTTPS caller, not only
    those that use ``default_ssl_context()``, trusts the system's root certificates."""
    if not _system_roots_apply() or _holds_authorities(ssl.create_default_context()):
        return None
    return MACOS_CA_FILE if _macos_roots() is not None else None


def _explicit_choice() -> bool:
    """Whether the environment names the trust store (OpenSSL then reads it instead of its
    defaults, even when it is empty or missing)."""
    return "SSL_CERT_FILE" in os.environ or "SSL_CERT_DIR" in os.environ


def _system_roots_apply() -> bool:
    return sys.platform == "darwin" and not _explicit_choice() and os.path.isfile(MACOS_CA_FILE)


def _macos_roots() -> ssl.SSLContext | None:
    """A context trusting ``MACOS_CA_FILE``, or ``None`` when it holds no authority."""
    try:
        ctx = ssl.create_default_context(cafile=MACOS_CA_FILE)
    except (OSError, ValueError):
        return None
    return ctx if ctx.cert_store_stats()["x509_ca"] > 0 else None


def _holds_authorities(ctx: ssl.SSLContext) -> bool:
    """Whether ``ctx`` trusts at least one authority: loaded from a file, or held in one of
    the certificate folders OpenSSL searches (it reads those only during a handshake, so
    they are not counted in ``cert_store_stats``)."""
    return ctx.cert_store_stats()["x509_ca"] > 0 or any(map(_is_hashed_folder, _cert_folders()))


def _cert_folders() -> list[str]:
    """The folders OpenSSL searches: ``SSL_CERT_DIR`` when set (a list, separated like
    ``PATH``), else its compiled-in folder."""
    paths = ssl.get_default_verify_paths()
    value = os.environ.get(paths.openssl_capath_env, paths.openssl_capath)
    return [folder for folder in (value or "").split(os.pathsep) if folder]


def _is_hashed_folder(path: str) -> bool:
    try:
        with os.scandir(path) as entries:
            return any(_HASHED_NAME.fullmatch(e.name) and _is_file(e) for e in entries)
    except OSError:
        return False


def _is_file(entry: os.DirEntry) -> bool:
    """Whether ``entry`` is a regular file (through a link); one it cannot read is not."""
    try:
        return entry.is_file()
    except OSError:
        return False


def _strict(ctx: ssl.SSLContext) -> ssl.SSLContext:
    """``ctx``, after checking it verifies both the chain and the host name (fail closed)."""
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise NoTrustedCertificates("the secure connection's settings would not verify the server")
    return ctx
