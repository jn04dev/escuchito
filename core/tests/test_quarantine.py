"""Lifecycle tests for the distinct gated and failed quarantines."""
import concurrent.futures
import json
import multiprocessing
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from escuchito_core.pipeline import gated_transition, quarantine
from escuchito_core.pipeline.gated_transition import reconcile_gate_intents
from escuchito_core.pipeline.quarantine import (
    GATED_RETENTION,
    QuarantineKind,
    copy_audio,
    delete_failed,
    is_gated_purgeable,
    move_audio,
    purge_gated,
    quarantine_dir,
    quarantine_failed,
    reveal_failed,
    retry_failed,
)
from escuchito_core.pipeline.quarantine_recovery import scavenge_partial_copies

from tests._realstore import RealStoreTestCase, segments_ddl


BASE = datetime(2026, 7, 21, 9, 0, 0, tzinfo=timezone.utc)


def _exit_during_quarantine_copy(source, app_support, vault):
    """Leave the exact reservation a killed production copy would leave."""
    from escuchito_core.pipeline import quarantine as child_quarantine

    def copy_prefix_then_exit(original, copied, _length=0):
        copied.write(original.read(4))
        copied.flush()
        os._exit(74)

    child_quarantine.shutil.copyfileobj = copy_prefix_then_exit
    child_quarantine.copy_audio(
        source,
        app_support,
        QuarantineKind.GATED,
        vault_root=vault,
        now=BASE,
    )


def _exit_after_failed_unlink(
    db_path, segment_id, source, app_support, vault_root
):
    """Crash at the post-unlink boundary in both old and durable orderings."""
    from escuchito_core.pipeline import gated_transition as child_transition
    from escuchito_core.pipeline import quarantine as child_quarantine

    source_path = Path(source)
    real_fsync_directory = child_quarantine._fsync_directory

    def fsync_then_exit(directory):
        real_fsync_directory(directory)
        if not source_path.exists():
            os._exit(77)

    real_delete = child_transition._delete_original_after_commit

    def delete_then_exit(*args, **kwargs):
        real_delete(*args, **kwargs)
        os._exit(77)

    child_quarantine._fsync_directory = fsync_then_exit
    child_transition._delete_original_after_commit = delete_then_exit
    conn = sqlite3.connect(db_path, isolation_level=None)
    child_quarantine.quarantine_failed(
        conn,
        segment_id,
        source,
        app_support,
        vault_root=vault_root,
        error="decoder crashed",
        now=BASE,
    )
    os._exit(0)


def _connection():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(segments_ddl())
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return conn


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "appsupport"
        self.vault = Path(self.tmp.name) / "vault"
        self.source = self.root / "media"
        self.source.mkdir(parents=True)
        self.vault.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _audio(self, name):
        path = self.source / name
        path.write_bytes(b"retained audio")
        return path

    def test_gated_becomes_purgeable_at_seven_days(self):
        with mock.patch.object(quarantine, "_default_now", return_value=BASE):
            move = move_audio(
                self._audio("quiet.wav"),
                self.root,
                QuarantineKind.GATED,
                vault_root=self.vault,
                now=BASE,
            )
        self.assertFalse(
            is_gated_purgeable(
                move.path, now=BASE + GATED_RETENTION - timedelta(microseconds=1)
            )
        )
        self.assertTrue(
            is_gated_purgeable(move.path, now=BASE + GATED_RETENTION)
        )

    def test_purge_removes_only_gated_and_failed_is_indefinite(self):
        with mock.patch.object(quarantine, "_default_now", return_value=BASE):
            gated = move_audio(
                self._audio("quiet.wav"),
                self.root,
                QuarantineKind.GATED,
                vault_root=self.vault,
                now=BASE,
            ).path
            failed = move_audio(
                self._audio("failed.wav"),
                self.root,
                QuarantineKind.FAILED,
                vault_root=self.vault,
                now=BASE,
            ).path
        old = (BASE - timedelta(days=365)).timestamp()
        os.utime(failed, (old, old))

        purged = purge_gated(
            self.root,
            vault_root=self.vault,
            now=BASE + GATED_RETENTION,
        )

        self.assertEqual(purged, [gated])
        self.assertFalse(gated.exists())
        self.assertTrue(failed.exists())

    def test_concurrent_same_basename_quarantines_preserve_both_recordings(self):
        first = self.source / "first" / "same.wav"
        second = self.source / "second" / "same.wav"
        first.parent.mkdir()
        second.parent.mkdir()
        first.write_bytes(b"first recording")
        second.write_bytes(b"second recording")
        allocated = threading.Barrier(2)
        original_allocator = quarantine._unique_destination

        def synchronize_after_allocation(directory, name, **kwargs):
            destination = original_allocator(directory, name, **kwargs)
            allocated.wait(timeout=5)
            return destination

        with mock.patch.object(
            quarantine, "_unique_destination", side_effect=synchronize_after_allocation
        ):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(
                        move_audio,
                        path,
                        self.root,
                        QuarantineKind.GATED,
                        vault_root=self.vault,
                        now=BASE,
                    )
                    for path in (first, second)
                ]
                moves = [future.result(timeout=5) for future in futures]

        self.assertNotEqual(moves[0].path, moves[1].path)
        self.assertEqual(
            {move.path.read_bytes() for move in moves},
            {b"first recording", b"second recording"},
        )
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())

    def test_purge_rejects_gated_symlink_into_vault(self):
        secret = self.vault / "must-survive.wav"
        secret.write_bytes(b"vault data")
        old = (BASE - timedelta(days=365)).timestamp()
        os.utime(secret, (old, old))
        (self.root / "gated").symlink_to(self.vault, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "symlink|vault"):
            purge_gated(
                self.root,
                now=BASE + GATED_RETENTION,
                vault_root=self.vault,
            )

        self.assertEqual(secret.read_bytes(), b"vault data")

    def test_copy_refuses_root_swap_after_descriptor_validation(self):
        source = Path(self.tmp.name) / "outside.wav"
        source.write_bytes(b"recording")
        detached = Path(self.tmp.name) / "detached-appsupport"
        original_reservation = quarantine._unique_destination

        def swap_then_reserve(*args, **kwargs):
            self.root.rename(detached)
            self.root.symlink_to(self.vault, target_is_directory=True)
            return original_reservation(*args, **kwargs)

        with mock.patch.object(
            quarantine, "_unique_destination", side_effect=swap_then_reserve
        ):
            with self.assertRaises((OSError, ValueError)):
                copy_audio(
                    source,
                    self.root,
                    QuarantineKind.GATED,
                    vault_root=self.vault,
                    now=BASE,
                )

        self.assertEqual(list(self.vault.iterdir()), [])
        self.assertEqual(source.read_bytes(), b"recording")

    def test_copy_refuses_gated_directory_swap_after_validation(self):
        gated = self.root / "gated"
        gated.mkdir()
        detached = self.root / "detached-gated"
        source = Path(self.tmp.name) / "outside.wav"
        source.write_bytes(b"recording")
        original_reservation = quarantine._unique_destination

        def swap_then_reserve(*args, **kwargs):
            gated.rename(detached)
            gated.symlink_to(self.vault, target_is_directory=True)
            return original_reservation(*args, **kwargs)

        with mock.patch.object(
            quarantine, "_unique_destination", side_effect=swap_then_reserve
        ):
            with self.assertRaises((OSError, ValueError)):
                copy_audio(
                    source,
                    self.root,
                    QuarantineKind.GATED,
                    vault_root=self.vault,
                    now=BASE,
                )

        self.assertEqual(list(self.vault.iterdir()), [])
        self.assertEqual(source.read_bytes(), b"recording")

    def test_purge_refuses_gated_swap_between_scan_and_unlink(self):
        gated = self.root / "gated"
        gated.mkdir()
        candidate = gated / "old.wav"
        candidate.write_bytes(b"quarantined")
        secret = self.vault / "old.wav"
        secret.write_bytes(b"vault data")
        old = (BASE - timedelta(days=365)).timestamp()
        os.utime(candidate, (old, old))
        os.utime(secret, (old, old))
        detached = self.root / "detached-gated"
        original_scandir = os.scandir
        swapped = False

        def swap_during_scan(target):
            nonlocal swapped
            if isinstance(target, int) and not swapped:
                gated.rename(detached)
                gated.symlink_to(self.vault, target_is_directory=True)
                swapped = True
            return original_scandir(target)

        with mock.patch.object(
            quarantine.os, "scandir", side_effect=swap_during_scan
        ):
            with self.assertRaisesRegex(ValueError, "changed|symlink"):
                purge_gated(
                    self.root,
                    now=BASE + GATED_RETENTION,
                    vault_root=self.vault,
                )

        self.assertEqual(secret.read_bytes(), b"vault data")
        self.assertEqual((detached / "old.wav").read_bytes(), b"quarantined")

    def test_killed_copy_is_recognisable_and_startup_scavenges_both_kinds(self):
        source = self._audio("interrupted.wav")
        process = multiprocessing.get_context("spawn").Process(
            target=_exit_during_quarantine_copy,
            args=(str(source), str(self.root), str(self.vault)),
        )
        process.start()
        process.join(timeout=10)
        if process.is_alive():
            process.kill()
            process.join()
            self.fail("fault-injection child did not exit")

        self.assertEqual(process.exitcode, 74)
        partials = list((self.root / "gated").glob(".partial-*"))
        self.assertEqual(len(partials), 1)
        self.assertEqual(partials[0].read_bytes(), b"reta")

        completed = copy_audio(
            self._audio("complete.wav"),
            self.root,
            QuarantineKind.FAILED,
            vault_root=self.vault,
            now=BASE,
        ).path
        failed_partial = self.root / "failed" / ".partial-stale"
        failed_partial.write_bytes(b"stale")

        scavenged = scavenge_partial_copies(
            self.root, vault_root=self.vault
        )

        self.assertEqual(set(scavenged), {partials[0], failed_partial})
        self.assertFalse(partials[0].exists())
        self.assertFalse(failed_partial.exists())
        self.assertTrue(completed.is_file())
        self.assertFalse(completed.name.startswith(".partial-"))

    def test_move_rejects_quarantine_root_inside_vault(self):
        vault = self.vault
        root_inside_vault = vault / "appsupport"
        source = Path(self.tmp.name) / "outside.wav"
        source.write_bytes(b"audio")

        with self.assertRaisesRegex(ValueError, "vault"):
            move_audio(
                source,
                root_inside_vault,
                QuarantineKind.GATED,
                now=BASE,
                vault_root=vault,
            )

        self.assertTrue(source.is_file())
        self.assertFalse((root_inside_vault / "gated").exists())

    def test_move_rejects_vault_inside_quarantine_root(self):
        broad_root = Path(self.tmp.name)
        source = self.source / "broad-root.wav"
        source.write_bytes(b"audio")

        with self.assertRaisesRegex(ValueError, "vault"):
            move_audio(
                source,
                broad_root,
                QuarantineKind.GATED,
                now=BASE,
                vault_root=self.vault,
            )

        self.assertTrue(source.is_file())

    def test_case_variant_root_inside_vault_is_rejected_by_identity(self):
        case_variant_vault = self.vault.parent / self.vault.name.swapcase()
        self.assertTrue(os.path.samefile(case_variant_vault, self.vault))

        with self.assertRaisesRegex(ValueError, "vault"):
            quarantine_dir(
                case_variant_vault / "appsupport",
                QuarantineKind.GATED,
                vault_root=self.vault,
            )

    def test_root_inside_vault_through_symlinked_component_is_rejected(self):
        vault_alias = Path(self.tmp.name) / "vault-alias"
        vault_alias.symlink_to(self.vault, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "vault"):
            quarantine_dir(
                vault_alias / "appsupport",
                QuarantineKind.GATED,
                vault_root=self.vault,
            )

    def test_genuine_vault_sibling_root_is_accepted(self):
        self.assertEqual(
            quarantine_dir(
                self.root,
                QuarantineKind.GATED,
                vault_root=self.vault,
            ),
            self.root / "gated",
        )

    def test_copy_recognises_source_in_quarantine_through_symlink_component(self):
        gated = self.root / "gated"
        gated.mkdir()
        retained = gated / "already.wav"
        retained.write_bytes(b"audio")
        root_alias = Path(self.tmp.name) / "appsupport-alias"
        root_alias.symlink_to(self.root, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "already in gated"):
            copy_audio(
                root_alias / "gated" / retained.name,
                self.root,
                QuarantineKind.GATED,
                vault_root=self.vault,
                now=BASE,
            )

        self.assertEqual(list(gated.iterdir()), [retained])


class FailedActionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "appsupport"
        self.vault = Path(self.tmp.name) / "vault"
        self.media = self.root / "media"
        self.media.mkdir(parents=True)
        self.vault.mkdir()
        self.conn = _connection()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _segment(self, path, status="transcribing"):
        cur = self.conn.execute(
            "INSERT INTO segments (status, media_path) VALUES (?,?)",
            (status, str(path)),
        )
        return int(cur.lastrowid)

    def _audio(self, name):
        path = self.media / name
        path.write_bytes(b"audio")
        return path

    def _row(self, segment_id):
        return self.conn.execute(
            "SELECT * FROM segments WHERE id=?", (segment_id,)
        ).fetchone()

    def test_failed_audio_is_retained_revealable_and_retryable(self):
        original = self._audio("attempt.wav")
        segment_id = self._segment(original)

        with self.assertLogs(
            "escuchito_core.pipeline.quarantine", level="INFO"
        ):
            retained = quarantine_failed(
                self.conn,
                segment_id,
                original,
                self.root,
                vault_root=self.vault,
                error="decoder crashed",
                now=BASE,
            )

        self.assertEqual(retained.parent, self.root / "failed")
        self.assertTrue(retained.is_file())
        self.assertFalse(original.exists())
        row = self._row(segment_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["media_path"], str(retained))
        self.assertEqual(row["error"], "decoder crashed")
        self.assertEqual(reveal_failed(self.conn, segment_id), retained)

        retry_path = retry_failed(self.conn, segment_id)

        self.assertEqual(retry_path, retained)
        self.assertTrue(retained.is_file())
        row = self._row(segment_id)
        self.assertEqual(row["status"], "captured")
        self.assertIsNone(row["error"])

    def test_live_failed_reservation_survives_concurrent_partial_scavenge(self):
        original = self._audio("concurrent-scavenge.wav")
        segment_id = self._segment(original)
        real_commit = gated_transition._commit_failed_transition
        scavenged = []
        survived = []

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:

            def commit_after_scavenge(conn, intent):
                reservations = list((self.root / "failed").iterdir())
                self.assertEqual(len(reservations), 1)
                reservation = reservations[0]
                scavenged.extend(
                    pool.submit(
                        scavenge_partial_copies,
                        self.root,
                        vault_root=self.vault,
                    ).result(timeout=5)
                )
                survived.append(reservation.is_file())
                real_commit(conn, intent)

            with mock.patch.object(
                gated_transition,
                "_commit_failed_transition",
                side_effect=commit_after_scavenge,
            ):
                retained = quarantine_failed(
                    self.conn,
                    segment_id,
                    original,
                    self.root,
                    vault_root=self.vault,
                    error="decoder crashed",
                    now=BASE,
                )

        self.assertEqual(scavenged, [])
        self.assertEqual(survived, [True])
        self.assertTrue(retained.is_file())
        self.assertEqual(retained.read_bytes(), b"audio")
        self.assertFalse(original.exists())
        row = self._row(segment_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["media_path"], str(retained))

    def test_explicit_delete_removes_only_selected_failed_audio(self):
        original = self._audio("delete-me.wav")
        segment_id = self._segment(original)
        retained = quarantine_failed(
            self.conn,
            segment_id,
            original,
            self.root,
            vault_root=self.vault,
            now=BASE,
        )

        deleted = delete_failed(
            self.conn, segment_id, self.root, vault_root=self.vault
        )

        self.assertEqual(deleted, retained)
        self.assertFalse(retained.exists())
        row = self._row(segment_id)
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["media_path"])

    def test_delete_refuses_to_run_inside_a_caller_transaction(self):
        # PRE-EXISTING DEFECT (Wave-4 carry-forward item 3). Every other quarantine
        # transition calls _require_autocommit; delete_failed was the one entry point
        # without it. Inside a caller's transaction it renamed the file, updated the
        # row, and DURABLY UNLINKED the only copy of retained failed audio -- and the
        # caller could then ROLLBACK, restoring a row that references a file which no
        # longer exists, with the tombstone already gone so nothing could reconcile it.
        # The filesystem half cannot participate in the caller's rollback.
        original = self._audio("in-a-transaction.wav")
        segment_id = self._segment(original)
        retained = quarantine_failed(
            self.conn, segment_id, original, self.root,
            vault_root=self.vault, now=BASE,
        )

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(RuntimeError, "autocommit"):
                delete_failed(
                    self.conn, segment_id, self.root, vault_root=self.vault
                )
        finally:
            self.conn.execute("ROLLBACK")

        # LOAD-BEARING: the guard must fire BEFORE any filesystem side effect, not
        # merely exist. A guard placed after the rename/unlink would still raise and
        # still satisfy the assertion above, while having already destroyed the audio.
        self.assertTrue(retained.is_file())
        self.assertEqual(self._row(segment_id)["media_path"], str(retained))

    def test_delete_makes_the_tombstone_durable_before_clearing_the_row(self):
        # The tombstone rename is atomic but its directory entry is not durable until
        # synced. Syncing only at the END meant a crash could preserve the committed
        # row update while rolling the rename back: the file would sit under its
        # ORIGINAL name, which reconcile_delete_tombstones never inspects, against a
        # row saying NULL -- an orphan nothing can reclaim. Pin the ORDER, since that
        # is the whole property: sync after the rename, before the row stops pointing
        # at the original.
        original = self._audio("ordered-delete.wav")
        segment_id = self._segment(original)
        quarantine_failed(
            self.conn, segment_id, original, self.root,
            vault_root=self.vault, now=BASE,
        )

        events = []
        real_fsync = os.fsync

        def recording_fsync(fd):
            events.append("fsync")
            return real_fsync(fd)

        def trace(sql):
            if "media_path=NULL" in sql:
                events.append("clear_row")

        self.conn.set_trace_callback(trace)
        try:
            with mock.patch.object(os, "fsync", recording_fsync):
                delete_failed(
                    self.conn, segment_id, self.root, vault_root=self.vault
                )
        finally:
            self.conn.set_trace_callback(None)

        self.assertIn("clear_row", events)
        self.assertIn("fsync", events)
        self.assertLess(
            events.index("fsync"), events.index("clear_row"),
            f"tombstone must be durable before the row is cleared; got {events}",
        )

    def test_delete_restores_the_original_name_when_the_tombstone_fsync_fails(self):
        # CODEX P2. The tombstone durability barrier was added BEFORE the compensation
        # try, so a raising fsync left delete_failed having already renamed the audio to
        # its tombstone while the row still pointed at the original name -- the retained
        # audio unreachable until startup reconciliation ran. Every step that can fail
        # after the rename has to be able to put the name back.
        original = self._audio("fsync-fails.wav")
        segment_id = self._segment(original)
        retained = quarantine_failed(
            self.conn, segment_id, original, self.root,
            vault_root=self.vault, now=BASE,
        )

        def boom(fd):
            raise OSError("simulated directory fsync failure")

        with mock.patch.object(os, "fsync", boom):
            with self.assertRaises(OSError):
                delete_failed(
                    self.conn, segment_id, self.root, vault_root=self.vault
                )

        # the audio is back under its own name, and the row still resolves to it
        self.assertTrue(retained.is_file())
        self.assertEqual(self._row(segment_id)["media_path"], str(retained))
        self.assertEqual(reveal_failed(self.conn, segment_id), retained)

    def test_delete_refuses_failed_row_pointing_outside_quarantine(self):
        outside = self._audio("outside.wav")
        segment_id = self._segment(outside, status="failed")

        with self.assertRaisesRegex(ValueError, "outside"):
            delete_failed(
                self.conn, segment_id, self.root, vault_root=self.vault
            )

        self.assertTrue(outside.is_file())
        self.assertEqual(self._row(segment_id)["media_path"], str(outside))

    def test_process_crash_after_failed_unlink_is_reconciled(self):
        self.conn.close()
        db_path = Path(self.tmp.name) / "state.db"
        self.conn = sqlite3.connect(db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(segments_ddl())
        self.conn.execute(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        original = self._audio("crash.wav")
        segment_id = self._segment(original)
        self.conn.close()

        process = multiprocessing.get_context("spawn").Process(
            target=_exit_after_failed_unlink,
            args=(
                str(db_path),
                segment_id,
                str(original),
                str(self.root),
                str(self.vault),
            ),
        )
        process.start()
        process.join(timeout=10)
        if process.is_alive():
            process.kill()
            process.join()
            self.fail("fault-injection child did not exit")

        self.assertEqual(process.exitcode, 77)
        self.assertFalse(original.exists())
        self.conn = sqlite3.connect(db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        row = self._row(segment_id)
        self.assertEqual(row["status"], "failed")
        retained = Path(row["media_path"])
        self.assertTrue(retained.is_file())
        self.assertEqual(retained.read_bytes(), b"audio")
        self.assertEqual(row["error"], "decoder crashed")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0], 1
        )

        outcome = reconcile_gate_intents(
            self.conn, self.root, vault_root=self.vault
        )

        self.assertEqual(outcome.completed, (segment_id,))
        self.assertEqual(outcome.unresolved, ())
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0], 0
        )
        self.assertEqual(reveal_failed(self.conn, segment_id), retained)


class AbandonedReservationTests(RealStoreTestCase):
    """`.reserved-` copies must be reclaimed when abandoned, and ONLY when abandoned.

    Separating live reservations out of the `.partial-` namespace stopped the scavenger
    deleting a copy mid-transition, but opened the opposite hole: a reservation created
    before its intent committed had nothing to reclaim it, so it accumulated forever --
    the same permanent-orphan class the reservation scheme was introduced to fix, under a
    new name. Both directions are pinned, because reclaiming too eagerly destroys the
    durable evidence a forward roll depends on, which is strictly worse than leaking.
    """

    def setUp(self):
        super().setUp()
        self.app_support = self.root / "appsupport"
        self.vault = self.root / "vault"
        self.media = self.app_support / "media"
        self.media.mkdir(parents=True)
        self.vault.mkdir()
        self.failed_dir = self.app_support / "failed"
        self.failed_dir.mkdir(parents=True)

    def _reservation(self, final_name: str) -> Path:
        path = self.failed_dir / f"{quarantine.RESERVATION_PREFIX}{final_name}"
        path.write_bytes(b"retained audio")
        return path

    def test_a_reservation_with_no_intent_is_reclaimed(self):
        orphan = self._reservation("abandoned.wav")

        reconcile_gate_intents(self.conn, self.app_support, vault_root=self.vault)

        self.assertFalse(orphan.exists(), "abandoned reservation was not reclaimed")

    def test_a_reservation_a_live_intent_references_is_left_alone(self):
        # The load-bearing direction. This reservation IS the durable evidence for a
        # committed intent; deleting it would strand the transition with neither a copy
        # nor an original, which reconcile can only classify as unresolvable.
        source = self.media / "in-flight.wav"
        source.write_bytes(b"retained audio")
        live = self._reservation("in-flight.wav")
        intent = gated_transition.GateTransitionIntent(
            key=f"{gated_transition.GATE_INTENT_PREFIX}1.{'a' * 32}",
            segment_id=1,
            source_path=source,
            gated_path=self.failed_dir / "in-flight.wav",
            size_bytes=live.stat().st_size,
            sha256="0" * 64,
            rms_score=None,
            threshold=None,
            withheld_reason=None,
            quarantined_at=BASE.isoformat(),
            kind=QuarantineKind.FAILED,
            source_status="transcribing",
        )
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)",
            (intent.key, gated_transition._intent_json(intent)),
        )

        reconcile_gate_intents(self.conn, self.app_support, vault_root=self.vault)

        self.assertTrue(
            live.exists(),
            "reclaimed a reservation a committed intent still depends on",
        )


class QuarantineRealStoreTests(RealStoreTestCase):
    """The failed-quarantine lifecycle against the store ``open_db`` produces.

    ``FailedActionsTests`` above inserts segments as ``(status, media_path)`` -- no
    ``source``, no ``session_id``, no ``seq``, no ``started_at``, no ``start_reason``.
    Every one of those is NOT NULL in the shipped schema, and ``source`` and
    ``status`` are CHECK constrained on top, so that insert could not execute against
    a real store at all. The fixture is not a smaller version of production; it is a
    different database. These tests drive the same public API through the migrated
    schema so the ``failed`` and ``captured`` transitions are pinned against the
    constraints the daemon will actually meet.
    """

    def setUp(self):
        super().setUp()
        self.app_support = self.root / "appsupport"
        self.vault = self.root / "vault"
        self.media = self.app_support / "media"
        self.media.mkdir(parents=True)
        self.vault.mkdir()
        self.session_id = self.insert_session()

    def _audio(self, name: str) -> Path:
        path = self.media / name
        path.write_bytes(b"audio")
        return path

    def test_precommit_crash_reservation_is_outside_partial_scavenger_namespace(self):
        class SimulatedCrash(BaseException):
            pass

        original = self._audio("precommit-crash.wav")
        segment_id = self.insert_segment(
            self.session_id, status="transcribing", media_path=str(original)
        )

        with mock.patch(
            "escuchito_core.pipeline.gated_transition._commit_failed_transition",
            side_effect=SimulatedCrash,
        ):
            with self.assertRaises(SimulatedCrash):
                quarantine_failed(
                    self.conn,
                    segment_id,
                    original,
                    self.app_support,
                    vault_root=self.vault,
                    error="decoder crashed",
                    now=BASE,
                )

        failed_files = list((self.app_support / "failed").iterdir())
        self.assertEqual(len(failed_files), 1)
        reservation = failed_files[0]
        self.assertTrue(reservation.name.startswith(".reserved-"))
        self.assertTrue(original.is_file())
        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "transcribing")
        self.assertEqual(row["media_path"], str(original))
        self.assertEqual(self.meta_keys(), set())

        scavenged = scavenge_partial_copies(
            self.app_support, vault_root=self.vault
        )

        self.assertEqual(scavenged, [])
        self.assertEqual(list((self.app_support / "failed").iterdir()), [reservation])

    def test_startup_resolves_delete_tombstones_from_real_store_state(self):
        restore_source = self._audio("restore-after-crash.wav")
        restore_id = self.insert_segment(
            self.session_id, status="transcribing", media_path=str(restore_source)
        )
        restore_path = quarantine_failed(
            self.conn,
            restore_id,
            restore_source,
            self.app_support,
            vault_root=self.vault,
            now=BASE,
        )
        restore_tombstone = restore_path.with_name(
            f".{restore_path.name}.{'a' * 32}.delete"
        )
        restore_path.rename(restore_tombstone)

        delete_source = self._audio("finish-after-crash.wav")
        delete_id = self.insert_segment(
            self.session_id,
            seq=1,
            status="transcribing",
            media_path=str(delete_source),
        )
        delete_path = quarantine_failed(
            self.conn,
            delete_id,
            delete_source,
            self.app_support,
            vault_root=self.vault,
            now=BASE,
        )
        delete_tombstone = delete_path.with_name(
            f".{delete_path.name}.{'b' * 32}.delete"
        )
        delete_path.rename(delete_tombstone)
        self.conn.execute(
            "UPDATE segments SET media_path=NULL WHERE id=?", (delete_id,)
        )

        outcome = reconcile_gate_intents(
            self.conn, self.app_support, vault_root=self.vault
        )

        self.assertEqual(outcome.completed, ())
        self.assertEqual(outcome.rolled_back, ())
        self.assertEqual(outcome.unresolved, ())
        self.assertEqual(reveal_failed(self.conn, restore_id), restore_path)
        self.assertFalse(restore_tombstone.exists())
        self.assertFalse(delete_path.exists())
        self.assertFalse(delete_tombstone.exists())
        self.assertIsNone(self.segment_row(delete_id)["media_path"])

    def test_failed_then_retry_round_trip_satisfies_both_check_constraints(self):
        # quarantine_failed writes status='failed'; retry_failed writes back to
        # 'captured' and clears error. Both values must be admitted by the shipped
        # segments.status CHECK, and the CAS in each must match exactly one row of
        # the real table. The fixture's bare `status TEXT` proves neither.
        original = self._audio("attempt.wav")
        segment_id = self.insert_segment(
            self.session_id, status="transcribing", media_path=str(original)
        )

        retained = quarantine_failed(
            self.conn,
            segment_id,
            original,
            self.app_support,
            vault_root=self.vault,
            error="decoder crashed",
            now=BASE,
        )

        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["media_path"], str(retained))
        self.assertEqual(row["error"], "decoder crashed")
        self.assertFalse(original.exists())
        self.assertEqual(self.meta_keys(), set())  # transition intent cleared

        self.assertEqual(retry_failed(self.conn, segment_id), retained)

        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "captured")
        self.assertIsNone(row["error"])
        self.assertTrue(retained.is_file())  # audio is retained across the retry

    def test_quarantine_of_already_retained_audio_is_idempotent_on_the_real_store(self):
        # Second failure after a retry: the audio already lives in failed/, so the
        # transition must converge on the same retained path rather than making a
        # second copy or tripping the CAS against the real row.
        original = self._audio("flaky.wav")
        segment_id = self.insert_segment(
            self.session_id, status="transcribing", media_path=str(original)
        )
        retained = quarantine_failed(
            self.conn, segment_id, original, self.app_support,
            vault_root=self.vault, error="first", now=BASE,
        )
        retry_failed(self.conn, segment_id)
        self.conn.execute(
            "UPDATE segments SET status='transcribing' WHERE id=?", (segment_id,)
        )

        again = quarantine_failed(
            self.conn, segment_id, retained, self.app_support,
            vault_root=self.vault, error="second", now=BASE,
        )

        self.assertEqual(again, retained)
        self.assertEqual(
            len(list((self.app_support / "failed").iterdir())), 1
        )
        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["media_path"], str(retained))

    def test_quarantine_leaves_a_sibling_session_segment_untouched(self):
        # Nothing in this module ever exercised the failed transition on rows that
        # carry a real session FK. Two sessions, one segment each: failing one must
        # not move the other's row or its audio.
        other_session = self.insert_session(uuid="sess-2")
        failing = self._audio("failing.wav")
        healthy = self._audio("healthy.wav")
        failing_id = self.insert_segment(
            self.session_id, status="transcribing", media_path=str(failing)
        )
        healthy_id = self.insert_segment(
            other_session, status="transcribed", media_path=str(healthy)
        )

        quarantine_failed(
            self.conn, failing_id, failing, self.app_support,
            vault_root=self.vault, error="boom", now=BASE,
        )

        self.assertEqual(self.segment_row(failing_id)["status"], "failed")
        untouched = self.segment_row(healthy_id)
        self.assertEqual(untouched["status"], "transcribed")
        self.assertEqual(untouched["media_path"], str(healthy))
        self.assertIsNone(untouched["error"])
        self.assertTrue(healthy.is_file())


if __name__ == "__main__":
    unittest.main()


class QuarantineVisibilityTests(unittest.TestCase):
    """`escuchito-core quarantine`: see what is withheld, and how long it has been.

    THE PURGE IS DELIBERATELY NOT WIRED, so there is no tick test here. `purge_gated`
    treats every aged file in `gated/` as disposable and applies no name filter, while
    `.reserved-*` and `.partial-*` live in that same directory and some are PROTECTED
    because an in-flight transition needs them. Wiring it would delete the durable copy
    reconcile depends on. `worker.tick` carries the full reasoning and what it needs
    first. This suite covers the half that is safe: showing a human what is there.
    """

    def setUp(self):
        import tempfile, wave
        from escuchito_core.config import Paths
        from escuchito_core.db import open_db

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.vault = root / "vault"
        self.vault.mkdir(parents=True)
        self.paths = Paths(home=root / "home", transcripts_dir=self.vault)
        self.paths.ensure_dirs()
        self.conn = open_db(str(self.paths.store))
        self.media = self.paths.home / "audio"
        self.media.mkdir(parents=True, exist_ok=True)
        self._wave = wave

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _withhold(self, seconds=40, reason="transcript_junk: 6 distinct 4-grams in 40s"):
        """Put one segment's audio in the gated quarantine through the REAL writer."""
        from escuchito_core.pipeline.junk_gate import quarantine_segment

        wav = self.media / f"seg{seconds}.wav"
        with self._wave.open(str(wav), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(b"\x00\x00" * 16000 * seconds)
        stamp = BASE.isoformat()
        self.conn.execute(
            "INSERT INTO sessions (uuid, kind, status, started_at, created_at, updated_at)"
            " VALUES (?,'offline','ended',?,?,?)", (f"s{seconds}", stamp, stamp, stamp))
        sid = int(self.conn.execute(
            "SELECT id FROM sessions ORDER BY id DESC").fetchone()["id"])
        cur = self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at,"
            " duration_s, start_reason, media_path) VALUES (?,0,'omi_offline','captured',"
            "?,?,?,'offline_drain',?)", (sid, stamp, stamp, float(seconds), str(wav)))
        quarantine_segment(
            self.conn, int(cur.lastrowid), wav, self.paths.home,
            vault_root=self.vault, withheld_reason=reason,
        )
        return self._gated_files()[0]

    def _gated_files(self):
        directory = quarantine_dir(self.paths.home, QuarantineKind.GATED,
                                   vault_root=self.vault)
        return [f for f in sorted(directory.glob("*")) if f.is_file()]

    def _age(self, path, days):
        stamp = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
        os.utime(path, (stamp, stamp))

    def _cli(self, argv):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        from escuchito_core import cli, config

        out, err = io.StringIO(), io.StringIO()
        real = config.load
        config.load = lambda *a, **k: self.paths
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli._dispatch("quarantine", argv)
        finally:
            config.load = real
        return code, out.getvalue(), err.getvalue()

    def test_the_listing_names_the_file_its_age_and_WHY_it_was_withheld(self):
        # The file name is a uuid, so without the reason the listing says a recording was
        # withheld and not which one or why. FR-9 records its own thresholds as not yet
        # calibrated, so judging whether the gate was right is the whole use of this.
        held = self._withhold(reason="transcript_junk: 6 distinct 4-grams in 40s")
        self._age(held, 5)
        code, out, _ = self._cli([])
        self.assertEqual(code, 0)
        self.assertIn(held.name, out)
        self.assertIn("5d0h", out)
        self.assertIn("transcript_junk: 6 distinct 4-grams in 40s", out)

    def test_a_failed_file_shows_its_error_not_a_blank(self):
        # The two quarantines record their cause in DIFFERENT columns. Reading
        # withheld_reason for both printed "reason not recorded" on every failed file,
        # which defeats the one thing this command is for.
        failed = quarantine_dir(self.paths.home, QuarantineKind.FAILED,
                                vault_root=self.vault)
        failed.mkdir(parents=True, exist_ok=True)
        audio = failed / "broken.wav"
        audio.write_bytes(b"audio")
        stamp = BASE.isoformat()
        self.conn.execute(
            "INSERT INTO sessions (uuid, kind, status, started_at, created_at, updated_at)"
            " VALUES ('sf','offline','ended',?,?,?)", (stamp, stamp, stamp))
        sid = int(self.conn.execute(
            "SELECT id FROM sessions ORDER BY id DESC").fetchone()["id"])
        self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at,"
            " duration_s, start_reason, media_path, error) VALUES "
            "(?,0,'omi_offline','failed',?,?,40.0,'offline_drain',?,?)",
            (sid, stamp, stamp, str(audio), "RuntimeError('decoder exploded')"))
        _code, out, _ = self._cli([])
        self.assertIn("decoder exploded", out)

    def test_a_delete_tombstone_is_labelled_a_transition_not_a_recording(self):
        # Failed deletion mints `.<original>.<uuid>.delete`, which can survive a crash.
        # Showing it as an ordinary held recording misreports the state.
        from escuchito_core.pipeline.quarantine_recovery import delete_tombstone_name

        self._withhold()
        directory = quarantine_dir(self.paths.home, QuarantineKind.GATED,
                                   vault_root=self.vault)
        tomb = directory / delete_tombstone_name("gone.wav")
        tomb.write_bytes(b"audio")
        _code, out, _ = self._cli([])
        self.assertIn(tomb.name, out)
        self.assertIn("UNRESOLVED TRANSITION", out)

    def test_listing_survives_an_unreadable_store_and_says_so(self):
        # The files on disk are worth listing even when their metadata is not readable,
        # and a command that says it is read-only must not repair the store to look.
        held = self._withhold()
        self.conn.close()
        self.paths.store.write_bytes(b"this is not a sqlite database")
        code, out, _ = self._cli([])
        self.assertEqual(code, 0)
        self.assertIn(held.name, out)
        self.assertIn("could not read reasons", out)

    def test_looking_changes_nothing_about_the_store(self):
        """READ-ONLY MEANS READ-ONLY, and two plausible helpers both broke it.

        `open_db` is connect + MIGRATE, so it upgrades the schema by looking. `connect`
        runs `PRAGMA journal_mode = WAL`, which persists, and creates an empty database
        when the store is absent. Checking `user_version` alone missed both, so this
        asserts the bytes, the journal mode and the sidecars.
        """
        import sqlite3

        self._withhold()
        self.conn.execute("PRAGMA user_version = 1")
        self.conn.commit()
        self.conn.close()
        # Take the store OUT of WAL first. The fixture's open_db already set WAL, so a
        # `connect()` that re-sets it would change nothing and this test would pass while
        # the mutation it exists to catch went through. Mutation-verified from here.
        probe = sqlite3.connect(str(self.paths.store))
        try:
            probe.execute("PRAGMA journal_mode = DELETE")
            mode_before = probe.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            probe.close()
        self.assertEqual(mode_before, "delete")
        before = self.paths.store.read_bytes()

        self._cli([])

        self.assertEqual(self.paths.store.read_bytes(), before)
        probe = sqlite3.connect(str(self.paths.store))
        try:
            self.assertEqual(probe.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(probe.execute("PRAGMA journal_mode").fetchone()[0],
                             mode_before)
        finally:
            probe.close()

    def test_a_path_with_uri_metacharacters_stays_read_only(self):
        # A `?` in the path starts the URI query string, so an interpolated `?mode=ro`
        # stops being a parameter and the connection falls back to read-write-CREATE.
        # ESCUCHITO_HOME takes an arbitrary path, so this is a configuration away.
        import sqlite3
        from escuchito_core.config import Paths

        odd = Path(self.tmp.name) / "home?weird#dir"
        odd.mkdir(parents=True)
        self.paths = Paths(home=odd, transcripts_dir=self.vault)
        self.paths.ensure_dirs()
        self.media = odd / "audio"
        self.media.mkdir(parents=True, exist_ok=True)
        self.conn.close()
        from escuchito_core.db import open_db
        self.conn = open_db(str(self.paths.store))

        held = self._withhold()
        self.conn.execute("PRAGMA user_version = 1")
        self.conn.commit()
        self.conn.close()
        probe = sqlite3.connect(str(self.paths.store))
        try:
            probe.execute("PRAGMA journal_mode = DELETE")
        finally:
            probe.close()
        before = self.paths.store.read_bytes()

        code, out, _ = self._cli([])
        self.assertEqual(code, 0)
        self.assertIn(held.name, out)
        # THE LOAD-BEARING ASSERTION. Under the interpolated form SQLite parses the path
        # only as far as the `?`, so it opens something else entirely, fails, and the
        # graceful branch prints "could not read reasons" -- which leaves the store
        # untouched and would let a bytes-only assertion pass for the wrong reason.
        # Requiring the REASON proves the right file was actually opened.
        self.assertIn("transcript_junk", out)
        self.assertNotIn("could not read reasons", out)
        self.assertEqual(self.paths.store.read_bytes(), before)
        probe = sqlite3.connect(str(self.paths.store))
        try:
            self.assertEqual(probe.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        finally:
            probe.close()

    def test_an_absent_store_is_not_created_by_looking(self):
        held = self._withhold()
        self.conn.close()
        self.paths.store.unlink()
        code, out, _ = self._cli([])
        self.assertEqual(code, 0)
        self.assertIn(held.name, out)              # the files still list
        self.assertIn("could not read reasons", out)
        self.assertFalse(self.paths.store.exists())
        self.assertFalse(self.paths.store.with_suffix(
            self.paths.store.suffix + "-wal").exists())

    def test_the_listing_says_the_retention_is_not_enforced(self):
        # An honest report of the state: retention is 7 days and nothing runs it, so these
        # accumulate. Claiming a countdown that no code performs would be the false
        # promise this session has been removing all day.
        self._withhold()
        _code, out, _ = self._cli([])
        self.assertIn("NOTHING enforces it yet", out)

    def test_an_unresolved_transition_artefact_is_shown_not_hidden(self):
        # `.reserved-*` and `.partial-*` share the directory. An old one means a
        # transition never resolved, which is exactly what a person looking here wants to
        # know, and it is also the reason the purge is not wired.
        self._withhold()
        directory = quarantine_dir(self.paths.home, QuarantineKind.GATED,
                                   vault_root=self.vault)
        stray = directory / ".reserved-orphan.wav"
        stray.write_bytes(b"audio")
        _code, out, _ = self._cli([])
        self.assertIn(".reserved-orphan.wav", out)
        self.assertIn("UNRESOLVED TRANSITION", out)

    def test_the_listing_says_failed_audio_is_on_no_timer(self):
        # The difference between the two quarantines is what a reader most easily assumes
        # wrong, so it is stated rather than implied.
        _code, out, _ = self._cli([])
        self.assertIn("no timer", out)

    def test_the_listing_changes_nothing(self):
        held = self._withhold()
        self._age(held, 9)
        self._cli([])
        self.assertTrue(held.exists())     # read-only, even past retention

    def test_reveal_prints_a_path_to_copy_from(self):
        self._withhold()
        _code, out, _ = self._cli(["--reveal"])
        self.assertIn(str(quarantine_dir(self.paths.home, QuarantineKind.GATED,
                                         vault_root=self.vault)), out)

    def test_an_unknown_option_is_refused(self):
        code, _out, err = self._cli(["--delete-everything"])
        self.assertEqual(code, 2)
        self.assertIn("unknown option", err)

    def test_the_worker_tick_does_not_purge(self):
        """The absence is the assertion, and it is deliberate.

        `purge_gated` deletes every aged file in `gated/` with no name filter, and
        `.reserved-*` / `.partial-*` live in that same directory with some PROTECTED
        because an in-flight transition needs them. This fails if someone wires the purge
        back into the tick without first making eligibility come from authoritative
        segment records. Not purging costs disk; purging wrongly costs a recording.
        """
        from escuchito_core.worker import WorkerCoordinator

        class _Backend:
            name = "fake"
            available = load = lambda self: True
            def transcribe(self, path):
                raise AssertionError("no segment should transcribe here")

        held = self._withhold()
        self._age(held, 400)  # far past any retention
        WorkerCoordinator(self.conn, self.paths, _Backend()).tick()
        self.assertTrue(held.exists())
