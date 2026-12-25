"""Verify Escuchito's version is consistent across all manifests and release-mode guard (MIG-5)."""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import escuchito_core
from escuchito_core import config, db, real_home_guard as guard

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "set_version.py"


def _load_set_version():
    spec = importlib.util.spec_from_file_location("set_version", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class VersionTests(unittest.TestCase):
    def test_all_manifests_match_core_release_version(self):
        mod = _load_set_version()
        ok, versions = mod.check_versions(REPO_ROOT)
        self.assertTrue(ok, f"version mismatch across manifests: {versions}")
        self.assertEqual(escuchito_core.__version__, "1.3.4")
        self.assertIsNotNone(
            re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", escuchito_core.__version__),
            f"expected plain release version, got {escuchito_core.__version__!r}",
        )
        for loc, val in versions.items():
            self.assertEqual(val, escuchito_core.__version__, loc)

    def test_set_version_updates_all_manifests_in_temp_copy_and_rejects_bad_input(self):
        mod = _load_set_version()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (
                "core/escuchito_core/__init__.py",
                "shell/src-tauri/tauri.conf.json",
                "shell/src-tauri/Cargo.toml",
                "shell/src-tauri/Cargo.lock",
                "shell/package.json",
                "shell/package-lock.json",
            ):
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / rel, dst)
            updated = mod.set_versions("1.2.3", root)
            self.assertTrue(all(v == "1.2.3" for v in updated.values()), updated)
            ok, checked = mod.check_versions(root)
            self.assertTrue(ok, checked)
            with self.assertRaises(ValueError):
                mod.set_versions("not-a-version", root)

    def test_live_release_version_allows_frozen_default_home_and_refuses_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "app-home"
            fake_tx = base / "transcripts"
            env_clear = {config.ENV_HOME: "", config.ENV_TRANSCRIPTS: ""}
            with (
                mock.patch.object(config, "_DEFAULT_HOME", fake_home),
                mock.patch.object(config, "_DEFAULT_TRANSCRIPTS", fake_tx),
                mock.patch.dict(os.environ, env_clear, clear=False),
            ):
                os.environ.pop(config.ENV_HOME, None)
                os.environ.pop(config.ENV_TRANSCRIPTS, None)
                # Source run at live 1.0.0 is still refused (PD-5, X1).
                with mock.patch.object(sys, "frozen", False, create=True):
                    with self.assertRaises(guard.RealHomeRefused):
                        config.load()
                # Frozen build at live 1.0.0 succeeds and migrates the store (MIG-5).
                with mock.patch.object(sys, "frozen", True, create=True):
                    paths = config.load()
                    self.assertEqual(paths.home.resolve(), fake_home.resolve())
                    paths.ensure_dirs()
                    conn = db.open_db(paths.store)
                    try:
                        version = conn.execute("PRAGMA user_version").fetchone()[0]
                        self.assertGreaterEqual(version, 6)
                    finally:
                        conn.close()


if __name__ == "__main__":
    unittest.main()
