"""FR-57 presence-window classification for drained Omi files."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

from escuchito_core.asr.backend import ASRBackend
from escuchito_core.capture.rtc_evidence import rtc_evidence_key
from escuchito_core.config import Paths
from escuchito_core.pipeline.ambient_classify import (
    STANDBY_AMBIENT,
    classify_segment,
)
from escuchito_core.worker import WorkerCoordinator
from tests._realstore import BASE, RealStoreTestCase


class _UnusedBackend(ASRBackend):
    name = "unused"

    def load(self):
        raise AssertionError("ambient audio must not reach ASR")

    def transcribe(self, wav_path):
        raise AssertionError("ambient audio must not reach ASR")


class AmbientClassifyTests(RealStoreTestCase):
    def setUp(self):
        super().setUp()
        self.app_support = self.root / "home"
        self.vault = self.root / "vault"
        self.media = self.app_support / "media"
        self.media.mkdir(parents=True)
        self.vault.mkdir()

    def _event(self, at: datetime, old: str, new: str) -> None:
        self.conn.execute(
            "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
            (
                "presence_changed",
                json.dumps({"from": old, "to": new}),
                at.isoformat(),
            ),
        )

    def _rtc(self, *, delta: int | None, device_rtc: int, valid="1") -> None:
        """Freeze RTC evidence against every offline session already inserted.

        FR-57 no longer reads the live ``standby.*`` rows: the delta is bound to the
        drain that pulled each file, because a delta from a LATER connect can belong to
        a different clock epoch entirely (the CV1 rewinds its clock on every reboot) and
        a wrong answer quarantines a real recording into a 7-day auto-purge. This
        fixture mirrors what `publish_file` writes at publication.
        """
        if valid != "1" or delta is None:
            return  # no trustworthy observation was frozen for these files
        rows = self.conn.execute("SELECT uuid FROM sessions").fetchall()
        assert rows, (
            "no sessions exist yet, so this would freeze evidence for nothing and every "
            "later assertion would pass for the wrong reason -- build the segment first"
        )
        def _payload(uuid: str) -> str:
            # The device_id must match the one the classifier derives from the uuid: it
            # is CHECKED now, and evidence from another device describes another clock.
            body, _, _ts = str(uuid).rpartition("-")
            return json.dumps(
                {
                    "device_id": body[len("offline-"):],
                    "delta_s": int(delta),
                    "device_rtc": int(device_rtc),
                },
                sort_keys=True,
                separators=(",", ":"),
            )

        self.conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [(rtc_evidence_key(str(r["uuid"])), _payload(r["uuid"])) for r in rows],
        )

    def _segment(
        self,
        corrected_start: datetime,
        duration_s: float,
        *,
        delta: int = 0,
        n: int = 1,
    ) -> tuple[int, Path]:
        file_ts = int(corrected_start.timestamp()) - delta
        session_id = self.insert_session(
            n=n,
            uuid=f"offline-device{n}-{file_ts}",
            started_at=datetime.fromtimestamp(
                file_ts, tz=timezone.utc
            ).isoformat(),
        )
        container = self.media / f"{n}.omiopus"
        container.write_bytes(f"container-{n}".encode())
        segment_id = self.insert_segment(
            session_id,
            started_at=datetime.fromtimestamp(
                file_ts, tz=timezone.utc
            ).isoformat(),
            ended_at=datetime.fromtimestamp(
                file_ts + duration_s, tz=timezone.utc
            ).isoformat(),
            duration_s=duration_s,
            media_path=str(container),
            media_format="omiopus",
        )
        return segment_id, container

    def _presence_window(self) -> None:
        self._event(BASE + timedelta(seconds=10), "connecting", "standby")
        self._event(BASE + timedelta(seconds=20), "standby", "out_of_range")

    def test_presence_matrix_is_conservative(self):
        self._presence_window()
        cases = (
            ("entirely_inside", 12, 5, True),
            ("overlaps_out_of_range", 7, 5, False),
            ("straddles_boundary", 18, 5, False),
        )
        for n, (name, start_s, duration_s, ambient) in enumerate(cases, 1):
            with self.subTest(name=name):
                segment_id, container = self._segment(
                    BASE + timedelta(seconds=start_s), duration_s, n=n
                )
                self._rtc(
                    delta=0,
                    device_rtc=int((BASE + timedelta(minutes=1)).timestamp()),
                )
                result = classify_segment(
                    self.conn,
                    segment_id,
                    self.app_support,
                    vault_root=self.vault,
                    now=BASE + timedelta(minutes=2),
                )
                row = self.segment_row(segment_id)
                self.assertEqual(result.quarantined, ambient)
                self.assertEqual(row["status"], "gated" if ambient else "captured")
                if ambient:
                    self.assertEqual(result.reason, STANDBY_AMBIENT)
                    self.assertEqual(row["error"], STANDBY_AMBIENT)
                    retained = Path(row["media_path"])
                    self.assertEqual(retained.parent.name, "gated")
                    self.assertEqual(retained.read_bytes(), b"container-1")
                    self.assertFalse(container.exists())
                else:
                    self.assertTrue(container.is_file())

    def test_a_later_connect_cannot_reclassify_an_already_drained_file(self):
        """I-1 / gate 2. The delta must belong to the file's own clock epoch.

        The evidence used to be read live at classification time, so whichever connect
        happened most recently supplied the delta -- and the CV1 rewinds its clock to the
        last sync on EVERY reboot, so a later connect's delta can describe a completely
        different epoch. The same file then classifies differently depending on when the
        worker reached it, and an ambient verdict quarantines the recording into a 7-day
        auto-purge. That is a silent deletion of a real conversation, not a cosmetic bug.
        """
        self._presence_window()
        segment_id, container = self._segment(BASE + timedelta(seconds=12), 5)
        self._rtc(
            delta=0, device_rtc=int((BASE + timedelta(minutes=1)).timestamp())
        )

        # A LATER connect reports a wildly different clock, as a reboot would. Under the
        # old live-meta read this rewrote the answer for every already-drained file.
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('standby.rtc_delta_s','45141') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('standby.device_rtc','1') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )

        result = classify_segment(
            self.conn,
            segment_id,
            self.app_support,
            vault_root=self.vault,
            now=BASE + timedelta(minutes=2),
        )

        # The file's own frozen evidence still governs: contained, so still ambient.
        self.assertTrue(result.quarantined)
        self.assertEqual(result.reason, STANDBY_AMBIENT)

    def test_evidence_from_another_device_is_refused(self):
        """Codex reproduced this: the stored device_id was written and never read.

        Evidence recorded for a different device describes a different clock entirely --
        on a fleet, two devices' epochs have no relationship at all. Accepting it
        produced a standby_ambient verdict on another device's recording. The test
        fixture used to write mismatching ids as a matter of course, so the suite
        entrenched the defect rather than catching it.
        """
        self._presence_window()
        segment_id, container = self._segment(BASE + timedelta(seconds=12), 5)
        session_uuid = self.conn.execute(
            "SELECT uuid FROM sessions"
        ).fetchone()["uuid"]
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)",
            (
                rtc_evidence_key(str(session_uuid)),
                json.dumps(
                    {
                        "device_id": "a-different-device",
                        "delta_s": 0,
                        "device_rtc": int((BASE + timedelta(minutes=1)).timestamp()),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            ),
        )

        result = classify_segment(
            self.conn,
            segment_id,
            self.app_support,
            vault_root=self.vault,
            now=BASE + timedelta(minutes=2),
        )

        self.assertFalse(result.quarantined)
        self.assertEqual(self.segment_row(segment_id)["status"], "captured")
        self.assertTrue(container.is_file())

    def test_corrupt_evidence_reads_as_absent_rather_than_raising(self):
        """Valid JSON is not necessarily an object.

        A stored `[]` used to raise AttributeError on `.get()`, which propagates out of
        preparation and marks the segment failed -- turning the conservative
        "unclassifiable means publish" outcome into a lost segment.
        """
        self._presence_window()
        segment_id, container = self._segment(BASE + timedelta(seconds=12), 5)
        session_uuid = self.conn.execute(
            "SELECT uuid FROM sessions"
        ).fetchone()["uuid"]
        for payload in ("[]", '"a string"', "null", "17", "{"):
            with self.subTest(payload=payload):
                self.conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (rtc_evidence_key(str(session_uuid)), payload),
                )

                result = classify_segment(
                    self.conn,
                    segment_id,
                    self.app_support,
                    vault_root=self.vault,
                    now=BASE + timedelta(minutes=2),
                )

                self.assertFalse(result.quarantined)
                self.assertTrue(container.is_file())

    def test_a_file_with_no_frozen_evidence_is_treated_as_away_capture(self):
        """Unclassifiable must mean PUBLISH, never quarantine.

        FR-57's stated bias: never silently drop possibly-intended audio. A file drained
        before this evidence existed, or drained while the device RTC was unset, has no
        delta anyone can trust -- so it flows through as ordinary away-capture rather
        than being guessed at.
        """
        self._presence_window()
        segment_id, container = self._segment(BASE + timedelta(seconds=12), 5)
        # Deliberately NO _rtc() call: nothing was frozen for this file.

        result = classify_segment(
            self.conn,
            segment_id,
            self.app_support,
            vault_root=self.vault,
            now=BASE + timedelta(minutes=2),
        )

        self.assertFalse(result.quarantined)
        self.assertEqual(self.segment_row(segment_id)["status"], "captured")
        self.assertTrue(container.is_file())

    def test_only_offline_segments_are_ever_ambient_classified(self):
        """FR-57 applies to away-capture drain ONLY: never live, never ingest.

        Found by mutation sweep, not by the review: deleting this guard left the whole
        suite green. The worker only calls the classifier for offline segments now, so
        nothing exercised the module's OWN contract -- and a live mic segment
        misclassified as ambient would be quarantined instead of transcribed, silently
        losing a conversation the user deliberately recorded.
        """
        self._presence_window()

        for n, source in enumerate(("mic", "file"), start=1):
            with self.subTest(source=source):
                # Same containment that WOULD quarantine an offline segment.
                corrected_start = BASE + timedelta(seconds=12)
                file_ts = int(corrected_start.timestamp())
                session_id = self.insert_session(
                    n=n,
                    kind="live" if source == "mic" else "ingest",
                    uuid=f"offline-device{n}-{file_ts}",
                )
                media = self.media / f"live-{n}.wav"
                media.write_bytes(b"deliberately recorded audio")
                segment_id = self.insert_segment(
                    session_id,
                    source=source,
                    start_reason="user_start" if source == "mic" else "ingest",
                    started_at=corrected_start.isoformat(),
                    ended_at=(corrected_start + timedelta(seconds=5)).isoformat(),
                    duration_s=5.0,
                    media_path=str(media),
                    media_format="wav",
                )

                # Freeze evidence AFTER the session exists, so the classifier really
                # reaches its source guard instead of declining for want of a delta.
                self._rtc(
                    delta=0,
                    device_rtc=int((BASE + timedelta(minutes=1)).timestamp()),
                )

                result = classify_segment(
                    self.conn,
                    segment_id,
                    self.app_support,
                    vault_root=self.vault,
                    now=BASE + timedelta(minutes=2),
                )

                self.assertFalse(result.quarantined)
                self.assertIsNone(result.reason)
                self.assertEqual(self.segment_row(segment_id)["status"], "captured")
                self.assertTrue(media.is_file())

    def test_no_presence_data_publishes_as_away_capture(self):
        segment_id, container = self._segment(BASE + timedelta(seconds=12), 5)
        self._rtc(
            delta=0,
            device_rtc=int((BASE + timedelta(minutes=1)).timestamp()),
        )
        result = classify_segment(
            self.conn,
            segment_id,
            self.app_support,
            vault_root=self.vault,
        )
        self.assertFalse(result.quarantined)
        self.assertTrue(container.is_file())

    def test_absent_or_invalid_rtc_delta_publishes_as_away_capture(self):
        self._presence_window()
        for n, (name, delta, valid) in enumerate(
            (("absent", None, "1"), ("invalid", 0, "0")), 1
        ):
            with self.subTest(name=name):
                segment_id, container = self._segment(
                    BASE + timedelta(seconds=12), 5, n=n
                )
                self._rtc(
                    delta=delta,
                    valid=valid,
                    device_rtc=int((BASE + timedelta(minutes=1)).timestamp()),
                )
                result = classify_segment(
                    self.conn,
                    segment_id,
                    self.app_support,
                    vault_root=self.vault,
                )
                self.assertFalse(result.quarantined)
                self.assertTrue(container.is_file())

    def test_observed_twelve_hour_skew_is_corrected_before_overlap(self):
        delta = 12 * 60 * 60
        self._presence_window()
        segment_id, _ = self._segment(
            BASE + timedelta(seconds=12), 5, delta=delta
        )
        self._rtc(
            delta=delta,
            device_rtc=int((BASE + timedelta(minutes=1)).timestamp()) - delta,
        )
        result = classify_segment(
            self.conn,
            segment_id,
            self.app_support,
            vault_root=self.vault,
        )
        self.assertTrue(result.quarantined)
        self.assertEqual(result.corrected_start, BASE + timedelta(seconds=12))

    def test_reboot_rewound_clock_is_never_quarantined(self):
        self._presence_window()
        segment_id, container = self._segment(BASE + timedelta(seconds=12), 5)
        self._rtc(
            delta=0,
            device_rtc=int((BASE + timedelta(seconds=11)).timestamp()),
        )
        result = classify_segment(
            self.conn,
            segment_id,
            self.app_support,
            vault_root=self.vault,
        )
        self.assertFalse(result.quarantined)
        self.assertTrue(container.is_file())

    def test_the_worker_classifying_an_ambient_segment_leaks_nothing(self):
        """The ambient path THROUGH the worker, which nothing previously exercised.

        Its sibling below calls classify_segment before the tick, so by the time
        claim_next runs the row is already gated and is never selected -- the worker's
        own FR-57 path went untested, and that is how the leak shipped. Here the WORKER
        does the classification.

        The defect: _prepare_claim called the FR-9 gate unconditionally after FR-57, so
        a quarantined row (no longer 'captured') made junk_gate raise on its own status
        guard, and the raise escaped before the staging WAV was returned to an owner.
        Nothing sweeps staging/, so a ~57 MB decoded WAV leaked per ambient container on
        the majority path for a worn device.
        """
        self._presence_window()
        segment_id, container = self._segment(BASE + timedelta(seconds=12), 5)
        self._rtc(delta=0, device_rtc=int((BASE + timedelta(minutes=1)).timestamp()))
        paths = Paths(home=self.app_support, transcripts_dir=self.vault)
        paths.staging_dir.mkdir(parents=True, exist_ok=True)

        def decode(path):
            return b"\x10\x00" * 16_000, SimpleNamespace(duration_s=5.0)

        with mock.patch(
            "escuchito_core.pipeline.offline_media.decode_container",
            side_effect=decode,
        ):
            with self.assertNoLogs("escuchito_core.pipeline.transcribe", level="WARNING"):
                result = WorkerCoordinator(self.conn, paths, _UnusedBackend()).tick()

        self.assertEqual(result.transcribed, [])
        self.assertEqual(result.published, [])
        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "gated")
        self.assertEqual(row["error"], STANDBY_AMBIENT)
        self.assertEqual(
            sorted(p.name for p in paths.staging_dir.iterdir()),
            [],
            "the decoded WAV must not be left behind when FR-57 quarantines",
        )

    def test_preparation_that_raises_releases_the_staging_wav(self):
        """The `except BaseException: staged.delete()` exit, which had NO test.

        Reviewer: stubbing that handler out left all 801 tests green. The sibling leak
        test cannot cover it -- the FR-57 guard added in the same commit means
        gate_segment is no longer called on a quarantined row, so the raise it was
        written for no longer happens there. This uses a failure the guard cannot
        prevent: classify_segment itself raising, which is reachable in production when
        copy_audio hits a full disk or a missing container.
        """
        self._presence_window()
        segment_id, container = self._segment(BASE + timedelta(seconds=12), 5)
        self._rtc(delta=0, device_rtc=int((BASE + timedelta(minutes=1)).timestamp()))
        paths = Paths(home=self.app_support, transcripts_dir=self.vault)
        paths.staging_dir.mkdir(parents=True, exist_ok=True)

        def decode(path):
            return b"\x10\x00" * 16_000, SimpleNamespace(duration_s=5.0)

        with (
            mock.patch(
                "escuchito_core.pipeline.offline_media.decode_container",
                side_effect=decode,
            ),
            mock.patch(
                "escuchito_core.worker.classify_segment",
                side_effect=OSError("no space left on device"),
            ),
        ):
            WorkerCoordinator(self.conn, paths, _UnusedBackend()).tick()

        self.assertEqual(
            sorted(p.name for p in paths.staging_dir.iterdir()),
            [],
            "a raising preparation must release the WAV it decoded",
        )
        self.assertEqual(self.segment_row(segment_id)["status"], "failed")

    def test_ambient_session_is_not_published_by_worker(self):
        self._presence_window()
        segment_id, _ = self._segment(BASE + timedelta(seconds=12), 5)
        self._rtc(
            delta=0,
            device_rtc=int((BASE + timedelta(minutes=1)).timestamp()),
        )
        classify_segment(
            self.conn,
            segment_id,
            self.app_support,
            vault_root=self.vault,
        )
        paths = Paths(home=self.app_support, transcripts_dir=self.vault)
        result = WorkerCoordinator(self.conn, paths, _UnusedBackend()).tick()
        self.assertEqual(result.transcribed, [])
        self.assertEqual(result.published, [])
