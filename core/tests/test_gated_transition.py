"""Crash-intent and reconciliation tests independent from RMS scoring."""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from escuchito_core.pipeline import gated_transition, junk_gate
from escuchito_core.pipeline.ambient_classify import STANDBY_AMBIENT
from escuchito_core.pipeline.gated_transition import (
    Forward,
    GateRow,
    GateTransitionIntent,
    Rollback,
    Unresolved,
    _commit_gate_transition,
    _intent_json,
    _new_gate_intent,
    classify,
    reconcile_gate_intents,
)
from escuchito_core.pipeline.quarantine import (
    QuarantineKind,
    copy_audio,
)

from tests._realstore import RealStoreTestCase, segments_ddl


BASE = datetime(2026, 7, 21, 9, 0, 0, tzinfo=timezone.utc)


def _connection():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(segments_ddl())
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return conn


class ClassifierTests(unittest.TestCase):
    def setUp(self):
        self.intent = GateTransitionIntent(
            key="junk_gate.transition.1.test",
            segment_id=1,
            source_path=Path("/local/source.wav"),
            gated_path=Path("/local/gated/copy.wav"),
            size_bytes=4,
            sha256="0" * 64,
            rms_score=100.0,
            threshold=900.0,
            withheld_reason="low audio energy",
            quarantined_at=BASE.isoformat(),
        )

    def _row(self, status, path, source="omi_offline"):
        return GateRow(source=source, status=status, media_path=Path(path))

    def test_reconcile_table_is_a_pure_three_way_classification(self):
        captured = self._row("captured", self.intent.source_path)
        gated = self._row("gated", self.intent.gated_path)

        forward = classify(self.intent, True, True, captured)
        self.assertIsInstance(forward, Forward)
        self.assertTrue(forward.update_row)

        already_forward = classify(self.intent, True, True, gated)
        self.assertIsInstance(already_forward, Forward)
        self.assertFalse(already_forward.update_row)

        rollback = classify(self.intent, False, True, gated)
        self.assertIsInstance(rollback, Rollback)
        self.assertTrue(rollback.update_row)

        already_rolled_back = classify(self.intent, False, True, captured)
        self.assertIsInstance(already_rolled_back, Rollback)
        self.assertFalse(already_rolled_back.update_row)

        self.assertIsInstance(
            classify(self.intent, False, False, captured), Unresolved
        )
        self.assertIsInstance(
            classify(
                self.intent,
                True,
                True,
                self._row("published", self.intent.gated_path),
            ),
            Unresolved,
        )


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.app_support = self.root / "appsupport"
        self.media = self.app_support / "media"
        self.vault = self.root / "vault"
        self.media.mkdir(parents=True)
        self.vault.mkdir()
        self.conn = _connection()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _segment(self, path):
        cur = self.conn.execute(
            "INSERT INTO segments (source, status, media_path) "
            "VALUES ('omi_offline','captured',?)",
            (str(path),),
        )
        return int(cur.lastrowid)

    def _copy_and_intent(self, source, segment_id):
        copied = copy_audio(
            source,
            self.app_support,
            QuarantineKind.GATED,
            vault_root=self.vault,
            now=BASE,
        )
        return copied, _new_gate_intent(
            segment_id,
            copied,
            withheld_reason="low audio energy: max windowed RMS 100 at or below 900",
            rms_score=100.0,
            threshold=900.0,
        )

    def test_envelope_uses_manifest_schema_name_and_hash_evidence(self):
        source = self.media / "envelope.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        _copied, intent = self._copy_and_intent(source, segment_id)

        payload = json.loads(_intent_json(intent))

        self.assertEqual(payload["schema"], 1)
        self.assertNotIn("version", payload)
        self.assertEqual(payload["state"], "finalized")
        self.assertEqual(len(payload["sha256"]), 64)

    def test_same_size_corrupt_copy_never_authorises_source_unlink(self):
        source = self.media / "original.wav"
        source.write_bytes(b"GOOD")
        segment_id = self._segment(source)
        copied, intent = self._copy_and_intent(source, segment_id)
        _commit_gate_transition(self.conn, intent)
        copied.path.write_bytes(b"EVIL")

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.completed, ())
        self.assertEqual(outcome.rolled_back, (segment_id,))
        self.assertEqual(outcome.unresolved, ())
        self.assertEqual(source.read_bytes(), b"GOOD")
        row = self.conn.execute(
            "SELECT status, media_path FROM segments WHERE id=?", (segment_id,)
        ).fetchone()
        self.assertEqual(row["status"], "captured")
        self.assertEqual(row["media_path"], str(source))

    def test_forward_roll_restores_a_construction_based_gate_reason(self):
        """The reconciler replays the envelope, so the reason must live IN the envelope.

        Gate 1 D / gate 3 D. FR-57 used to commit the gated transition and then write
        ``error='standby_ambient'`` in a SECOND, unprotected statement. The reconciler
        forward-rolls from the intent alone, so after a crash it restored a gated row
        with a NULL error -- and the publish filter, which excludes ambient sessions by
        exactly that error, no longer matched. The session published a transcript of
        ambient room audio into the vault.
        """
        source = self.media / "ambient.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        copied = copy_audio(
            source,
            self.app_support,
            QuarantineKind.GATED,
            vault_root=self.vault,
            now=BASE,
        )
        intent = _new_gate_intent(
            segment_id, copied,
            withheld_reason="recorded in range with no capture command (standby ambient)",
            error="standby_ambient",
        )
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)",
            (intent.key, _intent_json(intent)),
        )

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.completed, (segment_id,))
        row = self.conn.execute(
            "SELECT status, error, rms_score, threshold FROM segments WHERE id=?",
            (segment_id,),
        ).fetchone()
        self.assertEqual(row["status"], "gated")
        self.assertEqual(
            row["error"],
            "standby_ambient",
            "the forward-roll must restore the reason, not just the status",
        )
        # A construction-based gate measured nothing, so it records nothing. The old
        # 0.0/0.0 sentinel existed only to satisfy the scored validator.
        self.assertIsNone(row["rms_score"])
        self.assertIsNone(row["threshold"])

    def test_every_gated_transition_must_say_why_and_may_also_measure(self):
        """FR-59 as amended 2026-08-31. The reason is REQUIRED and a measurement is an
        optional all-or-nothing pair beside it.

        This replaces a scored-XOR-construction test. The XOR made the reason and the
        measurement alternatives, so FR-9 -- the scored gate, and the dominant quarantine
        population -- had nowhere to say why and left the reason NULL by construction.
        What the XOR genuinely protected is kept and still asserted below: a gate that
        measured nothing must not fabricate half a measurement to satisfy a validator."""
        source = self.media / "shapes.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        copied = copy_audio(
            source,
            self.app_support,
            QuarantineKind.GATED,
            vault_root=self.vault,
            now=BASE,
        )
        with self.assertRaises(TypeError):   # omitting it is a signature error
            _new_gate_intent(segment_id, copied)
        with self.assertRaises(ValueError):  # passing nothing for it is a value error
            _new_gate_intent(segment_id, copied, withheld_reason="")
        with self.assertRaises(ValueError):  # a blank reason is not a reason
            _new_gate_intent(segment_id, copied, withheld_reason="   ")
        with self.assertRaises(ValueError):  # half a measurement is a fabricated one
            _new_gate_intent(segment_id, copied, withheld_reason="why", rms_score=1.0)
        with self.assertRaises(ValueError):
            _new_gate_intent(segment_id, copied, withheld_reason="why", threshold=900.0)

        # Scored and construction-based now differ only in whether they measured, which
        # is the honest distinction; both carry a reason.
        scored = _new_gate_intent(segment_id, copied, withheld_reason="quiet",
                                  rms_score=1.0, threshold=900.0)
        self.assertEqual(scored.withheld_reason, "quiet")
        bare = _new_gate_intent(segment_id, copied, withheld_reason="ambient",
                                error="standby_ambient")
        self.assertIsNone(bare.rms_score)
        # A measurement ALONGSIDE a construction-based error is now legal, and that is
        # the point: FR-9 records what it measured and still says why.
        both = _new_gate_intent(segment_id, copied, withheld_reason="quiet",
                                rms_score=1.0, threshold=900.0, error="standby_ambient")
        self.assertEqual((both.rms_score, both.error), (1.0, "standby_ambient"))

    def _scored_intent_json(self, copied, segment_id, rms_score, threshold, key):
        return _intent_json(
            gated_transition.GateTransitionIntent(
                key=key,
                segment_id=segment_id,
                source_path=copied.source,
                gated_path=copied.path,
                size_bytes=copied.size_bytes,
                sha256=gated_transition._copy_digest(copied),
                rms_score=rms_score,
                threshold=threshold,
                withheld_reason="low audio energy",
                quarantined_at=BASE.isoformat(),
            )
        )

    def test_reader_accepts_every_threshold_the_writer_rules_legal(self):
        """FR-59: the reader's envelope must equal the writer's, never be tighter.

        `junk_gate._ruled_threshold` (the writer) accepts any finite `>= 0`, and
        `decide_rms` gates on `score <= threshold`, so threshold=0 gates exactly digital
        silence -- a real decision, not a degenerate one. `_parse_intent` (the reader)
        previously rejected `<= 0`, so a legally written zero-threshold intent could
        never be replayed. Writer and reader are asserted against EACH OTHER here rather
        than each against a hard-coded number, so the two cannot drift apart again.
        """
        source = self.media / "envelope.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        copied = copy_audio(
            source,
            self.app_support,
            QuarantineKind.GATED,
            vault_root=self.vault,
            now=BASE,
        )
        for threshold in (0.0, 1e-9, 1.0, junk_gate.DEFAULT_RMS_THRESHOLD):
            with self.subTest(threshold=threshold):
                # The writer rules it legal...
                self.assertEqual(junk_gate._ruled_threshold(threshold), threshold)
                self.assertTrue(junk_gate.decide_rms(threshold, threshold).gated)
                # ...so the reader must parse it back. The score sits at the gate edge,
                # which is the boundary decide_rms actually gates on.
                key = f"junk_gate.transition.{segment_id}.t{threshold}"
                intent = gated_transition._parse_intent(
                    key,
                    self._scored_intent_json(
                        copied, segment_id, threshold, threshold, key
                    ),
                )
                self.assertEqual(intent.threshold, threshold)
                self.assertEqual(intent.rms_score, threshold)

    def test_reader_refuses_a_negative_threshold_the_writer_also_refuses(self):
        """The other end of the FR-59 envelope, and WHICH check enforces it.

        No non-negative score can fall at or below a negative threshold, so such an
        intent records a gate that cannot have fired, and both ends refuse it. On the
        reader that refusal comes from the `rms_score > threshold` ordering relation, NOT
        from a `threshold < 0` twin: `0 <= rms_score <= threshold` already implies
        `threshold >= 0`. This test is written as a behaviour assertion for exactly that
        reason -- it must keep passing however the envelope is expressed, and it fails
        when the relation that really enforces it is removed.
        """
        source = self.media / "negative.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        copied = copy_audio(
            source,
            self.app_support,
            QuarantineKind.GATED,
            vault_root=self.vault,
            now=BASE,
        )
        with self.assertRaises(ValueError):
            junk_gate._ruled_threshold(-1.0)
        key = "junk_gate.transition.1.negative"
        with self.assertRaises(ValueError):
            gated_transition._parse_intent(
                key, self._scored_intent_json(copied, segment_id, 0.0, -1.0, key)
            )

    def test_a_zero_threshold_intent_reconciles_instead_of_stranding(self):
        """The end-to-end consequence of FR-59, at the reconciler rather than the parser.

        A zero-threshold intent left over from a crash between the atomic transition and
        the intent clear must be FORWARD-ROLLED and cleared. Under the old `<= 0` reader
        it parsed as invalid, so it stayed in `meta` and was re-reported unresolved on
        every pass for the life of the store.
        """
        source = self.media / "silence.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        copied = copy_audio(
            source,
            self.app_support,
            QuarantineKind.GATED,
            vault_root=self.vault,
            now=BASE,
        )
        key = "junk_gate.transition.1.zero"
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)",
            (key, self._scored_intent_json(copied, segment_id, 0.0, 0.0, key)),
        )

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.unresolved, ())
        self.assertEqual(outcome.completed, (segment_id,))
        row = self.conn.execute(
            "SELECT status, threshold FROM segments WHERE id=?",
            (segment_id,),
        ).fetchone()
        self.assertEqual(row["status"], "gated")
        self.assertEqual(row["threshold"], 0.0)
        self.assertIsNone(
            self.conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)
            ).fetchone(),
            "a reconciled intent must be cleared, not left to be re-reported",
        )

    def test_one_malformed_intent_does_not_abort_the_whole_pass(self):
        """A stored `[]` used to raise AttributeError past the per-intent handler.

        The same JSON-object bug was fixed in rtc_evidence in the previous commit and
        missed here, where the blast radius is larger: one bad row meant every later
        gate and failed intent went unreconciled.
        """
        source = self.media / "good.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        copied, intent = self._copy_and_intent(source, segment_id)
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)",
            ("junk_gate.transition.0.malformed", "[]"),
        )
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)",
            (intent.key, _intent_json(intent)),
        )

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(
            outcome.completed,
            (segment_id,),
            "the good intent behind the malformed one must still be reconciled",
        )

    def test_forward_row_and_intent_clear_share_one_transaction(self):
        source = self.media / "forward.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        copied, intent = self._copy_and_intent(source, segment_id)
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)",
            (intent.key, _intent_json(intent)),
        )
        statements = []
        self.conn.set_trace_callback(statements.append)

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.completed, (segment_id,))
        self.assertFalse(source.exists())
        self.assertTrue(copied.path.is_file())
        transactional = [
            statement.upper()
            for statement in statements
            if statement.upper().startswith(
                ("BEGIN", "UPDATE SEGMENTS", "DELETE FROM META", "COMMIT")
            )
        ]
        update_at = next(
            index
            for index, statement in enumerate(transactional)
            if statement.startswith("UPDATE SEGMENTS")
        )
        delete_at = next(
            index
            for index, statement in enumerate(transactional)
            if statement.startswith("DELETE FROM META")
        )
        self.assertTrue(transactional[update_at - 1].startswith("BEGIN"))
        self.assertEqual(delete_at, update_at + 1)
        self.assertTrue(transactional[delete_at + 1].startswith("COMMIT"))

    def test_committed_transition_is_finished_without_a_test_hook(self):
        source = self.media / "committed.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        copied, intent = self._copy_and_intent(source, segment_id)
        _commit_gate_transition(self.conn, intent)

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.completed, (segment_id,))
        self.assertFalse(source.exists())
        self.assertTrue(copied.path.is_file())
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0], 0
        )

    def test_one_failing_intent_does_not_abort_the_rest_of_the_pass(self):
        # THE discriminating case for containment. When this loop was extracted out
        # of junk_gate it lost the per-intent handler, so a single raise propagated
        # out of reconcile_gate_intents and every LATER intent went unexamined, its
        # audio unreconciled and its intent pinned forever. A single-intent store
        # cannot tell that apart from "raised after finishing", so use two.
        bad_source = self.media / "aaa-bad.wav"
        bad_source.write_bytes(b"audio-bad")
        bad_segment = self._segment(bad_source)
        _bad_copy, bad_intent = self._copy_and_intent(bad_source, bad_segment)

        good_source = self.media / "zzz-good.wav"
        good_source.write_bytes(b"audio-good")
        good_segment = self._segment(good_source)
        _good_copy, good_intent = self._copy_and_intent(good_source, good_segment)

        for intent in (bad_intent, good_intent):
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES (?,?)",
                (intent.key, _intent_json(intent)),
            )

        real_delete = gated_transition._delete_original_after_commit

        def fail_only_the_bad_one(intent, *args, **kwargs):
            if intent.segment_id == bad_segment:
                raise OSError("simulated reconcile failure")
            return real_delete(intent, *args, **kwargs)

        with mock.patch.object(
            gated_transition,
            "_delete_original_after_commit",
            side_effect=fail_only_the_bad_one,
        ):
            outcome = reconcile_gate_intents(
                self.conn, self.app_support, vault_root=self.vault
            )

        # the bad intent is retained for a later pass...
        self.assertIn(bad_intent.key, outcome.unresolved)
        # ...and the good one was STILL reconciled, which is the whole point
        self.assertIn(good_segment, outcome.completed)
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM segments WHERE id=?", (good_segment,)
            ).fetchone()[0],
            "gated",
        )
        # the good intent is cleared; the bad one survives for the retry
        remaining = {
            r[0] for r in self.conn.execute("SELECT key FROM meta").fetchall()
        }
        self.assertIn(bad_intent.key, remaining)
        self.assertNotIn(good_intent.key, remaining)

    def test_crash_after_unlink_retains_intent_and_retries_forward_roll(self):
        class SimulatedCrash(BaseException):
            pass

        source = self.media / "unlink-crash.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        _copied, intent = self._copy_and_intent(source, segment_id)
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)",
            (intent.key, _intent_json(intent)),
        )
        real_delete = gated_transition._delete_original_after_commit

        def delete_then_crash(*args, **kwargs):
            real_delete(*args, **kwargs)
            raise SimulatedCrash()

        with mock.patch.object(
            gated_transition,
            "_delete_original_after_commit",
            side_effect=delete_then_crash,
        ):
            # The failure is CONTAINED, not propagated: this intent is retained as
            # unresolved and the pass returns normally. (This test previously
            # asserted the raise, which could not distinguish "raised after the loop
            # finished" from "raised instead of the loop" on a single-intent store;
            # the multi-intent test below is what actually discriminates.)
            outcome = reconcile_gate_intents(
                self.conn, self.app_support, vault_root=self.vault
            )
            self.assertEqual(outcome.unresolved, (intent.key,))
            self.assertEqual(outcome.completed, ())

        row = self.conn.execute(
            "SELECT status, media_path FROM segments WHERE id=?", (segment_id,)
        ).fetchone()
        self.assertEqual(row["status"], "captured")
        self.assertEqual(row["media_path"], str(source))
        self.assertFalse(source.exists())
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0], 1
        )

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.completed, (segment_id,))
        self.assertEqual(
            self.conn.execute("SELECT status FROM segments WHERE id=?", (segment_id,))
            .fetchone()[0],
            "gated",
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0], 0
        )

    def test_missing_source_parent_is_success_and_clears_intent(self):
        staging = self.media / "swept-staging"
        staging.mkdir()
        source = staging / "gone.wav"
        source.write_bytes(b"audio")
        segment_id = self._segment(source)
        _copied, intent = self._copy_and_intent(source, segment_id)
        _commit_gate_transition(self.conn, intent)
        source.unlink()
        staging.rmdir()

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.completed, (segment_id,))
        self.assertEqual(outcome.unresolved, ())
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0], 0
        )


class GateTransitionRealStoreTests(RealStoreTestCase):
    """The commit and reconcile paths against the store ``open_db`` produces.

    ``ReconciliationTests`` above runs on a two-table ``_connection`` fixture whose
    ``segments`` has no ``session_id``, no NOT NULLs beyond source/status, and no
    CHECK constraints. It therefore cannot observe whether the guarded row CAS in
    ``_commit_transition`` writes a status the shipped schema will actually accept,
    nor whether ``meta`` behaves as the real store's ``meta`` does. These tests close
    that gap by driving the same functions through the migrated schema.
    """

    def setUp(self):
        super().setUp()
        self.app_support = self.root / "appsupport"
        self.media = self.app_support / "media"
        self.vault = self.root / "vault"
        self.media.mkdir(parents=True)
        self.vault.mkdir()
        self.session_id = self.insert_session()

    def _source(self, name: str) -> Path:
        path = self.media / name
        path.write_bytes(b"audio")
        return path

    def _copy_and_intent(self, source, segment_id):
        copied = copy_audio(
            source,
            self.app_support,
            QuarantineKind.GATED,
            vault_root=self.vault,
            now=BASE,
        )
        return copied, _new_gate_intent(
            segment_id, copied,
            withheld_reason="low audio energy: max windowed RMS 100 at or below 900",
            rms_score=100.0, threshold=900.0,
        )

    def test_commit_writes_a_status_and_columns_the_shipped_schema_accepts(self):
        # The CAS writes status='gated' plus rms_score and threshold in one UPDATE.
        # On the real store 'gated' must satisfy the segments.status CHECK and
        # threshold must exist (v2). The fixture constrains neither.
        source = self._source("commit.wav")
        segment_id = self.insert_segment(self.session_id, media_path=str(source))
        _copied, intent = self._copy_and_intent(source, segment_id)

        _commit_gate_transition(self.conn, intent)

        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "gated")
        self.assertEqual(row["media_path"], str(intent.gated_path))
        self.assertEqual(row["rms_score"], 100.0)
        self.assertEqual(row["threshold"], 900.0)
        self.assertEqual(self.meta_keys(), {intent.key})  # intent durable, uncleared

    def test_crash_between_commit_and_clear_rolls_forward_on_the_migrated_store(self):
        # The real crash window: the transaction committed (row gated, intent stored)
        # but the process died before _clear_gate_intent. Restart must roll FORWARD --
        # remove the original, clear the intent -- not resurrect the captured row.
        source = self._source("rollforward.wav")
        segment_id = self.insert_segment(self.session_id, media_path=str(source))
        _copied, intent = self._copy_and_intent(source, segment_id)
        _commit_gate_transition(self.conn, intent)
        self.assertEqual(self.meta_keys(), {intent.key})

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.completed, (segment_id,))
        self.assertEqual(outcome.unresolved, ())
        self.assertEqual(self.segment_row(segment_id)["status"], "gated")
        self.assertFalse(source.exists())  # original removed on the forward roll
        self.assertEqual(self.meta_keys(), set())

    def test_reconcile_rolls_back_to_a_status_the_check_admits(self):
        # The rollback arm writes status='captured'. 'captured' is CHECK-admitted, but
        # nothing in this module proved it against the real constraint. Delete the
        # durable copy so the evidence forces a rollback rather than a forward roll.
        source = self._source("rollback.wav")
        segment_id = self.insert_segment(self.session_id, media_path=str(source))
        copied, intent = self._copy_and_intent(source, segment_id)
        _commit_gate_transition(self.conn, intent)
        copied.path.unlink()  # durable copy gone, original still present

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.rolled_back, (segment_id,))
        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "captured")
        self.assertEqual(row["media_path"], str(source))
        self.assertEqual(self.meta_keys(), set())


if __name__ == "__main__":
    unittest.main()


class LegacyIntentUpgradeTests(unittest.TestCase):
    """Intents persisted BEFORE withheld_reason existed must still forward-roll.

    `withheld_reason` became mandatory on 2026-08-31 while INTENT_SCHEMA stayed at 1, so
    every gated intent written by the preceding implementation lacks the field. A reader
    that simply required it would report those permanently invalid instead of rolling them
    forward, stranding a crash-surviving intent forever and leaving duplicate source and
    quarantine files behind it. These payloads are the two shapes that writer produced.
    """

    def _legacy(self, **overrides):
        payload = {
            "schema": 1,
            "state": "finalized",
            "segment_id": 7,
            "source_path": "/local/source.wav",
            "gated_path": "/local/gated/copy.wav",
            "size_bytes": 4,
            "sha256": "0" * 64,
            "rms_score": 100.0,
            "threshold": 600.0,
            "quarantined_at": BASE.isoformat(),
            "kind": "gated",
            "source_status": "captured",
            "source_error": None,
            "error": None,
        }
        payload.update(overrides)
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    def test_a_legacy_scored_intent_parses_and_derives_its_reason(self):
        intent = gated_transition._parse_intent("k", self._legacy())
        self.assertEqual(intent.rms_score, 100.0)
        self.assertIn("100", intent.withheld_reason)
        self.assertIn("600", intent.withheld_reason)

    def test_a_legacy_construction_based_intent_carries_its_error_forward(self):
        intent = gated_transition._parse_intent(
            "k", self._legacy(rms_score=None, threshold=None, error="standby_ambient")
        )
        self.assertEqual(intent.withheld_reason, "standby_ambient")
        self.assertIsNone(intent.rms_score)

    def test_a_current_intent_keeps_its_own_reason_verbatim(self):
        intent = gated_transition._parse_intent(
            "k", self._legacy(withheld_reason="transcript_junk: 6 distinct 4-grams in 96s")
        )
        self.assertEqual(
            intent.withheld_reason, "transcript_junk: 6 distinct 4-grams in 96s"
        )

    def test_a_reasonless_envelope_may_not_claim_the_newer_origin(self):
        # `transcribing` post-dates withheld_reason entirely, so an absent-reason envelope
        # claiming it is not legacy -- it is a CURRENT envelope that lost a field, and
        # deriving for it would forward-roll a corrupted intent as though historical.
        with self.assertRaises(ValueError):
            gated_transition._parse_intent(
                "k", self._legacy(source_status="transcribing")
            )

    def test_a_whitespace_only_legacy_error_is_refused_and_that_is_deliberate(self):
        # The historical VALIDATOR tolerated it; no historical WRITER produced it (the
        # only construction-based caller passed the STANDBY_AMBIENT constant), and a
        # whitespace reason renders as the reasonless line FR-61 exists to eliminate.
        with self.assertRaises(ValueError):
            gated_transition._parse_intent(
                "k", self._legacy(rms_score=None, threshold=None, error="   ")
            )

    def test_a_score_plus_an_error_is_refused_as_it_always_was(self):
        # The old validator rejected scored-AND-construction. A compatibility path must
        # reproduce the old contract exactly, not relax it: no historical writer could
        # produce this, so deriving a reason for it would forward-roll an envelope that
        # never legally existed.
        with self.assertRaises(ValueError):
            gated_transition._parse_intent("k", self._legacy(error="standby_ambient"))

    def test_an_empty_string_error_does_not_fall_through_to_the_scored_branch(self):
        with self.assertRaises(ValueError):
            gated_transition._parse_intent(
                "k", self._legacy(rms_score=None, threshold=None, error="")
            )

    def test_a_present_but_empty_reason_is_current_format_and_is_refused_there(self):
        # Present means current-format, so the current validator owns the decision; the
        # legacy path must not quietly re-derive around it.
        with self.assertRaises(ValueError):
            gated_transition._parse_intent("k", self._legacy(withheld_reason=""))

    def test_half_a_legacy_measurement_is_refused(self):
        with self.assertRaises(ValueError):
            gated_transition._parse_intent("k", self._legacy(threshold=None))

    def test_an_intent_with_neither_a_reason_nor_evidence_is_still_refused(self):
        # The derivation is a legacy accommodation, not a way to smuggle a reasonless
        # intent past the validator.
        with self.assertRaises(ValueError):
            gated_transition._parse_intent(
                "k", self._legacy(rms_score=None, threshold=None, error=None)
            )


class WriterReaderSymmetryTests(unittest.TestCase):
    """The writer must refuse what the reader refuses.

    An intent the writer accepts and the reader cannot parse is an intent written for a
    crash that can then never be recovered from it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.app_support = root / "app"
        self.vault = root / "vault"
        self.vault.mkdir(parents=True)
        self.source = root / "s.wav"
        self.source.parent.mkdir(parents=True, exist_ok=True)
        self.source.write_bytes(b"audio")
        self.copied = copy_audio(
            self.source, self.app_support, QuarantineKind.GATED,
            vault_root=self.vault, now=BASE,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_writer_refuses_a_non_finite_measurement(self):
        for bad in (float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _new_gate_intent(1, self.copied, withheld_reason="x",
                                 rms_score=bad, threshold=600.0)

    def test_the_writer_refuses_a_score_above_its_threshold(self):
        with self.assertRaises(ValueError):
            _new_gate_intent(1, self.copied, withheld_reason="x",
                             rms_score=700.0, threshold=600.0)

    def test_the_writer_refuses_a_negative_score(self):
        with self.assertRaises(ValueError):
            _new_gate_intent(1, self.copied, withheld_reason="x",
                             rms_score=-1.0, threshold=600.0)

    def test_the_writer_refuses_an_origin_no_gate_runs_from(self):
        # A gated transition out of `transcribed` would be quarantining audio whose
        # transcript already published.
        for bad in ("transcribed", "failed", "recording", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _new_gate_intent(1, self.copied, withheld_reason="x",
                                 source_status=bad, rms_score=1.0, threshold=600.0)

    def test_everything_the_writer_accepts_the_reader_parses_back(self):
        for status in gated_transition.GATED_SOURCE_STATUSES:
            for score, threshold in ((None, None), (0.0, 0.0), (1.0, 600.0)):
                with self.subTest(status=status, score=score):
                    intent = _new_gate_intent(
                        1, self.copied, withheld_reason="why", source_status=status,
                        rms_score=score, threshold=threshold,
                        error=None if score is not None else "standby_ambient",
                    )
                    back = gated_transition._parse_intent(
                        intent.key, gated_transition._intent_json(intent)
                    )
                    self.assertEqual(back.withheld_reason, "why")
                    self.assertEqual(back.source_status, status)
                    self.assertEqual(back.rms_score, score)
