"""Tests for Escuchito's signed Ed25519 in-app auto-updater."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import plistlib
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from escuchito_core import config, jobs, services
from escuchito_core.app_service import AppService
from escuchito_core.updater import (
    TRUSTED_PUBLIC_KEYS,
    UpdateError,
    UpdateManifest,
    UpdaterHooks,
    canonical_payload,
    ed25519 as ed,
    fetch_manifest,
    installer,
    is_strictly_newer,
    parse_and_verify_manifest,
    service as updater_service,
    update_blocked_from_app,
    validate_url,
    verify_ed25519,
)


# Pure-Python RFC 8032 Ed25519 keygen/sign helper for zero-dependency test suites.
def _point_encode(pt: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, ed._P - 2, ed._P)
    ax = (x * zi) % ed._P
    ay = (y * zi) % ed._P
    val = ay | ((ax & 1) << 255)
    return val.to_bytes(32, "little")


def _ed25519_keypair(seed: bytes) -> tuple[bytes, bytes]:
    assert len(seed) == 32
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    pub = _point_encode(ed._scalar_mul(ed._BASE, a))
    return seed, pub


def _ed25519_sign(seed: bytes, message: bytes) -> bytes:
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    prefix = h[32:]
    pub = _point_encode(ed._scalar_mul(ed._BASE, a))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % ed._L
    r_bytes = _point_encode(ed._scalar_mul(ed._BASE, r))
    k = int.from_bytes(hashlib.sha512(r_bytes + pub + message).digest(), "little") % ed._L
    s = (r + k * a) % ed._L
    return r_bytes + s.to_bytes(32, "little")


def _make_signed_manifest(
    seed: bytes,
    *,
    version: str = "1.3.0",
    build: int = 10300,
    min_os: str = "26.0",
    url: str = "https://github.com/jn04dev/JN-App-Development/releases/download/escuchito-v1.3.0/Escuchito-v1.3.0-arm64.zip",
    sha256: str = "a" * 64,
    size_bytes: int = 4096,
    release_notes: str = "Signed auto-updater improvements.",
    published_at: str = "2026-12-08T19:00:00Z",
    filename: str = "Escuchito-v1.3.0-arm64.zip",
    bundle_id: str = "com.escuchito.desktop",
    arch: list[str] | None = None,
) -> tuple[bytes, dict[str, str], dict]:
    _, pub = _ed25519_keypair(seed)
    key_id = "ed25519-" + hashlib.sha256(pub).hexdigest()[:16]
    pub_b64 = base64.b64encode(pub).decode("ascii")
    arch_list = arch if arch is not None else ["arm64"]
    draft = UpdateManifest(
        bundle_id=bundle_id,
        version=version,
        build=build,
        min_os_version=min_os,
        arch=tuple(arch_list),
        filename=filename,
        url=url,
        sha256=sha256,
        size_bytes=size_bytes,
        release_notes=release_notes,
        published_at=published_at,
        key_id=key_id,
        signature="",
    )
    sig = _ed25519_sign(seed, canonical_payload(draft))
    obj = {
        "bundleId": bundle_id,
        "version": version,
        "build": build,
        "minOsVersion": min_os,
        "arch": arch_list,
        "filename": filename,
        "url": url,
        "sha256": sha256,
        "sizeBytes": size_bytes,
        "releaseNotes": release_notes,
        "publishedAt": published_at,
        "keyId": key_id,
        "signature": base64.b64encode(sig).decode("ascii"),
    }
    return json.dumps(obj).encode("utf-8"), {key_id: pub_b64}, obj


def _make_fake_app_zip(
    zip_path: Path,
    *,
    version: str = "1.3.0",
    bundle_id: str = "com.escuchito.desktop",
    executable: str = "escuchito",
    min_os: str = "26.0",
    cputype: int = 0x0100000C,
    exec_mode: int = 0o755,
    extra_links: list[tuple[str, str]] | None = None,
) -> tuple[str, int]:
    with tempfile.TemporaryDirectory() as src:
        app = Path(src) / "Escuchito.app"
        (app / "Contents" / "MacOS").mkdir(parents=True)
        (app / "Contents" / "Resources").mkdir(parents=True)
        plist_data = plistlib.dumps({
            "CFBundleIdentifier": bundle_id,
            "CFBundleShortVersionString": version,
            "CFBundleVersion": version,
            "CFBundleExecutable": executable,
            "LSMinimumSystemVersion": min_os,
        })
        (app / "Contents" / "Info.plist").write_bytes(plist_data)
        exe_file = app / "Contents" / "MacOS" / executable
        # Valid 64-bit little-endian Mach-O header with requested cputype (default arm64 = 0x0100000C)
        exe_file.write_bytes(struct.pack("<II", 0xFEEDFACF, cputype) + b"\x00" * 64)
        os.chmod(exe_file, exec_mode)
        (app / "Contents" / "Resources" / "marker.txt").write_text(f"v{version}", encoding="utf-8")
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(app.rglob("*")):
                if item.is_file():
                    zf.write(item, item.relative_to(src))
            for rel, target in (extra_links or []):
                info = zipfile.ZipInfo(f"Escuchito.app/{rel}")
                info.create_system = 3
                info.external_attr = (0o120777 << 16)
                zf.writestr(info, target)
    return installer.streaming_sha256(zip_path), zip_path.stat().st_size


class Ed25519Tests(unittest.TestCase):
    def test_rfc8032_vectors_and_tamper_resistance(self):
        # RFC 8032 Section 7.1 TEST 1 (empty message)
        pk1 = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig1 = bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        )
        self.assertTrue(verify_ed25519(pk1, b"", sig1))
        self.assertFalse(verify_ed25519(pk1, b"x", sig1))
        bad_sig = bytes([sig1[0] ^ 1]) + sig1[1:]
        self.assertFalse(verify_ed25519(pk1, b"", bad_sig))

        # RFC 8032 Section 7.1 TEST 2 (1-byte message 0x72)
        pk2 = bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
        sig2 = bytes.fromhex(
            "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
            "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
        )
        self.assertTrue(verify_ed25519(pk2, b"\x72", sig2))
        self.assertFalse(verify_ed25519(pk1, b"\x72", sig2))

        # Non-canonical S >= L refused
        non_canon_sig = sig1[:32] + ed._L.to_bytes(32, "little")
        self.assertFalse(verify_ed25519(pk1, b"", non_canon_sig))

        # Low-order identity public key refused
        identity_pk = (1).to_bytes(32, "little")
        self.assertFalse(verify_ed25519(identity_pk, b"", sig1))
        self.assertFalse(verify_ed25519(b"short", b"", sig1))
        self.assertFalse(verify_ed25519(pk1, b"", b"short"))


class ManifestVerificationTests(unittest.TestCase):
    def setUp(self):
        self.seed = bytes(range(32))

    def test_valid_signed_manifest_verifies(self):
        # Verify every pinned release public key matches its own keyId derivation
        for key_id, pub_b64 in TRUSTED_PUBLIC_KEYS.items():
            raw_pub = base64.b64decode(pub_b64, validate=True)
            self.assertEqual(len(raw_pub), 32)
            self.assertEqual(key_id, "ed25519-" + hashlib.sha256(raw_pub).hexdigest()[:16])

        raw, keys, _ = _make_signed_manifest(self.seed)
        m = parse_and_verify_manifest(raw, trusted_keys=keys)
        self.assertEqual(m.version, "1.3.0")
        self.assertEqual(m.build, 10300)
        self.assertEqual(m.bundle_id, "com.escuchito.desktop")

    def test_tampered_fields_or_wrong_key_fail_closed(self):
        raw, keys, obj = _make_signed_manifest(self.seed)
        for field, value in (
            ("version", "1.3.1"),
            ("sha256", "b" * 64),
            ("sizeBytes", 4097),
            ("releaseNotes", "Tampered notes!"),
            ("url", "https://github.com/jn04dev/JN-App-Development/releases/download/escuchito-v1.3.0/other.zip"),
        ):
            with self.subTest(field=field):
                tampered = dict(obj, **{field: value})
                with self.assertRaises(UpdateError):
                    parse_and_verify_manifest(json.dumps(tampered).encode("utf-8"), trusted_keys=keys)

        # Untrusted key fails closed
        other_seed = bytes(reversed(range(32)))
        _, other_pub = _ed25519_keypair(other_seed)
        wrong_keys = {obj["keyId"]: base64.b64encode(other_pub).decode("ascii")}
        with self.assertRaises(UpdateError):
            parse_and_verify_manifest(raw, trusted_keys=wrong_keys)
        with self.assertRaises(UpdateError):
            parse_and_verify_manifest(raw, trusted_keys={})

    def test_url_size_downgrade_and_schema_bounds(self):
        self.assertTrue(is_strictly_newer("1.2.1", "1.2.0"))
        self.assertTrue(is_strictly_newer("2.0.0", "1.9.9"))
        self.assertFalse(is_strictly_newer("1.2.0", "1.2.0"))
        self.assertFalse(is_strictly_newer("1.1.9", "1.2.0"))

        with self.assertRaises(UpdateError):
            validate_url("http://github.com/jn04dev/JN-App-Development/releases/download/x/y.zip")
        with self.assertRaises(UpdateError):
            validate_url("https://evil.example/Escuchito.zip")
        with self.assertRaises(UpdateError):
            validate_url("https://user:pass@github.com/a/b.zip")
        self.assertTrue(validate_url("http://127.0.0.1:9999/latest.json", allow_loopback=True).startswith("http://127.0.0.1"))

        raw, keys, _ = _make_signed_manifest(self.seed, size_bytes=300 * 1024 * 1024)
        with self.assertRaises(UpdateError):
            parse_and_verify_manifest(raw, trusted_keys=keys)

        raw_bad_file, keys2, _ = _make_signed_manifest(self.seed, filename="../escape.zip")
        with self.assertRaises(UpdateError):
            parse_and_verify_manifest(raw_bad_file, trusted_keys=keys2)


class InstallerVerificationAndSwapTests(unittest.TestCase):
    def setUp(self):
        self.seed = bytes(range(1, 33))

    def _mock_tool_runner(self, *, archs: str = "arm64", codesign_ok: bool = True, bundle_id: str = "com.escuchito.desktop", cert_map: dict[str, bytes] | None = None):
        def _runner(argv: list[str]) -> installer.ToolResult:
            exe = argv[0]
            if exe == "/usr/bin/ditto":
                # Pure-Python zip extract preserving symlinks for cross-platform/mini tests
                zip_src, dest = Path(argv[3]), Path(argv[4])
                with zipfile.ZipFile(zip_src) as zf:
                    for info in zf.infolist():
                        target = dest / info.filename
                        mode = info.external_attr >> 16
                        if (mode & 0o170000) == 0o120000:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            os.symlink(zf.read(info).decode("utf-8"), target)
                        elif info.is_dir():
                            target.mkdir(parents=True, exist_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(zf.read(info))
                            if mode & 0o777:
                                os.chmod(target, mode & 0o777)
                return installer.ToolResult(0, "", "")
            if exe == "/usr/bin/lipo":
                return installer.ToolResult(0, f"{archs}\n", "")
            if exe == "/usr/bin/codesign":
                if "--verify" in argv:
                    return installer.ToolResult(0 if codesign_ok else 1, "", "" if codesign_ok else "invalid signature")
                if "-dv" in argv:
                    return installer.ToolResult(0, "", f"Identifier={bundle_id}\nAuthority=Escuchito Spike Self-Signed\n")
                for arg in argv:
                    if arg.startswith("--extract-certificates="):
                        prefix = arg.split("=", 1)[1]
                        path_arg = argv[-1]
                        if cert_map and path_arg in cert_map:
                            if cert_map[path_arg] is None:
                                return installer.ToolResult(1, "", "certificate extraction failed")
                            Path(f"{prefix}0").write_bytes(cert_map[path_arg])
                        return installer.ToolResult(0, "", "")
            return installer.ToolResult(1, "", f"unexpected tool {argv}")
        return _runner

    def test_verify_extract_checks_sha_symlinks_plist_arch_codesign_and_cert(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_app = root / "Target.app"
            target_app.mkdir()
            zip_path = root / "Escuchito-v1.3.0-arm64.zip"
            sha, size = _make_fake_app_zip(
                zip_path,
                extra_links=[("Contents/Resources/good-link", "marker.txt")],
            )
            raw, keys, _ = _make_signed_manifest(self.seed, sha256=sha, size_bytes=size)
            manifest = parse_and_verify_manifest(raw, trusted_keys=keys)

            # Happy path with matching leaf certificate
            staging = root / "stage-ok"
            staging.mkdir()
            staged_expected = str(staging / "extract" / "Escuchito.app")
            cert_bytes = b"same-cert-der-bytes"
            staged = installer.verify_and_extract(
                zip_path,
                staging,
                manifest,
                target_app=target_app,
                host_os="26.1",
                tool_runner=self._mock_tool_runner(cert_map={str(target_app): cert_bytes, staged_expected: cert_bytes}),
            )
            self.assertEqual(staged.name, "Escuchito.app")

            # SHA-256 mismatch refused
            bad_manifest = UpdateManifest(**{**manifest.__dict__, "sha256": "0" * 64})
            staging_sha = root / "stage-sha"
            staging_sha.mkdir()
            with self.assertRaisesRegex(UpdateError, "SHA-256"):
                installer.verify_and_extract(zip_path, staging_sha, bad_manifest, host_os="26.1", tool_runner=self._mock_tool_runner())

            # Mismatched leaf certificate refused
            staging_cert = root / "stage-cert"
            staging_cert.mkdir()
            staged_cert_path = str(staging_cert / "extract" / "Escuchito.app")
            with self.assertRaisesRegex(UpdateError, "certificate"):
                installer.verify_and_extract(
                    zip_path,
                    staging_cert,
                    manifest,
                    target_app=target_app,
                    host_os="26.1",
                    tool_runner=self._mock_tool_runner(cert_map={str(target_app): cert_bytes, staged_cert_path: b"other-cert"}),
                )

            # Certificate extraction failure on target fails closed (never silently skipped)
            staging_ce = root / "stage-cert-err"
            staging_ce.mkdir()
            with self.assertRaisesRegex(UpdateError, "certificate"):
                installer.verify_and_extract(
                    zip_path,
                    staging_ce,
                    manifest,
                    target_app=target_app,
                    host_os="26.1",
                    tool_runner=self._mock_tool_runner(cert_map={str(target_app): None}),
                )

            # Non-arm64 (x86_64) Mach-O binary refused without invoking lipo
            x86_zip = root / "x86.zip"
            sha_x, size_x = _make_fake_app_zip(x86_zip, cputype=0x01000007)
            raw_x, keys_x, _ = _make_signed_manifest(self.seed, sha256=sha_x, size_bytes=size_x)
            manifest_x = parse_and_verify_manifest(raw_x, trusted_keys=keys_x)
            staging_x = root / "stage-x86"
            staging_x.mkdir()
            with self.assertRaisesRegex(UpdateError, "arm64"):
                installer.verify_and_extract(x86_zip, staging_x, manifest_x, host_os="26.1", tool_runner=self._mock_tool_runner())

            # Non-executable (mode 0644) Mach-O binary refused even if code signature passes
            noexec_zip = root / "noexec.zip"
            sha_ne, size_ne = _make_fake_app_zip(noexec_zip, exec_mode=0o644)
            raw_ne, keys_ne, _ = _make_signed_manifest(self.seed, sha256=sha_ne, size_bytes=size_ne)
            manifest_ne = parse_and_verify_manifest(raw_ne, trusted_keys=keys_ne)
            staging_ne = root / "stage-noexec"
            staging_ne.mkdir()
            with self.assertRaisesRegex(UpdateError, "not executable"):
                installer.verify_and_extract(noexec_zip, staging_ne, manifest_ne, host_os="26.1", tool_runner=self._mock_tool_runner())

            # Failed codesign refused
            staging_cs = root / "stage-cs"
            staging_cs.mkdir()
            with self.assertRaisesRegex(UpdateError, "code signature"):
                installer.verify_and_extract(zip_path, staging_cs, manifest, host_os="26.1", tool_runner=self._mock_tool_runner(codesign_ok=False))

            # Escaping relative symlink refused
            evil_zip = root / "evil.zip"
            sha_e, size_e = _make_fake_app_zip(evil_zip, extra_links=[("Contents/Resources/escape", "../../../../etc/passwd")])
            raw_e, keys_e, _ = _make_signed_manifest(self.seed, sha256=sha_e, size_bytes=size_e)
            manifest_e = parse_and_verify_manifest(raw_e, trusted_keys=keys_e)
            staging_e = root / "stage-evil"
            staging_e.mkdir()
            with self.assertRaisesRegex(UpdateError, "symlink"):
                installer.verify_and_extract(evil_zip, staging_e, manifest_e, host_os="26.1", tool_runner=self._mock_tool_runner())

            # Absolute symlink refused
            abs_zip = root / "abs.zip"
            sha_a, size_a = _make_fake_app_zip(abs_zip, extra_links=[("Contents/Resources/abs", "/etc/passwd")])
            raw_a, keys_a, _ = _make_signed_manifest(self.seed, sha256=sha_a, size_bytes=size_a)
            manifest_a = parse_and_verify_manifest(raw_a, trusted_keys=keys_a)
            staging_a = root / "stage-abs"
            staging_a.mkdir()
            with self.assertRaisesRegex(UpdateError, "absolute symlink"):
                installer.verify_and_extract(abs_zip, staging_a, manifest_a, host_os="26.1", tool_runner=self._mock_tool_runner())

    def test_validate_target_bundle_refuses_dmg_translocation_symlink_and_foreign_app(self):
        with self.assertRaises(UpdateError):
            installer.validate_target_bundle(Path("/Volumes/Escuchito/Escuchito.app"))
        with self.assertRaises(UpdateError):
            installer.validate_target_bundle(Path("/private/var/folders/x/AppTranslocation/abc/d/Escuchito.app"))
        with tempfile.TemporaryDirectory() as tmp:
            foreign_app = Path(tmp) / "Foreign.app"
            (foreign_app / "Contents").mkdir(parents=True)
            (foreign_app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "com.example.other",
                "CFBundleExecutable": "other",
            }))
            with self.assertRaisesRegex(UpdateError, "not Escuchito"):
                installer.validate_target_bundle(foreign_app)

            real_app = Path(tmp) / "Escuchito.app"
            (real_app / "Contents").mkdir(parents=True)
            (real_app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "com.escuchito.desktop",
                "CFBundleExecutable": "escuchito",
            }))
            link_app = Path(tmp) / "Link.app"
            link_app.symlink_to(real_app)
            with self.assertRaises(UpdateError):
                installer.validate_target_bundle(link_app)
            self.assertEqual(installer.validate_target_bundle(real_app), real_app)

    def test_detached_swap_helper_swaps_and_rolls_back_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Clean swap after child process exits
            target_app = root / "Escuchito.app"
            target_app.mkdir()
            (target_app / "version.txt").write_text("1.2.0", encoding="utf-8")

            staging = installer.create_private_staging_dir(base_dir=root)
            staged_app = staging / "Escuchito.app"
            staged_app.mkdir()
            (staged_app / "version.txt").write_text("1.3.0", encoding="utf-8")

            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.15)"])
            installer.spawn_detached_swap_helper(
                app_pid=sleeper.pid,
                core_pid=0,
                staged_app=staged_app,
                target_app=target_app,
                staging_dir=staging,
                relaunch=False,
                allowed_temp_root=root,
            )
            sleeper.wait(timeout=5)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if (
                    (target_app / "version.txt").exists()
                    and (target_app / "version.txt").read_text(encoding="utf-8") == "1.3.0"
                    and not staging.exists()
                ):
                    break
                time.sleep(0.05)
            self.assertEqual((target_app / "version.txt").read_text(encoding="utf-8"), "1.3.0")
            self.assertFalse(staging.exists())

            # 2) Failed atomic exchange leaves installed bundle completely untouched (never moved away)
            rb_target = root / "FailClosed.app"
            rb_target.mkdir()
            (rb_target / "version.txt").write_text("1.2.0", encoding="utf-8")
            rb_staging = installer.create_private_staging_dir(base_dir=root)
            rb_staged = rb_staging / "Escuchito.app"
            rb_staged.mkdir()
            (rb_staged / "version.txt").write_text("1.3.0", encoding="utf-8")

            failing_script = installer.SWAP_SCRIPT.replace('var rc = $.renameatx_np(-2, argv[0], -2, argv[1], 2);', 'var rc = 1;')
            proc = subprocess.run(
                ["/bin/sh", "-c", failing_script, "_", "0", "0", str(rb_staged), str(rb_target), str(rb_staging), "0"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual((rb_target / "version.txt").read_text(encoding="utf-8"), "1.2.0")
            self.assertIn("left untouched", proc.stdout)
            self.assertFalse(rb_staging.exists())


class UpdaterServiceAndGuardTests(unittest.TestCase):
    def setUp(self):
        self.seed = bytes(range(10, 42))

    def _make_app(self, root: Path) -> AppService:
        home = root / "home"
        tx = root / "tx"
        home.mkdir()
        tx.mkdir()
        return AppService(home=home, transcripts_dir=tx)

    def test_active_recording_transcribing_pending_cmd_and_sync_block_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._make_app(Path(tmp))
            self.addCleanup(app._stop.set)
            self.assertIsNone(update_blocked_from_app(app))

            # Active open recording session
            conn = app._conn()
            now = datetime.now(timezone.utc).isoformat()
            sid = conn.execute(
                "INSERT INTO sessions(uuid,kind,status,live_state,started_at,created_at,updated_at) VALUES ('s1','live','open','capturing',?,?,?)",
                (now, now, now),
            ).lastrowid
            conn.commit()
            conn.close()
            self.assertIn("recording", update_blocked_from_app(app).lower())

            # Close session, add transcribing segment
            conn = app._conn()
            conn.execute("UPDATE sessions SET status='ended', live_state=NULL WHERE id=?", (sid,))
            seg_id = conn.execute(
                "INSERT INTO segments(session_id,seq,source,status,started_at,start_reason) VALUES (?,1,'mic','transcribing',?,'user_start')",
                (sid, now),
            ).lastrowid
            conn.commit()
            conn.close()
            self.assertIn("transcription", update_blocked_from_app(app).lower())

            # Finish segment, add pending command
            conn = app._conn()
            conn.execute("UPDATE segments SET status='transcribed' WHERE id=?", (seg_id,))
            cmd_id = conn.execute("INSERT INTO commands(kind,created_at) VALUES ('sync_now',?)", (now,)).lastrowid
            conn.commit()
            conn.close()
            self.assertIsNotNone(update_blocked_from_app(app))

            # Complete command, add fresh active pendant sync
            conn = app._conn()
            conn.execute("UPDATE commands SET done_at=?, result='ok' WHERE id=?", (now, cmd_id))
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('standby.presence','connected')")
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('device.last_seen_at',?)", (now,))
            conn.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES ('device.sync_status',?)",
                (json.dumps({"state": "syncing", "updated_at": now}),),
            )
            conn.commit()
            conn.close()
            fake_sup = mock.Mock()
            fake_sup.poll.return_value = None
            app.children["supervisor"] = fake_sup
            self.assertIn("sync", update_blocked_from_app(app).lower())

            # While SwapGate is reserved, normal commands are refused but shutdown_for_update stays allowed
            fake_worker = mock.Mock()
            fake_worker.poll.return_value = None
            app.children["worker"] = fake_worker
            updater_service.handlers(app.ctx)
            updater_service._GATES[app.ctx].reserve_shutdown()
            with self.assertRaisesRegex(Exception, "restarting to install an update"):
                app._command({"kind": "add_marker"})
            res_cmd = app._command({"kind": "shutdown_for_update"})
            self.assertIn("command_id", res_cmd)
            updater_service._GATES[app.ctx].release_shutdown()

    def test_offline_fail_silent_throttle_and_loopback_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_app = root / "Escuchito.app"
            (target_app / "Contents").mkdir(parents=True)
            (target_app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "com.escuchito.desktop",
                "CFBundleExecutable": "escuchito",
            }))
            zip_path = root / "Escuchito-v1.3.0-arm64.zip"
            sha, size = _make_fake_app_zip(zip_path, version="1.3.0")

            # Serve zip + signed manifest over loopback HTTP
            serve_dir = root / "www"
            serve_dir.mkdir()
            (serve_dir / zip_path.name).write_bytes(zip_path.read_bytes())

            class QuietHandler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=str(serve_dir), **kwargs)

                def log_message(self, format, *args):
                    pass

            httpd = socketserver.TCPServer(("127.0.0.1", 0), QuietHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            self.addCleanup(httpd.shutdown)
            self.addCleanup(httpd.server_close)

            zip_url = f"http://127.0.0.1:{port}/{zip_path.name}"
            feed_url = f"http://127.0.0.1:{port}/escuchito-latest.json"
            raw_manifest, keys, _ = _make_signed_manifest(self.seed, url=zip_url, sha256=sha, size_bytes=size)
            (serve_dir / "escuchito-latest.json").write_bytes(raw_manifest)

            pushes: list[tuple[str, dict]] = []
            runner = jobs.JobRunner(lambda ev, payload: pushes.append((ev, payload)), start=lambda fn, name: fn())
            ctx = services.ServiceContext(
                conn=lambda: None,
                paths=lambda: None,
                settings=lambda: None,
                jobs=runner,
                push=lambda ev, payload: pushes.append((ev, payload)),
                blocked_reason=lambda: None,
                stop=threading.Event(),
            )

            # 1) Offline quiet auto-check fails silently (no error, state stays idle)
            updater_service.bind(ctx, UpdaterHooks(
                install_blocked_reason=lambda: None,
                current_version=lambda: "1.2.0",
                app_bundle_path=lambda: target_app,
                feed_url=lambda: ("http://127.0.0.1:1/unreachable.json", True),
                trusted_keys=lambda: keys,
                host_os=lambda: "26.1",
            ))
            h = updater_service.handlers(ctx)
            h["updater.check"]({"user_initiated": False})
            st = h["updater.status"](None)
            self.assertEqual(st["state"], "idle")
            self.assertIsNone(st["error"])

            # 2) Live loopback check succeeds & detects available v1.3.0; second auto-check is throttled
            spawned: list[dict] = []
            updater_service.bind(ctx, UpdaterHooks(
                install_blocked_reason=lambda: None,
                current_version=lambda: "1.2.0",
                app_bundle_path=lambda: target_app,
                feed_url=lambda: (feed_url, True),
                trusted_keys=lambda: keys,
                host_os=lambda: "26.1",
                verify_extract_fn=lambda zp, sd, mf, **kw: sd / "Escuchito.app",
                spawn_swapper_fn=lambda **kw: spawned.append(kw) or 99999,
                relaunch_after_swap=False,
            ))
            h["updater.check"]({"user_initiated": False})
            st = h["updater.status"](None)
            self.assertEqual(st["state"], "available")
            self.assertEqual(st["available"]["version"], "1.3.0")
            throttled = h["updater.check"]({"user_initiated": False})
            self.assertTrue(throttled.get("throttled"))

            # 3) Install downloads over loopback, verifies SHA-256, and hands off to swapper
            with mock.patch.object(
                installer,
                "create_private_staging_dir",
                side_effect=lambda *a, **k: Path(tempfile.mkdtemp(prefix=installer.STAGING_PREFIX, dir=str(root))),
            ):
                res = h["updater.install"]({"version": "1.3.0"})
            self.assertEqual(res["version"], "1.3.0")
            self.assertEqual(len(spawned), 1)
            done_pushes = [p for _, p in pushes if p.get("kind") == "updater.install" and p.get("state") == "done"]
            self.assertTrue(done_pushes and done_pushes[-1]["result"]["ready_to_quit"])
            # Shutdown reservation stays active after handoff so new blocking jobs & commands are refused
            self.assertTrue(updater_service.is_swapping(ctx))
            with self.assertRaises(RuntimeError):
                runner.submit("models.download", lambda j: None)
            with self.assertRaises(UpdateError):
                with updater_service.command_guard(ctx, UpdateError):
                    pass
            ctx.stop.set()


if __name__ == "__main__":
    unittest.main()
