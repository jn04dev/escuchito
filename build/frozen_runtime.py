"""Runtime hook of the frozen core, run before its entry point.

* Ask every bundled library not to report usage (NFR-5). No bundled library sends telemetry
  on macOS today (ONNX Runtime's is Windows-only); this keeps the opt-out set for one that
  may. The Hugging Face and tokenizers settings left with those packages (REM-4).
* Point the bundled OpenSSL at the macOS root certificates when its own default certificate
  paths, fixed at the build Mac's package manager prefix, are absent: without this a Mac
  without that package manager trusts no authority and every HTTPS connection fails. The
  core's own HTTPS callers already use ``escuchito_core.tls``; this covers any other caller,
  and child processes. ``SSL_CERT_FILE`` or ``SSL_CERT_DIR`` set by the user is kept.
"""
import os

os.environ["DO_NOT_TRACK"] = "1"

from escuchito_core.tls import system_ca_file_fallback  # noqa: E402 - after the opt-out

_ca_file = system_ca_file_fallback()
if _ca_file:
    os.environ.setdefault("SSL_CERT_FILE", _ca_file)
