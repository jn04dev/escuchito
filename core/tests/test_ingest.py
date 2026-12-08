"""Ingest plane tests (plan task 27).

Stdlib unittest, no third-party deps (pytest is not approved). Determinism model:
  - Time is injected via a hand-advanced FakeClock (no wall-clock reads).
  - The watcher is driven by explicit ``poll_once`` calls, never a real thread or
    sleep, so every stability-gate boundary is exact.
  - "No real filesystem races": files live in a real temp dir, but the test is the
    only writer and it serializes writes between poll cycles, so a "still-copying"
    file is simulated by growing it BETWEEN polls, never concurrently.

Acceptance covered:
  - dedupe: identical content is not re-ingested (same sha, one session)
  - re-transcribe flow: an explicit reingest is a NEW attempt + NEW session
  - originals untouched: source bytes are byte-for-byte unchanged after ingest
  - priority ordering under load: a queued ingest item yields to live and drain
  - stability gate: a growing file is not ingested until its size settles
  - startup reconcile: in-flight rows are re-enqueued
  - production run() loop is deterministic under an injected sleep
"""
import hashlib
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from escuchito_core.db import open_db
from escuchito_core.pipeline.ingest import (
    FsFolderSource,
    Priority,
    PriorityWorkQueue,
    WatchIngest,
    WorkItem,
)

BASE = datetime(2026, 7, 20, 9, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    """A hand-advanced clock, callable so it drops into WatchIngest's ``now`` seam."""

    def __init__(self, start: datetime):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> "FakeClock":
        self.t = self.t + timedelta(seconds=seconds)
        return self


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.watch = root / "watch"
        self.staging = root / "staging"
        self.watch.mkdir()
        self.db_path = str(root / "state.db")
        self.conn = open_db(self.db_path)
        self.clock = FakeClock(BASE)
        self.queue = PriorityWorkQueue()
        self.source = FsFolderSource(self.watch, self.staging)
        self.ing = WatchIngest(
            self.conn, self.queue, self.source, now=self.clock, stable_polls=2
        )

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # helpers -----------------------------------------------------------------

    def _write(self, name: str, data: bytes) -> Path:
        p = self.watch / name
        p.write_bytes(data)
        return p

    def _rows(self):
        return self.conn.execute(
            "SELECT * FROM ingest_files ORDER BY id"
        ).fetchall()

    def _sessions(self, kind: str = "ingest"):
        return self.conn.execute(
            "SELECT * FROM sessions WHERE kind=? ORDER BY id", (kind,)
        ).fetchall()

    def _events(self, kind: str):
        return self.conn.execute(
            "SELECT * FROM events WHERE kind=? ORDER BY id", (kind,)
        ).fetchall()

    def _stabilize(self, name: str):
        """Drive polls until ``name`` (unchanging) ingests. With stable_polls=2 the
        file ingests on the second poll it is seen unchanged."""
        self.ing.poll_once()  # first sighting
        return self.ing.poll_once()  # stable -> ingest


class StabilityGateTests(_Base):
    def test_growing_file_not_ingested_until_size_settles(self):
        # A file that is still being copied grows between polls. It must not ingest.
        self._write("a.wav", b"x" * 100)
        self.assertEqual(self.ing.poll_once(), [])   # first sighting (count=1 @100)
        # still copying: size changed -> this poll re-baselines at 200 (count=1)
        self._write("a.wav", b"x" * 200)
        self.assertEqual(self.ing.poll_once(), [])
        # copy finished: the next poll sees 200 unchanged (count=2) -> ingest
        ingested = self.ing.poll_once()
        self.assertEqual(len(ingested), 1)
        self.assertEqual(len(self._rows()), 1)
        self.assertEqual(self._rows()[0]["status"], "copied")

    def test_stable_file_ingests_and_maps_one_session(self):
        self._write("meeting.m4a", b"audio-bytes")
        ingested = self._stabilize("meeting.m4a")
        self.assertEqual(len(ingested), 1)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        sessions = self._sessions()
        self.assertEqual(len(sessions), 1)                     # one file -> one session
        self.assertEqual(rows[0]["session_id"], sessions[0]["id"])
        self.assertEqual(sessions[0]["kind"], "ingest")
        self.assertEqual(sessions[0]["status"], "ended")       # complete, awaiting ASR
        segs = self.conn.execute(
            "SELECT * FROM segments WHERE session_id=?", (sessions[0]["id"],)
        ).fetchall()
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["source"], "file")
        self.assertEqual(segs[0]["status"], "captured")
        self.assertEqual(segs[0]["start_reason"], "ingest")

    def test_media_format_derived_from_suffix(self):
        # media_format must reflect the real container, not a hardcoded 'wav'.
        self._write("recording.m4a", b"m4a-container-bytes")
        self._stabilize("recording.m4a")
        fmt = self.conn.execute(
            "SELECT media_format FROM segments WHERE source='file'"
        ).fetchone()["media_format"]
        self.assertEqual(fmt, "m4a")

    def test_stable_polls_configurable(self):
        ing = WatchIngest(self.conn, self.queue, self.source, now=self.clock,
                          stable_polls=3)
        self._write("b.wav", b"data")
        self.assertEqual(ing.poll_once(), [])   # count=1
        self.assertEqual(ing.poll_once(), [])   # count=2
        self.assertEqual(len(ing.poll_once()), 1)  # count=3 -> ingest

    def test_stable_polls_floor_is_two(self):
        # N means N sightings; the floor is 2 (a single sighting proves nothing
        # about stability). Both 0 and 1 are rejected.
        for bad in (0, 1):
            with self.assertRaises(ValueError):
                WatchIngest(self.conn, self.queue, self.source, stable_polls=bad)


class DedupeTests(_Base):
    def test_identical_content_not_reingested(self):
        self._write("first.wav", b"same-bytes")
        self._stabilize("first.wav")
        self.assertEqual(len(self._sessions()), 1)

        # A DIFFERENT filename with IDENTICAL content: the sha claim conflicts, so
        # it is a duplicate -- no second row, no second session, one event.
        self._write("second.wav", b"same-bytes")
        self._stabilize("second.wav")
        self.assertEqual(len(self._rows()), 1)          # still one ingest_files row
        self.assertEqual(len(self._sessions()), 1)      # still one session
        self.assertEqual(len(self._events("duplicate_ingest")), 1)

    def test_repoll_of_same_file_does_not_reingest(self):
        self._write("c.wav", b"payload")
        self._stabilize("c.wav")
        # Keep polling the unchanged file: it is resolved, never re-claimed.
        for _ in range(3):
            self.assertEqual(self.ing.poll_once(), [])
        self.assertEqual(len(self._rows()), 1)
        self.assertEqual(len(self._events("duplicate_ingest")), 0)

    def test_distinct_content_gets_distinct_sessions(self):
        self._write("x.wav", b"content-x")
        self._stabilize("x.wav")
        self._write("y.wav", b"content-y")
        self._stabilize("y.wav")
        self.assertEqual(len(self._rows()), 2)
        self.assertEqual(len(self._sessions()), 2)
        shas = {r["sha256"] for r in self._rows()}
        self.assertEqual(len(shas), 2)


class ReTranscribeTests(_Base):
    def test_reingest_is_a_new_attempt_and_new_session(self):
        self._write("talk.wav", b"talk-audio")
        self._stabilize("talk.wav")
        row1 = self._rows()[0]
        self.assertEqual(row1["attempt"], 1)
        session1 = row1["session_id"]

        self.clock.advance(60)
        new_session = self.ing.reingest(int(row1["id"]))
        self.assertIsNotNone(new_session)
        self.assertNotEqual(new_session, session1)     # a fresh session

        rows = self._rows()
        self.assertEqual(len(rows), 2)
        attempts = sorted(r["attempt"] for r in rows)
        self.assertEqual(attempts, [1, 2])             # re-transcribe = new attempt
        self.assertEqual({r["sha256"] for r in rows}, {row1["sha256"]})  # same content
        self.assertEqual(len(self._sessions()), 2)

    def test_reingest_reuses_staged_audio_without_touching_original(self):
        original = self._write("orig.wav", b"immutable-audio")
        before = original.read_bytes()
        self._stabilize("orig.wav")
        row1 = self._rows()[0]

        # Delete the ORIGINAL from the watched folder: re-transcribe must still work
        # off the staged copy (this is why it reuses staging, not the source).
        original.unlink()
        new_session = self.ing.reingest(int(row1["id"]))
        self.assertIsNotNone(new_session)
        # The two attempts point at the SAME staged file.
        media = self.conn.execute(
            "SELECT media_path FROM segments WHERE source='file'"
        ).fetchall()
        self.assertEqual(len({m["media_path"] for m in media}), 1)
        staged = Path(media[0]["media_path"])
        self.assertTrue(staged.exists())
        self.assertEqual(staged.read_bytes(), before)

    def test_reingest_without_staged_audio_emits_needs_file(self):
        self._write("gone.wav", b"bytes")
        self._stabilize("gone.wav")
        row1 = self._rows()[0]
        # Remove the staged copy so re-transcribe cannot proceed.
        staged = self._staged_path()
        Path(staged).unlink()
        result = self.ing.reingest(int(row1["id"]))
        self.assertIsNone(result)
        self.assertEqual(len(self._events("reingest_needs_file")), 1)
        self.assertEqual(len(self._rows()), 1)  # no new attempt

    def _staged_path(self):
        return self.conn.execute(
            "SELECT media_path FROM segments WHERE source='file' LIMIT 1"
        ).fetchone()["media_path"]


class OriginalsUntouchedTests(_Base):
    def test_ingest_never_mutates_the_source_bytes(self):
        payload = bytes(range(256)) * 8  # arbitrary binary content
        original = self._write("raw.bin", payload)
        self._stabilize("raw.bin")
        # Source is byte-for-byte unchanged, still present, same size/mtime-ish.
        self.assertTrue(original.exists())
        self.assertEqual(original.read_bytes(), payload)
        # A staged COPY exists and matches the original bytes.
        staged = self.conn.execute(
            "SELECT media_path FROM segments WHERE source='file' LIMIT 1"
        ).fetchone()["media_path"]
        self.assertNotEqual(str(original), staged)
        self.assertEqual(Path(staged).read_bytes(), payload)

    def test_dragdrop_path_also_leaves_original_untouched(self):
        payload = b"dragged-in-bytes"
        original = self._write("drop.wav", payload)
        row_id = self.ing.ingest_path("drop.wav", source_kind="dragdrop")
        self.assertIsNotNone(row_id)
        self.assertEqual(original.read_bytes(), payload)
        self.assertEqual(self._rows()[0]["source_kind"], "dragdrop")


class PriorityOrderingTests(_Base):
    def test_queued_ingest_yields_to_live_and_drain(self):
        # An ingest item is queued FIRST...
        self._write("bg.wav", b"background-audio")
        self._stabilize("bg.wav")
        self.assertEqual(len(self.queue), 1)
        self.assertEqual(self.queue.snapshot_kinds(), ["ingest"])

        # ...then live capture and drain work arrive under load.
        self.queue.put("drain", Priority.DRAIN, {"seg": 1})
        self.queue.put("live", Priority.LIVE, {"seg": 2})

        # Strict priority: the queued ingest yields to BOTH live and drain.
        order = [self.queue.get_nowait().kind for _ in range(3)]
        self.assertEqual(order, ["live", "drain", "ingest"])
        self.assertIsNone(self.queue.get_nowait())

    def test_fifo_within_a_priority(self):
        self.queue.put("live", Priority.LIVE, {"n": 1})
        self.queue.put("live", Priority.LIVE, {"n": 2})
        self.queue.put("live", Priority.LIVE, {"n": 3})
        got = [self.queue.get_nowait().payload["n"] for _ in range(3)]
        self.assertEqual(got, [1, 2, 3])

    def test_interleaved_puts_still_drain_by_priority(self):
        self.queue.put("ingest", Priority.INGEST, {"n": "i1"})
        self.queue.put("live", Priority.LIVE, {"n": "l1"})
        self.queue.put("ingest", Priority.INGEST, {"n": "i2"})
        self.queue.put("drain", Priority.DRAIN, {"n": "d1"})
        self.queue.put("live", Priority.LIVE, {"n": "l2"})
        order = [self.queue.get_nowait().payload["n"] for _ in range(5)]
        # live (FIFO), then drain, then ingest (FIFO)
        self.assertEqual(order, ["l1", "l2", "d1", "i1", "i2"])

    def test_snapshot_does_not_consume(self):
        self.queue.put("ingest", Priority.INGEST, {})
        self.queue.put("live", Priority.LIVE, {})
        self.assertEqual(self.queue.snapshot_kinds(), ["live", "ingest"])
        self.assertEqual(len(self.queue), 2)  # snapshot left the queue intact


class ReconcileTests(_Base):
    def test_reconcile_reenqueues_inflight_rows(self):
        # Two files ingested (rows go to 'copied'), one manually forced to 'queued'
        # (claimed but crashed before staging).
        self._write("m1.wav", b"one")
        self._stabilize("m1.wav")
        self._write("m2.wav", b"two")
        self._stabilize("m2.wav")
        self.conn.execute("UPDATE ingest_files SET status='queued' WHERE id=1")

        # Fresh plane (new run): drain the queue, then reconcile.
        while self.queue.get_nowait() is not None:
            pass
        fresh = WatchIngest(self.conn, self.queue, self.source, now=self.clock)
        reenq = fresh.reconcile()
        self.assertEqual(set(reenq), {1, 2})            # both in-flight rows
        self.assertEqual(len(self.queue), 2)

        # A subsequent poll must NOT create new ROWS or sessions for the already-
        # recorded files (non-lossy). Because reconcile no longer marks seeded
        # tracks resolved (the data-loss fix), poll re-hashes each unchanged known
        # file and dedupes it via UNIQUE(sha256, attempt): exactly one harmless
        # duplicate_ingest per file, and zero new rows.
        fresh.poll_once()
        fresh.poll_once()
        self.assertEqual(len(self._rows()), 2)              # no new rows: non-lossy
        self.assertEqual(len(self._sessions()), 2)          # no new sessions
        self.assertEqual(len(self._events("duplicate_ingest")), 2)  # harmless dedupe

    def test_reconcile_leaves_processed_rows_alone(self):
        self._write("done.wav", b"finished")
        self._stabilize("done.wav")
        self.conn.execute("UPDATE ingest_files SET status='processed' WHERE id=1")
        while self.queue.get_nowait() is not None:
            pass
        fresh = WatchIngest(self.conn, self.queue, self.source, now=self.clock)
        self.assertEqual(fresh.reconcile(), [])         # nothing in flight
        self.assertEqual(len(self.queue), 0)

    def test_reused_filename_with_new_content_is_ingested_after_restart(self):
        # DATA-LOSS regression: a file is ingested, then (app down) REPLACED by
        # different content under the SAME name. On restart, reconcile must NOT
        # seed it resolved at the new size; the new content must be ingested, not
        # silently dropped.
        self._write("reuse.wav", b"original-content")
        self._stabilize("reuse.wav")
        first = self._rows()[0]
        while self.queue.get_nowait() is not None:
            pass
        # Simulate the down window: same name, DIFFERENT content (and size).
        self._write("reuse.wav", b"a-completely-different-recording-here")
        fresh = WatchIngest(self.conn, self.queue, self.source, now=self.clock)
        fresh.reconcile()
        fresh.poll_once()   # re-hashes the reused name -> new sha -> new claim
        rows = self._rows()
        self.assertEqual(len(rows), 2)                          # new content ingested
        self.assertEqual(len({r["sha256"] for r in rows}), 2)  # two distinct contents
        self.assertEqual(len(self._sessions()), 2)             # a fresh session for it
        self.assertNotEqual(first["sha256"], rows[1]["sha256"])

    def test_reenqueued_work_item_carries_staged_path(self):
        # A reconciled (completable) work item must carry the SAME payload keys as
        # the happy-path producer, including staged_path.
        self._write("wi.wav", b"work-item-bytes")
        self._stabilize("wi.wav")
        while self.queue.get_nowait() is not None:
            pass
        self.conn.execute("UPDATE ingest_files SET status='copied' WHERE id=1")
        fresh = WatchIngest(self.conn, self.queue, self.source, now=self.clock)
        fresh.reconcile()
        item = self.queue.get_nowait()
        self.assertIsNotNone(item)
        self.assertEqual(item.kind, "ingest")
        self.assertIn("staged_path", item.payload)             # work-item contract
        self.assertTrue(Path(item.payload["staged_path"]).exists())
        self.assertEqual(item.payload["ingest_file_id"], 1)
        self.assertIsNotNone(item.payload["session_id"])

    def test_queued_orphan_with_original_present_is_repaired(self):
        # Crash AFTER the claim INSERT but BEFORE the copy UPDATE: a queued row with
        # NULL session and no staged file. With the original still on disk, reconcile
        # must REPAIR it (re-stage + session), not re-enqueue an uncompletable orphan.
        self._write("crash.wav", b"crash-audio")
        self._stabilize("crash.wav")
        row = self._rows()[0]
        staged = self.conn.execute(
            "SELECT media_path FROM segments WHERE session_id=? AND source='file'",
            (row["session_id"],)).fetchone()["media_path"]
        Path(staged).unlink()                                  # no staged file
        self.conn.execute(
            "UPDATE ingest_files SET status='queued', session_id=NULL WHERE id=?",
            (row["id"],))
        while self.queue.get_nowait() is not None:
            pass
        fresh = WatchIngest(self.conn, self.queue, self.source, now=self.clock)
        reenq = fresh.reconcile()
        self.assertEqual(reenq, [row["id"]])                   # repaired -> completable
        repaired = self._rows()[0]
        self.assertEqual(repaired["status"], "copied")         # no longer a queued orphan
        self.assertIsNotNone(repaired["session_id"])           # given a session
        item = self.queue.get_nowait()
        self.assertIn("staged_path", item.payload)
        self.assertTrue(Path(item.payload["staged_path"]).exists())  # re-staged

    def test_queued_orphan_with_original_gone_is_errored_not_reenqueued(self):
        # Same crash-at-queued state, but the original is ALSO gone: the staged bytes
        # cannot be reconstructed, so reconcile marks the row 'error' and never
        # re-enqueues it as an uncompletable orphan.
        self._write("lost.wav", b"lost-audio")
        self._stabilize("lost.wav")
        row = self._rows()[0]
        staged = self.conn.execute(
            "SELECT media_path FROM segments WHERE session_id=? AND source='file'",
            (row["session_id"],)).fetchone()["media_path"]
        Path(staged).unlink()                                  # staged file lost
        (self.watch / "lost.wav").unlink()                     # original gone too
        self.conn.execute(
            "UPDATE ingest_files SET status='queued', session_id=NULL WHERE id=?",
            (row["id"],))
        while self.queue.get_nowait() is not None:
            pass
        fresh = WatchIngest(self.conn, self.queue, self.source, now=self.clock)
        reenq = fresh.reconcile()
        self.assertEqual(reenq, [])                             # not re-enqueued
        self.assertEqual(len(self.queue), 0)                   # no uncompletable orphan
        self.assertEqual(self._rows()[0]["status"], "error")
        self.assertEqual(len(self._events("ingest_repair_errored")), 1)

    def test_crash_after_copy_before_session_completes_from_staged_copy(self):
        # DATA-LOSS regression (Fix 2). A crash immediately after the staging copy but
        # before session creation leaves a 'queued' row with session_id=NULL and a
        # durable, deterministically-named staged file. If the ORIGINAL has since
        # disappeared, reconcile must complete the row FROM the staged copy (create
        # session + segment + link), NOT strand it as 'error'.
        self._write("crashcopy.wav", b"the-only-durable-audio")
        self._stabilize("crashcopy.wav")
        row = self._rows()[0]
        staged = self.conn.execute(
            "SELECT media_path FROM segments WHERE session_id=? AND source='file'",
            (row["session_id"],)).fetchone()["media_path"]
        self.assertTrue(Path(staged).exists())                 # the staged copy is present
        # Simulate the crash window: queued row, session NULL, staged file KEPT.
        self.conn.execute(
            "UPDATE ingest_files SET status='queued', session_id=NULL WHERE id=?",
            (row["id"],))
        # ...and the original is gone (only the staged copy survives).
        (self.watch / "crashcopy.wav").unlink()
        while self.queue.get_nowait() is not None:
            pass

        fresh = WatchIngest(self.conn, self.queue, self.source, now=self.clock)
        reenq = fresh.reconcile()
        self.assertEqual(reenq, [row["id"]])                   # completed, not stranded
        repaired = self._rows()[0]
        self.assertEqual(repaired["status"], "copied")         # no longer a queued orphan
        self.assertIsNotNone(repaired["session_id"])           # given a session
        self.assertEqual(len(self._events("ingest_repair_errored")), 0)  # NOT errored
        # The completed row maps to a real session + captured file segment pointing
        # at the surviving staged copy.
        seg = self.conn.execute(
            "SELECT * FROM segments WHERE session_id=? AND source='file'",
            (repaired["session_id"],)).fetchone()
        self.assertEqual(seg["status"], "captured")
        self.assertEqual(seg["media_path"], staged)
        self.assertTrue(Path(staged).exists())
        item = self.queue.get_nowait()
        self.assertIsNotNone(item)
        self.assertEqual(item.payload["staged_path"], staged)
        self.assertTrue(Path(item.payload["staged_path"]).exists())

    def test_reconcile_then_new_file_still_ingests(self):
        self._write("old.wav", b"old")
        self._stabilize("old.wav")
        while self.queue.get_nowait() is not None:
            pass
        fresh = WatchIngest(self.conn, self.queue, self.source, now=self.clock)
        fresh.reconcile()
        # A brand-new file that appeared while down is not seeded -> it ingests.
        self._write("new.wav", b"new")
        fresh.poll_once()
        fresh.poll_once()
        self.assertEqual(len(self._rows()), 2)


class RunLoopTests(_Base):
    def test_run_is_deterministic_under_injected_sleep(self):
        # Drive the production loop with a fake sleep that stops after 3 ticks, so
        # there is no real time and no real thread scheduling in the test.
        self._write("loop.wav", b"loop-bytes")
        stop = __import__("threading").Event()
        ticks = {"n": 0}

        def fake_sleep(_interval):
            ticks["n"] += 1
            if ticks["n"] >= 3:
                stop.set()

        self.ing.run(stop, interval_s=0.0, sleep=fake_sleep)
        # reconcile + 3 poll cycles ran; the stable file ingested exactly once.
        self.assertEqual(ticks["n"], 3)
        self.assertEqual(len(self._rows()), 1)


class _RaceSource(FsFolderSource):
    """FsFolderSource that atomically replaces a target file IN PLACE with same-size,
    different content exactly once, right after the first temp copy. This simulates a
    producer rewriting the file inside the copy window - the exact race Fix 1 must
    survive without ever producing a row whose sha256 names bytes that were never
    staged."""

    def __init__(self, *a, race_name: str, race_bytes: bytes, **kw):
        super().__init__(*a, **kw)
        self._race_name = race_name
        self._race_bytes = race_bytes
        self._fired = False

    def copy_to_temp(self, name: str):
        temp = super().copy_to_temp(name)
        if name == self._race_name and not self._fired and temp is not None:
            self._fired = True
            # Same-size, different-content, in-place rewrite of the source AFTER the
            # snapshot was taken. Bump mtime explicitly so the change is detectable
            # regardless of filesystem timestamp granularity.
            p = self.watch_dir / name
            p.write_bytes(self._race_bytes)
            st = p.stat()
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        return temp


class HashClaimIntegrityTests(_Base):
    def test_row_sha_always_matches_staged_bytes_under_copy_race(self):
        # Fix 1 core invariant: whatever the producer does mid-copy, the row's
        # sha256 is ALWAYS the sha256 of the bytes actually staged - never a claim
        # of hash A over staged bytes B.
        A = b"A" * 4096
        B = b"B" * 4096  # SAME size, DIFFERENT content
        self.assertEqual(len(A), len(B))
        self._write("race.wav", A)
        src = _RaceSource(self.watch, self.staging, race_name="race.wav", race_bytes=B)
        ing = WatchIngest(self.conn, self.queue, src, now=self.clock, stable_polls=2)

        row_id = ing.ingest_path("race.wav", source_kind="dragdrop")
        self.assertIsNotNone(row_id)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        staged = self.conn.execute(
            "SELECT media_path FROM segments WHERE source='file' ORDER BY id DESC LIMIT 1"
        ).fetchone()["media_path"]
        staged_bytes = Path(staged).read_bytes()
        # The claimed hash names EXACTLY the staged bytes (no mismatch).
        self.assertEqual(rows[0]["sha256"], hashlib.sha256(staged_bytes).hexdigest())
        self.assertIn(staged_bytes, (A, B))
        # size_bytes reflects the staged snapshot, not a stale stat.
        self.assertEqual(rows[0]["size_bytes"], len(staged_bytes))

        # The content that did NOT get staged is genuine future content: it must be
        # ingestable, NOT dedup-suppressed by a stale claim of a hash never staged.
        other = B if staged_bytes == A else A
        (self.watch / "later.wav").write_bytes(other)
        src2 = FsFolderSource(self.watch, self.staging)
        ing2 = WatchIngest(self.conn, self.queue, src2, now=self.clock, stable_polls=2)
        ing2.poll_once()
        ing2.poll_once()
        rows2 = self._rows()
        self.assertEqual(len(rows2), 2)                        # the other content ingested
        self.assertEqual(len({r["sha256"] for r in rows2}), 2)  # two distinct claims
        later_sha = hashlib.sha256(other).hexdigest()
        self.assertIn(later_sha, {r["sha256"] for r in rows2})

    def test_same_size_inplace_change_is_reingested_not_suppressed(self):
        # Fix 1 part 2: a resolved name whose content is replaced in place with
        # DIFFERENT bytes of the SAME size must be re-ingested. Under the old
        # size-only resolved gate this change was invisible and the new recording was
        # silently dropped; tracking inode + mtime catches it.
        self._write("clip.wav", b"0123456789")  # 10 bytes
        self._stabilize("clip.wav")
        self.assertEqual(len(self._rows()), 1)
        first_sha = self._rows()[0]["sha256"]

        p = self.watch / "clip.wav"
        p.write_bytes(b"9876543210")             # 10 bytes, different content
        st = p.stat()
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

        self.ing.poll_once()   # resolved track detects the change -> re-baseline
        self.ing.poll_once()   # stable -> ingest the new content
        rows = self._rows()
        self.assertEqual(len(rows), 2)                         # NOT suppressed
        self.assertEqual(len({r["sha256"] for r in rows}), 2)
        self.assertNotEqual(first_sha, rows[1]["sha256"])


class WorkItemTests(unittest.TestCase):
    def test_priority_is_ordered_live_first(self):
        self.assertLess(Priority.LIVE, Priority.DRAIN)
        self.assertLess(Priority.DRAIN, Priority.INGEST)

    def test_workitem_carries_payload(self):
        item = WorkItem(kind="ingest", priority=Priority.INGEST,
                        payload={"k": "v"}, seq=7)
        self.assertEqual(item.payload["k"], "v")
        self.assertEqual(item.seq, 7)


if __name__ == "__main__":
    unittest.main()
