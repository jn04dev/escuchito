"""The certificate authorities every HTTPS connection of the core trusts.

The frozen core carries its own OpenSSL, built with its default certificate file and folder
at the build Mac's paths (a package manager's prefix). A Mac without that package manager has
neither, so OpenSSL would trust no authority and refuse every HTTPS connection with
``CERTIFICATE_VERIFY_FAILED``. No CA bundle ships in the app (``certifi`` is excluded), so
when OpenSSL's defaults find nothing, the core uses the root certificates every macOS
install carries at ``/etc/ssl/cert.pem``.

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

    It trusts OpenSSL's defaults, ``SSL_CERT_FILE`` or ``SSL_CERT_DIR`` when set, when
    they hold at least one authority; on macOS it falls back to the system's root
    certificates. Raises ``NoTrustedCertificates`` when neither holds any."""
    ctx = ssl.create_default_context()
    if _holds_authorities(ctx, ssl.get_default_verify_paths()):
        return _strict(ctx)
    if sys.platform == "darwin" and os.path.isfile(MACOS_CA_FILE):
        try:
            ctx = ssl.create_default_context(cafile=MACOS_CA_FILE)
        except (OSError, ValueError):
            ctx = None
        if ctx is not None and ctx.cert_store_stats()["x509_ca"] > 0:
            return _strict(ctx)
    raise NoTrustedCertificates(
        "no trusted certificate authorities were found on this Mac, so the secure "
        "connection was not made")


def system_ca_file_fallback() -> str | None:
    """``MACOS_CA_FILE`` when OpenSSL's own defaults would find no authority and nothing
    names one (``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` unset); otherwise ``None``.

    The frozen core's start sets ``SSL_CERT_FILE`` to it, so any HTTPS caller, not only
    those that use ``default_ssl_context()``, trusts the system's root certificates."""
    if sys.platform != "darwin" or "SSL_CERT_FILE" in os.environ or "SSL_CERT_DIR" in os.environ:
        return None
    paths = ssl.get_default_verify_paths()
    if os.path.isfile(paths.openssl_cafile) or _is_hashed_folder(paths.openssl_capath):
        return None
    return MACOS_CA_FILE if os.path.isfile(MACOS_CA_FILE) else None


def _holds_authorities(ctx: ssl.SSLContext, paths) -> bool:
    """Whether ``ctx`` trusts at least one authority: loaded from a file, or held in a
    certificate folder (OpenSSL reads those only during a handshake, so they are not
    counted in ``cert_store_stats``)."""
    return ctx.cert_store_stats()["x509_ca"] > 0 or _is_hashed_folder(paths.capath)


def _is_hashed_folder(path: str | None) -> bool:
    if not path:
        return False
    try:
        with os.scandir(path) as entries:
            return any(_HASHED_NAME.fullmatch(e.name) for e in entries)
    except OSError:
        return False


def _strict(ctx: ssl.SSLContext) -> ssl.SSLContext:
    """``ctx``, after checking it verifies both the chain and the host name (fail closed)."""
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise NoTrustedCertificates("the secure connection's settings would not verify the server")
    return ctx
