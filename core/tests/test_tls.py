"""The certificate authorities HTTPS connections trust, on a Mac without the build Mac's
package manager (where the bundled OpenSSL's default certificate paths do not exist).

The frozen core's OpenSSL looks for its authorities at a package manager's prefix; on a Mac
without one it trusted none, and every model download and update check failed with
``CERTIFICATE_VERIFY_FAILED``. These tests stand in for OpenSSL's defaults (the paths it
reports, and what a context loads from them) to take them away, and check that the core
falls back to the macOS root certificates, honours a trust store the user names in
``SSL_CERT_FILE`` or ``SSL_CERT_DIR`` without ever widening it, and never connects
unverified. ``build/smoke_tls.py`` checks a frozen build end to end.
"""
import io
import os
import re
import runpy
import ssl
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core import tls
from escuchito_core.models import downloader
from escuchito_core.models.store import ModelError
from escuchito_core.updater import manifest
from escuchito_core.updater.manifest import UpdateError

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "build" / "frozen_runtime.py"
MAC = sys.platform == "darwin" and os.path.isfile(tls.MACOS_CA_FILE)
# Where a package manager's OpenSSL keeps its authorities; absent on a Mac without it.
ABSENT_PREFIX = "/opt/homebrew-absent/etc/openssl@3"
ITEM = {"id": "speech-1", "url": "https://huggingface.co/x/speech-1.bin", "size": 10,
        "host": "huggingface.co", "delivery_hosts": ["cdn.example.org"]}


def verify_paths(cafile: str | None, capath: str | None) -> ssl.DefaultVerifyPaths:
    """What ``ssl.get_default_verify_paths()`` reports when OpenSSL's defaults are these."""
    return ssl.DefaultVerifyPaths(
        cafile if cafile and os.path.isfile(cafile) else None,
        capath if capath and os.path.isdir(capath) else None,
        "SSL_CERT_FILE", cafile or f"{ABSENT_PREFIX}/cert.pem",
        "SSL_CERT_DIR", capath or f"{ABSENT_PREFIX}/certs")


def first_authority_pem() -> str:
    """One root certificate from the macOS set, for an explicit ``SSL_CERT_FILE``."""
    text = Path(tls.MACOS_CA_FILE).read_text(encoding="ascii", errors="replace")
    found = re.search(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----\n", text, re.S)
    assert found, "no certificate in the macOS root set"
    return found.group(0)


class Env:
    """``os.environ`` with ``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` as given (``None``:
    unset), restored afterwards; OpenSSL reads them when a context loads its defaults."""

    def __init__(self, **values):
        self.values = values
        self.patch = mock.patch.dict(os.environ)

    def __enter__(self):
        self.patch.start()
        for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
            os.environ.pop(name, None)
            if self.values.get(name) is not None:
                os.environ[name] = self.values[name]
        return self

    def __exit__(self, *exc):
        self.patch.stop()


class Defaults:
    """OpenSSL's compiled-in defaults stood in for (``SSL_CERT_FILE`` and ``SSL_CERT_DIR``
    unset): ``ssl.get_default_verify_paths()`` reports ``cafile`` and ``capath``, and a
    context made with no arguments loads ``cafile`` alone. Both ``None``: a Mac without the
    package manager, whose OpenSSL finds nothing."""

    def __init__(self, cafile: str | None = None, capath: str | None = None):
        self.cafile, self.capath = cafile, capath
        self.made = []

    def create(self, *args, **kwargs):
        self.made.append(kwargs)
        if args or kwargs:
            return REAL_CREATE(*args, **kwargs)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # strict, and trusting nothing yet
        if self.cafile:
            try:  # OpenSSL loads its defaults the same way: a file it cannot use adds nothing
                ctx.load_verify_locations(cafile=self.cafile)
            except ssl.SSLError:
                pass
        return ctx

    def __enter__(self):
        self.patches = [Env(),
                        mock.patch.object(tls.ssl, "get_default_verify_paths",
                                          return_value=verify_paths(self.cafile, self.capath)),
                        mock.patch.object(tls.ssl, "create_default_context", side_effect=self.create)]
        for patch in self.patches:
            patch.__enter__()
        return self

    def __exit__(self, *exc):
        for patch in reversed(self.patches):
            patch.__exit__(*exc)

    @property
    def fell_back(self) -> bool:
        return {"cafile": tls.MACOS_CA_FILE} in self.made


REAL_CREATE = ssl.create_default_context
ABSENT_FILE = f"{ABSENT_PREFIX}/cert.pem"
ABSENT_DIR = f"{ABSENT_PREFIX}/certs"


def assert_strict(case: unittest.TestCase, ctx: ssl.SSLContext) -> None:
    case.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
    case.assertTrue(ctx.check_hostname)


def https_context_of(opener: urllib.request.OpenerDirector) -> ssl.SSLContext:
    handlers = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(handlers) == 1, handlers
    return handlers[0]._context


@unittest.skipUnless(MAC, "the macOS root certificates are needed")
class FallbackTests(unittest.TestCase):
    def test_without_openssls_defaults_the_macos_roots_are_trusted_strictly(self):
        """The frozen core's case: nothing set, OpenSSL's compiled-in paths absent."""
        with Defaults() as defaults:
            self.assertIsNone(ssl.get_default_verify_paths().cafile)
            ctx = tls.default_ssl_context()
        self.assertTrue(defaults.fell_back)
        self.assertGreater(ctx.cert_store_stats()["x509_ca"], 0)
        assert_strict(self, ctx)

    def test_openssls_own_defaults_are_used_when_they_hold_authorities(self):
        with tempfile.TemporaryDirectory() as tmp:
            own = Path(tmp, "cert.pem")
            own.write_text(first_authority_pem(), encoding="ascii")
            with Defaults(cafile=str(own)) as defaults:
                ctx = tls.default_ssl_context()
        self.assertFalse(defaults.fell_back)
        self.assertEqual(ctx.cert_store_stats()["x509_ca"], 1)
        assert_strict(self, ctx)

    def test_a_hashed_compiled_in_folder_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "00000000.0").symlink_to(Path(folder, "00000000.0"))  # a loop: skipped
            Path(folder, "0123abcd.0").write_text(first_authority_pem(), encoding="ascii")
            with Defaults(capath=folder) as defaults:
                assert_strict(self, tls.default_ssl_context())
        self.assertFalse(defaults.fell_back)

    def test_a_compiled_in_folder_without_hashed_files_does_not_count(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "README").write_text("not a certificate\n", encoding="ascii")
            Path(folder, "0123abcd.0").mkdir()  # a hashed name, but not a file
            Path(folder, "89abcdef.0").symlink_to(Path(folder, "gone.pem"))  # a broken link
            Path(folder, "89abcdef.1").symlink_to(Path(folder, "89abcdef.1"))  # a link loop
            with Defaults(capath=folder) as defaults:
                ctx = tls.default_ssl_context()
        self.assertTrue(defaults.fell_back)
        self.assertGreater(ctx.cert_store_stats()["x509_ca"], 0)

    def test_the_real_defaults_on_this_mac(self):
        """No stand-in: whatever this Mac's OpenSSL finds, the result trusts something."""
        with Env():
            ctx = tls.default_ssl_context()
        assert_strict(self, ctx)


@unittest.skipUnless(MAC, "the macOS root certificates are needed")
class ExplicitChoiceTests(unittest.TestCase):
    """``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` name the trust store; OpenSSL reads them
    instead of its defaults, and the core never widens them to the macOS roots."""

    def test_an_explicit_ssl_cert_file_is_honoured(self):
        with tempfile.TemporaryDirectory() as tmp:
            chosen = Path(tmp, "one.pem")
            chosen.write_text(first_authority_pem(), encoding="ascii")
            with Env(SSL_CERT_FILE=str(chosen), SSL_CERT_DIR=ABSENT_DIR):
                ctx = tls.default_ssl_context()
                self.assertIsNone(tls.system_ca_file_fallback())
        # Only the chosen authority: neither the compiled-in file nor the macOS set.
        self.assertEqual(ctx.cert_store_stats()["x509_ca"], 1)
        assert_strict(self, ctx)

    def test_an_explicit_hashed_ssl_cert_dir_is_honoured(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "0123abcd.0").write_text(first_authority_pem(), encoding="ascii")
            with Env(SSL_CERT_FILE=ABSENT_FILE, SSL_CERT_DIR=folder), \
                    mock.patch.object(tls.ssl, "create_default_context", wraps=REAL_CREATE) as made:
                assert_strict(self, tls.default_ssl_context())
        self.assertEqual(made.call_args_list, [mock.call()])  # no fallback

    def test_a_list_of_folders_in_ssl_cert_dir_is_honoured(self):
        with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as hashed:
            Path(hashed, "0123abcd.0").write_text(first_authority_pem(), encoding="ascii")
            with Env(SSL_CERT_FILE=ABSENT_FILE, SSL_CERT_DIR=os.pathsep.join([empty, hashed])), \
                    mock.patch.object(tls.ssl, "create_default_context", wraps=REAL_CREATE) as made:
                self.assertIsNone(ssl.get_default_verify_paths().capath)  # what the stdlib misses
                assert_strict(self, tls.default_ssl_context())
        self.assertEqual(made.call_args_list, [mock.call()])

    def test_an_explicit_choice_that_holds_nothing_is_refused_not_widened(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty, unhashed = Path(tmp, "empty.pem"), Path(tmp, "folder")
            empty.write_text("", encoding="ascii")
            unhashed.mkdir()
            Path(unhashed, "README").write_text("x", encoding="ascii")
            cases = {"missing file": {"SSL_CERT_FILE": ABSENT_FILE},
                     "empty file": {"SSL_CERT_FILE": str(empty)},
                     "/dev/null": {"SSL_CERT_FILE": os.devnull},
                     "missing folder": {"SSL_CERT_FILE": ABSENT_FILE, "SSL_CERT_DIR": ABSENT_DIR},
                     "unhashed folder": {"SSL_CERT_FILE": ABSENT_FILE, "SSL_CERT_DIR": str(unhashed)},
                     "empty variable": {"SSL_CERT_FILE": "", "SSL_CERT_DIR": ""}}
            for name, env in cases.items():
                with self.subTest(name), Env(**env), \
                        mock.patch.object(tls.ssl, "get_default_verify_paths",
                                          return_value=verify_paths(None, None)), \
                        mock.patch.object(tls.ssl, "create_default_context", wraps=REAL_CREATE) as made:
                    with self.assertRaises(tls.NoTrustedCertificates) as raised:
                        tls.default_ssl_context()
                    self.assertIn("SSL_CERT_FILE or SSL_CERT_DIR", str(raised.exception))
                    self.assertNotIn(mock.call(cafile=tls.MACOS_CA_FILE), made.call_args_list)
                    self.assertIsNone(tls.system_ca_file_fallback())


class FailClosedTests(unittest.TestCase):
    """No trusted authority anywhere: an error, never an unverified connection."""

    def assert_refused(self):
        with self.assertRaises(tls.NoTrustedCertificates) as raised:
            tls.default_ssl_context()
        self.assertIn("no trusted certificate authorities", str(raised.exception))

    def test_no_defaults_and_no_macos_roots(self):
        with Defaults(), mock.patch.object(tls, "MACOS_CA_FILE", f"{ABSENT_PREFIX}/system.pem"):
            self.assert_refused()

    def test_a_macos_root_file_without_authorities(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp, "cert.pem")
            for text in ("", "-----BEGIN CERTIFICATE-----\nbroken\n-----END CERTIFICATE-----\n"):
                with self.subTest(text=text[:10]):
                    bad.write_text(text, encoding="ascii")
                    with Defaults(), mock.patch.object(tls, "MACOS_CA_FILE", str(bad)), \
                            mock.patch.object(tls.sys, "platform", "darwin"):
                        self.assert_refused()

    def test_the_macos_fallback_is_for_macos_only(self):
        with Defaults(), mock.patch.object(tls.sys, "platform", "linux"):
            self.assert_refused()
            self.assertIsNone(tls.system_ca_file_fallback())

    def test_a_context_that_would_not_verify_is_refused(self):
        loose = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        loose.check_hostname = False
        loose.verify_mode = ssl.CERT_NONE
        with mock.patch.object(tls.ssl, "create_default_context", return_value=loose), \
                mock.patch.object(tls, "_holds_authorities", return_value=True):
            with self.assertRaises(tls.NoTrustedCertificates):
                tls.default_ssl_context()

    def test_a_download_fails_at_once_with_a_clear_message(self):
        job = SimpleNamespace(cancelled=threading.Event(), progress=lambda **_: None)
        with Defaults(), mock.patch.object(tls, "MACOS_CA_FILE", f"{ABSENT_PREFIX}/system.pem"), \
                mock.patch.object(job.cancelled, "wait", side_effect=AssertionError("retried")):
            with self.assertRaises(ModelError) as raised:
                downloader.fetch(job, ITEM, io.BytesIO())
        self.assertIn("speech-1 could not start", str(raised.exception))
        self.assertIsInstance(raised.exception.__cause__, tls.NoTrustedCertificates)

    def test_an_update_check_refuses_with_an_update_error(self):
        with Defaults(), mock.patch.object(tls, "MACOS_CA_FILE", f"{ABSENT_PREFIX}/system.pem"):
            with self.assertRaises(UpdateError) as raised:
                manifest.build_opener()
        self.assertIsInstance(raised.exception.__cause__, tls.NoTrustedCertificates)


class OpenerTests(unittest.TestCase):
    """Every HTTPS caller of the core connects with ``tls.default_ssl_context()``."""

    def setUp(self):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        patcher = mock.patch.object(tls, "default_ssl_context", return_value=self.ctx)
        self.resolved = patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_model_download_uses_the_resolved_context(self):
        opener = downloader.opener(ITEM)
        self.assertIs(https_context_of(opener), self.ctx)
        self.assertTrue(any(isinstance(h, downloader._CatalogueHosts) for h in opener.handlers))
        # Still no proxy (NFR-5): the empty ProxyHandler replaces the default one and, having
        # no proxy to open, is not kept, so no handler reads the system's settings.
        self.assertFalse([h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)])

    def test_an_update_check_and_download_use_the_resolved_context(self):
        for allow_loopback in (False, True):
            with self.subTest(allow_loopback=allow_loopback):
                opener = manifest.build_opener(allow_loopback=allow_loopback)
                self.assertIs(https_context_of(opener), self.ctx)
                self.assertTrue(any(isinstance(h, manifest._SafeRedirectHandler) for h in opener.handlers))

    def test_no_other_https_caller_in_the_core(self):
        """A new HTTPS caller must use ``tls.default_ssl_context()`` too: list it here."""
        core = ROOT / "core" / "escuchito_core"
        pattern = re.compile(
            r"\b(build_opener|urlopen|urlretrieve|OpenerDirector|HTTPSConnection|HTTPSHandler|"
            r"create_default_context|_create_default_https_context|SSLContext|wrap_socket)\("
            r"|^\s*(import|from)\s+(requests|httpx|urllib3|aiohttp|certifi)\b", re.M)
        callers = sorted(str(p.relative_to(core)) for p in core.rglob("*.py")
                         if pattern.search(p.read_text(encoding="utf-8")))
        self.assertEqual(callers, ["models/downloader.py", "tls.py", "updater/installer.py",
                                   "updater/manifest.py"])
        installer = (core / "updater" / "installer.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"\b\w*build_opener\(", installer), ["build_opener("])
        self.assertIn("from .manifest import", installer)


@unittest.skipUnless(MAC, "the macOS root certificates are needed")
class FrozenRuntimeHookTests(unittest.TestCase):
    """``build/frozen_runtime.py`` points the bundled OpenSSL at the macOS roots before the
    core starts, when its own default paths are absent and the user chose nothing."""

    def run_hook(self, defaults=None, *, platform="darwin", **env):
        defaults = defaults or Defaults()
        with defaults, Env(**env), mock.patch.object(tls.sys, "platform", platform):
            runpy.run_path(str(HOOK), run_name="frozen_runtime")
            self.assertEqual(os.environ["DO_NOT_TRACK"], "1")
            return os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR")

    def test_absent_default_paths_point_openssl_at_the_macos_roots(self):
        self.assertEqual(self.run_hook(), (tls.MACOS_CA_FILE, None))

    def test_present_default_paths_are_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            own = Path(tmp, "cert.pem")
            own.write_text(first_authority_pem(), encoding="ascii")
            self.assertEqual(self.run_hook(Defaults(cafile=str(own))), (None, None))

    def test_a_present_but_empty_default_file_is_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            own = Path(tmp, "cert.pem")
            own.write_text("", encoding="ascii")
            self.assertEqual(self.run_hook(Defaults(cafile=str(own))), (tls.MACOS_CA_FILE, None))

    def test_a_hashed_default_folder_is_left_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "0123abcd.0").write_text("x", encoding="ascii")
            self.assertEqual(self.run_hook(Defaults(capath=folder)), (None, None))

    def test_the_users_choice_is_kept(self):
        self.assertEqual(self.run_hook(SSL_CERT_FILE="/chosen.pem"), ("/chosen.pem", None))
        self.assertEqual(self.run_hook(SSL_CERT_DIR="/chosen"), (None, "/chosen"))

    def test_other_systems_are_left_alone(self):
        self.assertEqual(self.run_hook(platform="win32"), (None, None))

    def test_no_macos_roots_sets_nothing(self):
        with mock.patch.object(tls, "MACOS_CA_FILE", f"{ABSENT_PREFIX}/system.pem"):
            self.assertEqual(self.run_hook(), (None, None))

    def test_a_macos_root_file_without_authorities_sets_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp, "cert.pem")
            empty.write_text("", encoding="ascii")
            with mock.patch.object(tls, "MACOS_CA_FILE", str(empty)):
                self.assertEqual(self.run_hook(), (None, None))


if __name__ == "__main__":
    unittest.main()
