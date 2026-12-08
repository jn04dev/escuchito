"""build/run_scratch.py: a copied store must hold no device claim (plan 5.1; ruling R29-1).

A scratch home holds no device claim, so the supervisor refuses every pendant link. A
store copied from a real profile still holds the claim unless it was removed: the core
keeps it in the store's ``meta`` table, under ``device.claimed_address`` (what the
supervisor reads to filter discovery and decide to connect, ``capture/claim.py``), with
``device.claimed_name`` and ``device.claimed_at`` beside it. A store holding any of the
three is refused before the command runs, read only, with a message that names the store
and says to remove the claim from the copy; a store with no claim, or with no ``meta``
table, passes. Held by a seeded sweep of synthetic stores against an oracle written here
(pinned seeds and a fresh one, printed). No real store is read.
"""
import contextlib
import io
import random
import sqlite3
import unittest
from unittest import mock

from tests.test_run_scratch import LauncherCase, run_scratch
from tests.test_run_scratch_roots import SEEDS, _fresh_seed

CLAIM_KEYS = ("device.claimed_address", "device.claimed_name", "device.claimed_at")
ADDRESS = "0A1B2C3D-4E5F-6071-8293-A4B5C6D7E8F9"  # the shape of a CoreBluetooth identifier, made up
OTHER_KEYS = ("device.info", "device.last_seen_at", "device.display_name." + ADDRESS,
              "device.registry." + ADDRESS + ".name", "device.claimed", "device.claimed_address.old", "schema")


class ClaimStore(LauncherCase):
    def store(self, rows=(), *, schema="CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
              extra=()):
        self.home.mkdir(parents=True, exist_ok=True)
        path = self.home / "escuchito.sqlite3"
        path.unlink(missing_ok=True)
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            for statement in (schema, *extra):
                if statement:
                    conn.execute(statement)
            if rows:
                conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", rows)
        return path


class CopiedClaimTest(ClaimStore):
    def test_a_store_holding_the_claimed_address_is_refused_naming_the_store(self):
        path = self.store([("device.claimed_address", ADDRESS), ("device.claimed_name", "Omi")])
        refused = self.assertRefused(self.env(), str(path), "device.claimed_address", "Remove the claim from the copy")
        self.assertIn("claim", str(refused))
        self.assertNotIn(ADDRESS, str(refused))

    def test_each_claim_key_alone_is_refused(self):
        for key in CLAIM_KEYS:
            with self.subTest(key=key):
                self.store([(key, ADDRESS if key.endswith("address") else "x")])
                self.assertRefused(self.env(), key)

    def test_a_store_with_no_claim_passes_and_is_unchanged(self):
        path = self.store([(key, "x") for key in OTHER_KEYS])
        before = path.read_bytes()
        run_scratch.scratch_env(self.env())
        self.assertEqual(path.read_bytes(), before)

    def test_a_store_with_no_meta_table_passes(self):
        self.store(schema="", extra=["CREATE TABLE sessions (id INTEGER PRIMARY KEY, transcript_path TEXT)",
                                     "CREATE TABLE meta_old (key TEXT, value TEXT)"])
        run_scratch.scratch_env(self.env())

    def test_the_command_never_runs_on_a_claimed_store(self):
        self.store([("device.claimed_address", ADDRESS)])
        printed = io.StringIO()
        with mock.patch.dict("os.environ", self.env(), clear=True), \
                mock.patch.object(run_scratch.os, "execvpe") as execvpe, contextlib.redirect_stderr(printed):
            code = run_scratch.main(["--", "/usr/bin/true"])
        self.assertEqual(code, 2, printed.getvalue())
        execvpe.assert_not_called()
        self.assertIn("device.claimed_address", printed.getvalue())


class ClaimSweepTest(ClaimStore):
    """Oracle: refused exactly when the ``meta`` table holds a row whose key is one of the
    three claim keys, as the core's own query matches keys (exactly; with the column
    declared ``COLLATE NOCASE``, in any case), whatever its value: set, empty, NULL, a
    number or bytes. Other ``device.*`` keys, other tables and a missing ``meta`` pass."""

    SCHEMAS = ("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
               "CREATE TABLE meta (key TEXT PRIMARY KEY, value)",
               "CREATE TABLE meta (key TEXT COLLATE NOCASE PRIMARY KEY, value)",
               "CREATE TABLE META (key TEXT, value BLOB, extra INTEGER)")
    EXTRAS = ("CREATE TABLE sessions (id INTEGER PRIMARY KEY, transcript_path TEXT)",
              "CREATE TABLE devices (address TEXT, claimed INTEGER)",
              "CREATE TABLE meta_copy (key TEXT, value TEXT)",
              "CREATE VIEW claims AS SELECT 1 AS claimed_address")

    def test_a_generated_sweep_of_copied_stores(self):
        values = [ADDRESS, ADDRESS.lower(), "", " ", None, 0, 7, 1.5, b"\x00\x01", "not an address", "Omi"]
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(60):
                schema = rng.choice(self.SCHEMAS + ("",))
                nocase = "NOCASE" in schema
                notnull = "NOT NULL" in schema
                rows, expected = [], False
                for key in rng.sample(CLAIM_KEYS + OTHER_KEYS, rng.randint(0, 4)) if schema else []:
                    if rng.random() < 0.25:
                        key = "".join(c.upper() if rng.random() < 0.5 else c for c in key)
                    value = rng.choice([v for v in values if not (notnull and v is None)])
                    rows.append((key, value))
                    expected = expected or (key.casefold() if nocase else key) in CLAIM_KEYS
                extra = rng.sample(self.EXTRAS, rng.randint(0, 2))
                self.store(rows, schema=schema, extra=extra)
                with self.subTest(seed=seed, schema=schema, rows=rows, extra=extra):
                    try:
                        run_scratch.scratch_env(self.env())
                        refused = False
                    except run_scratch.Refused as exc:
                        refused = "claim" in str(exc)
                    self.assertEqual(refused, expected)


if __name__ == "__main__":
    unittest.main()
