"""Publish-projection tests (plan task 16).

Stdlib unittest, no third-party deps (pytest is not an approved dependency). No
wall-clock sleeps: every timestamp is an explicit ISO string and ``now`` is injected.

Two layers:
  - PURE tests over ``render_body`` / ``build_frontmatter`` with hand-built ``Seg``
    objects: each FR-36 structural rule in isolation, deterministic to the byte.
  - DB tests over ``publish_session`` against a real (temp-file) store: the projection
    end to end, ``sessions.partial``, atomic-move-leaves-no-partial, and partial healing.
  - SAT-G5: a full published file compared byte-for-byte to a committed golden that
    matches the V1 transcript frontmatter + line format.
"""
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

from escuchito_core.db import open_db
from escuchito_core.pipeline import publish, publish_intent, titling
from escuchito_core.pipeline.publish import publish_session, transcript_filename
from escuchito_core.pipeline.transcript_render import (
    PAUSE_GAP_S,
    Marker,
    Seg,
    Withheld,
    build_frontmatter,
    rebase,
    render_body,
    render_withheld,
    total_duration,
)

BASE = datetime(2026, 7, 14, 9, 0, 0, tzinfo=timezone.utc)
FIXTURES = Path(__file__).parent / "fixtures"


def _iso(offset_s: float) -> str:
    return (BASE + timedelta(seconds=offset_s)).isoformat()


def _seg(seq, source, status, start_s, end_s, duration_s, asr=None, markers=None):
    """Build a pure Seg with wall-clock started/ended derived from BASE + offsets."""
    return Seg(
        seq=seq,
        source=source,
        status=status,
        started_at=_iso(start_s),
        ended_at=_iso(end_s),
        duration_s=duration_s,
        asr=asr or [],
        markers=markers or [],
    )


# ===========================================================================
# PURE: individual FR-36 rules over render_body
# ===========================================================================


class RenderBodyRuleTests(unittest.TestCase):
    # -- [PAUSED]: only when the gap EXCEEDS 60 s -----------------------------

    def test_pause_not_rendered_just_under_threshold(self):
        # seg0 ends at 30 s, seg1 starts at 90 s -> a 60.0 s gap. 60 does NOT exceed 60.
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0, asr=[(0, 5, "a")])
        s1 = _seg(1, "mic", "transcribed", 90, 120, 30.0, asr=[(0, 5, "b")])
        rebase([s0, s1])
        body = render_body([s0, s1])
        self.assertNotIn("[PAUSED]", body)

    def test_pause_rendered_just_over_threshold(self):
        # seg1 starts at 91 s -> a 61 s gap, which exceeds 60.
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0, asr=[(0, 5, "a")])
        s1 = _seg(1, "mic", "transcribed", 91, 121, 30.0, asr=[(0, 5, "b")])
        rebase([s0, s1])
        body = render_body([s0, s1])
        self.assertIn("[PAUSED]", body)
        # placed between the two segments' content
        self.assertLess(body.index("] a"), body.index("[PAUSED]"))
        self.assertLess(body.index("[PAUSED]"), body.index("] b"))

    def test_pause_threshold_constant_is_60(self):
        self.assertEqual(PAUSE_GAP_S, 60.0)

    # -- [SOURCE ...]: only on a switch ---------------------------------------

    def test_source_line_only_on_switch(self):
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0, asr=[(0, 5, "a")])
        s1 = _seg(1, "omi", "transcribed", 30, 60, 30.0, asr=[(0, 5, "b")])
        rebase([s0, s1])
        body = render_body([s0, s1])
        self.assertEqual(body.count("[SOURCE omi]"), 1)
        self.assertNotIn("[SOURCE mic]", body)  # first segment gets no source line

    def test_no_source_line_when_source_constant(self):
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0, asr=[(0, 5, "a")])
        s1 = _seg(1, "mic", "transcribed", 30, 60, 30.0, asr=[(0, 5, "b")])
        rebase([s0, s1])
        body = render_body([s0, s1])
        self.assertNotIn("[SOURCE", body)

    # -- rotation renders NOTHING ---------------------------------------------

    def test_rotation_boundary_renders_nothing(self):
        # Rotation: same source, stop-then-start at the SAME instant (gap 0). No pause,
        # no source line -> the two segments read as one continuous timeline.
        s0 = _seg(0, "mic", "transcribed", 0, 1800, 1800.0, asr=[(0, 10, "before rotation")])
        s1 = _seg(1, "mic", "transcribed", 1800, 1900, 100.0, asr=[(0, 10, "after rotation")])
        rebase([s0, s1])
        body = render_body([s0, s1])
        self.assertNotIn("[PAUSED]", body)
        self.assertNotIn("[SOURCE", body)
        # rebased: second segment continues at 30:00 (1800 s), not reset to 0
        self.assertIn("[0:30:00 - 0:30:10] after rotation", body)

    # -- [TRANSCRIPTION FAILED (audio retained)] ------------------------------

    def test_failed_segment_renders_failed_line(self):
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0, asr=[(0, 5, "a")])
        s1 = _seg(1, "mic", "failed", 30, 60, 30.0)
        rebase([s0, s1])
        body = render_body([s0, s1])
        self.assertIn("[TRANSCRIPTION FAILED (audio retained)]", body)

    # -- [MARKED HH:MM:SS]: placement by audio offset, display by wall clock --

    def test_marker_placed_at_audio_offset_display_wall_clock(self):
        # Two ASR lines at rebased 0 and 5; a marker at audio_offset 8 lands AFTER both.
        # Its DISPLAY is the wall-clock time-of-day, not the audio offset.
        m = Marker(audio_offset_s=8.0, wall_clock="2026-07-14T14:32:07+00:00")
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0,
                  asr=[(0, 5, "first"), (5, 12, "second")], markers=[m])
        rebase([s0])
        lines = render_body([s0]).split("\n")
        self.assertEqual(lines, [
            "[0:00:00 - 0:00:05] first",
            "[0:00:05 - 0:00:12] second",
            "[MARKED 14:32:07]",
        ])

    def test_marker_interleaves_between_lines_by_offset(self):
        # A marker at offset 3 falls between the [0-5] line (offset 0) and the [5-...]
        # line (offset 5).
        m = Marker(audio_offset_s=3.0, wall_clock="2026-07-14T09:00:03+00:00")
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0,
                  asr=[(0, 5, "first"), (5, 12, "second")], markers=[m])
        rebase([s0])
        lines = render_body([s0]).split("\n")
        self.assertEqual(lines, [
            "[0:00:00 - 0:00:05] first",
            "[MARKED 09:00:03]",
            "[0:00:05 - 0:00:12] second",
        ])

    def test_marker_rebased_across_segments(self):
        # A marker on the SECOND segment at within-segment offset 2 lands at rebased 32.
        m = Marker(audio_offset_s=2.0, wall_clock="2026-07-14T09:00:32+00:00")
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0, asr=[(0, 5, "a")])
        s1 = _seg(1, "mic", "transcribed", 30, 60, 30.0, asr=[(0, 5, "b")], markers=[m])
        rebase([s0, s1])
        self.assertEqual(s1.base, 30.0)
        body = render_body([s0, s1])
        self.assertIn("[MARKED 09:00:32]", body)

    # -- empty-text ASR sub-segments skipped (V1 parity) ----------------------

    def test_empty_text_subsegments_skipped(self):
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0,
                  asr=[(0, 5, "kept"), (5, 8, "   "), (8, 12, "")])
        rebase([s0])
        body = render_body([s0])
        self.assertEqual(body, "[0:00:00 - 0:00:05] kept")

    # -- rebase / duration ----------------------------------------------------

    def test_rebase_accumulates_durations(self):
        s0 = _seg(0, "mic", "transcribed", 0, 30, 30.0)
        s1 = _seg(1, "mic", "transcribed", 30, 60, 20.0)
        s2 = _seg(2, "mic", "transcribed", 60, 90, 15.0)
        rebase([s0, s1, s2])
        self.assertEqual([s0.base, s1.base, s2.base], [0.0, 30.0, 50.0])
        self.assertEqual(total_duration([s0, s1, s2]), 65.0)

    def test_audio_len_falls_back_to_max_asr_end(self):
        s0 = _seg(0, "mic", "transcribed", 0, 0, None, asr=[(0, 5, "a"), (5, 9, "b")])
        self.assertEqual(s0.audio_len(), 9.0)


class FrontmatterTests(unittest.TestCase):
    def test_frontmatter_has_v1_keys_plus_v2_additions(self):
        fm = build_frontmatter(
            "2026-07-14T09:00:00+00:00", 95.0, "en", "whisper-large-v3",
            "Team Sync", ["mic", "omi"], 4,
        )
        self.assertIn("date: 2026-07-14", fm)
        self.assertIn("participants: []", fm)
        self.assertIn("entity: personal", fm)
        self.assertIn("meeting-type: omi-capture", fm)
        self.assertIn("duration: 2m", fm)
        self.assertIn("source: mic", fm)         # V1 key, primary source as value
        self.assertIn("sources: [mic, omi]", fm)  # V2 addition
        self.assertIn("segments: 4", fm)          # V2 addition
        self.assertIn("# Team Sync - 2026-07-14 09:00", fm)
        self.assertIn("- Duration: 95s", fm)
        self.assertIn("- Language (auto-detected): en", fm)

    def test_frontmatter_defaults_when_missing(self):
        fm = build_frontmatter(
            "2026-07-14T09:00:00+00:00", 0.0, None, None, None, ["mic"], 1,
        )
        self.assertIn("# Capture - ", fm)
        self.assertIn("- Duration: unknown", fm)
        self.assertIn("- Language (auto-detected): unknown", fm)
        self.assertIn("- Transcribed with: unknown", fm)


# ===========================================================================
# DB: publish_session end to end
# ===========================================================================


class _PublishStoreCase(unittest.TestCase):
    """The real-store fixture and row builders, shared by the suites below.

    Split out (rather than inherited from ``PublishSessionTests``) so a second suite
    gets the helpers WITHOUT re-running that suite's forty tests under a second name.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.path = str(root / "state.db")
        self.out_dir = root / "vault" / "transcripts"
        self.staging = root / "appsupport" / "staging"
        self.conn = open_db(self.path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # -- row builders ---------------------------------------------------------

    def _session(self, **kw):
        cols = dict(
            uuid="s1", kind="live", status="ended", started_at=_iso(0),
            user_title=None, language="en", model="whisper-large-v3",
            transcript_path=None, partial=0, created_at=_iso(0), updated_at=_iso(0),
        )
        cols.update(kw)
        keys = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        cur = self.conn.execute(
            f"INSERT INTO sessions ({keys}) VALUES ({marks})", tuple(cols.values())
        )
        return int(cur.lastrowid)

    def _segment(self, session_id, seq, source, status, start_s, end_s, duration_s,
                 asr_json=None):
        cur = self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, "
            "ended_at, duration_s, start_reason, asr_segments) VALUES (?,?,?,?,?,?,?,?,?)",
            (session_id, seq, source, status, _iso(start_s), _iso(end_s), duration_s,
             "user_start", asr_json),
        )
        return int(cur.lastrowid)

    def _marker(self, session_id, segment_id, wall_offset_s, audio_offset_s):
        self.conn.execute(
            "INSERT INTO markers (session_id, segment_id, wall_clock, audio_offset_s, "
            "created_at) VALUES (?,?,?,?,?)",
            (session_id, segment_id, _iso(wall_offset_s), audio_offset_s, _iso(0)),
        )

    def _row(self, sid):
        return self.conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()


class PublishSessionTests(_PublishStoreCase):
    def test_long_unbroken_unicode_title_publishes_and_preserves_collisions(self):
        text = "帽子が入っているので" * 80
        paths = []
        for i in range(3):
            sid = self._session(uuid=f"long-title-{i}")
            self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                          json.dumps([[0, 5, text, "ja"]]))
            result = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
            self.assertTrue(result.path.exists())
            self.assertIn(text, result.path.read_text())
            self.assertLessEqual(len((".tmp-" + result.filename).encode("utf-8")), 255)
            paths.append(result.path)
        self.assertEqual(len(set(paths)), 3)

    # -- basic projection -----------------------------------------------------

    def test_publish_writes_file_and_marks_published(self):
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertTrue(res.path.exists())
        self.assertFalse(res.partial)
        row = self._row(sid)
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["partial"], 0)
        self.assertEqual(row["transcript_path"], str(res.path))
        # only the transcript is in the vault dir; nothing else leaks there
        self.assertEqual([p.name for p in self.out_dir.iterdir()], [res.path.name])

    def test_published_filename_is_SAT_G1_format_with_title_verbatim(self):
        # SAT-G1: the published file is "<YYYY-MM-DD HHMM> - <title>.md" and an
        # accented user title is carried VERBATIM. Publish previously minted its own
        # "YYYY-MM-DD-HHMM-<lowercased-slug>.md", which satisfied neither half and
        # disagreed with the name titling's rename produced for the same transcript.
        # Naming is now owned solely by titling; this pins publish to that format.
        sid = self._session(user_title="Reunión de prueba")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hola","es"]]')
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertRegex(res.filename, r"^\d{4}-\d{2}-\d{2} \d{4} - ")
        self.assertIn("Reunión de prueba", res.filename)
        self.assertTrue(res.filename.endswith(".md"))
        self.assertTrue(res.path.exists())

    def test_collision_never_returns_an_occupied_filename(self):
        # Publishing must never select a path that already exists: atomic_publish
        # os.replace's onto it, destroying an unrelated transcript. Previously only
        # the minute-level candidate was checked and the seconds-level fallback was
        # returned unchecked, so a same-title same-second collision (or an unrelated
        # vault note already holding that name) was silently overwritten.
        self.out_dir.mkdir(parents=True, exist_ok=True)
        started = _iso(0)
        base = titling.transcript_filename(started, "Notes")
        with_seconds = titling.transcript_filename(started, "Notes", seconds=True)
        # occupy BOTH the minute-level and the seconds-level names
        (self.out_dir / base).write_text("someone else's transcript", encoding="utf-8")
        (self.out_dir / with_seconds).write_text("also occupied", encoding="utf-8")

        name = transcript_filename(
            started, None, "Notes", self.out_dir, set(),
            ownership=publish.Ownership.NOT_OWNED,
        )
        self.assertNotIn(name, {base, with_seconds})
        self.assertFalse((self.out_dir / name).exists())

        # and the pre-existing files are untouched by an actual publish
        sid = self._session(user_title="Notes", started_at=started)
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(
            (self.out_dir / base).read_text(encoding="utf-8"),
            "someone else's transcript",
        )
        self.assertEqual(
            (self.out_dir / with_seconds).read_text(encoding="utf-8"), "also occupied"
        )
        self.assertTrue(res.path.exists())

    def _publish_capturing_overwrite(self, sid, out_dir):
        """Publish, and report the ``overwrite`` flag the install was handed.

        That flag IS the ownership decision: ``publish_session`` passes
        ``reuses_recorded_path(...)`` straight into ``atomic_publish``. Asserting on
        it tests the mechanism; asserting only that a stranger's bytes survived does
        not, for the reason spelled out in the cross-root test below.
        """
        seen = {}
        real_publish = publish.atomic_publish

        def spy(staged, final, **kw):
            seen["overwrite"] = kw.get("overwrite")
            seen["final"] = Path(final)
            return real_publish(staged, final, **kw)

        with unittest.mock.patch.object(publish, "atomic_publish", spy):
            result = publish_session(self.conn, sid, out_dir, self.staging, now=BASE)
        return result, seen

    def test_changed_vault_root_does_not_overwrite_a_stranger_file(self):
        # The recorded transcript_path is a FULL path, but publication installs under
        # the CURRENT out_dir. Reusing only its basename silently re-points it: a
        # session that recorded /vault-A/notes.md, re-published after the vault became
        # /vault-B, used to os.replace over whatever /vault-B/notes.md was. Ownership
        # now requires the recorded PARENT to still be this out_dir.
        #
        # NON-VACUITY. Asserting only "the stranger's bytes survived" does not test
        # that rule. `taken` maps EVERY recorded basename into the current out_dir, so
        # the stranger's name is excluded from selection before ownership is ever
        # consulted: the uniquifier picks the seconds variant and the stranger stays
        # intact even with overwrite=True hardcoded everywhere. The load-bearing
        # assertion is on the flag the install actually receives, pinned in BOTH
        # directions (see the companion test) so no constant satisfies the pair.
        vault_b = Path(self.tmp.name) / "vault-B" / "transcripts"
        vault_b.mkdir(parents=True, exist_ok=True)
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        first = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        # a STRANGER's file of the same name already lives in the new vault
        stranger = vault_b / first.path.name
        stranger.write_text("someone else's file", encoding="utf-8")

        # re-publish the same session against the NEW root
        self.conn.execute("UPDATE sessions SET status='ended' WHERE id=?", (sid,))
        second, seen = self._publish_capturing_overwrite(sid, vault_b)

        # the mechanism: a changed root is not ownership, so the install is no-clobber
        self.assertIs(seen["overwrite"], False)
        self.assertFalse(publish.reuses_recorded_path(str(first.path), vault_b))
        # and its consequence
        self.assertEqual(
            stranger.read_text(encoding="utf-8"), "someone else's file")
        self.assertNotEqual(second.path, stranger)
        self.assertTrue(second.path.exists())

    def test_republish_under_the_same_root_still_overwrites_its_own_transcript(self):
        # The other direction, and the reason ownership is not simply always False: a
        # retry or heal of a session that already recorded a path under THIS out_dir
        # must overwrite its own transcript in place rather than duplicate it. Paired
        # with the cross-root test, this pins `overwrite` to the ownership predicate
        # rather than to either constant.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        first = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        self.conn.execute("UPDATE sessions SET status='ended' WHERE id=?", (sid,))
        second, seen = self._publish_capturing_overwrite(sid, self.out_dir)

        self.assertIs(seen["overwrite"], True)
        self.assertTrue(publish.reuses_recorded_path(str(first.path), self.out_dir))
        self.assertEqual(second.path, first.path)  # same file, not a duplicate
        self.assertEqual(len(list(self.out_dir.iterdir())), 1)

    def test_republish_recognizes_same_directory_with_different_case(self):
        # APFS normally treats these spellings as one physical directory, but
        # Path.resolve() preserves the spelling supplied by the caller. Ownership
        # must follow filesystem identity so a differently-cased configuration still
        # heals the recorded transcript instead of minting a seconds-name duplicate.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        first = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        differently_cased = Path(self.tmp.name) / "VAULT" / "TRANSCRIPTS"
        self.assertTrue(differently_cased.samefile(self.out_dir))
        self.assertNotEqual(differently_cased.resolve(), self.out_dir.resolve())

        self.conn.execute("UPDATE sessions SET status='ended' WHERE id=?", (sid,))
        second, seen = self._publish_capturing_overwrite(sid, differently_cased)

        self.assertIs(seen["overwrite"], True)
        self.assertTrue(
            publish.reuses_recorded_path(str(first.path), differently_cased)
        )
        self.assertEqual(second.filename, first.filename)
        self.assertTrue(second.path.samefile(first.path))
        self.assertEqual(len(list(self.out_dir.iterdir())), 1)

    def test_republish_refuses_to_overwrite_a_stranger_that_took_the_recorded_name(self):
        # PRE-EXISTING DEFECT (Wave-4 carry-forward item 2). Ownership proved only that
        # the recorded PARENT was the same filesystem object as out_dir, then handed
        # whatever currently occupied the recorded BASENAME to os.replace. Delete a
        # transcript, let an unrelated vault note take its name, re-publish, and the
        # note was destroyed. Ownership now also requires the bytes at that path to
        # hash to the digest this session recorded when it published them.
        #
        # NON-VACUITY. Unlike the changed-root test, `taken` does NOT rescue this case:
        # the recorded-path branch returns the recorded basename BEFORE `taken` or
        # occupancy is consulted, so on the unfixed code the stranger is selected and
        # overwritten. Both the mechanism (the install flag, plus the classification)
        # and the consequence (the stranger's bytes) are asserted, and the companion
        # test above pins the True direction so no constant satisfies the pair.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        first = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        # the transcript is deleted, and an unrelated note later takes the same name
        first.path.unlink()
        first.path.write_text("an unrelated vault note", encoding="utf-8")

        self.conn.execute("UPDATE sessions SET status='ended' WHERE id=?", (sid,))
        second, seen = self._publish_capturing_overwrite(sid, self.out_dir)

        # mechanism: the directory still matches, but the FILE is not ours
        self.assertTrue(publish.reuses_recorded_path(str(first.path), self.out_dir))
        self.assertIs(
            publish.classify_recorded_path(
                str(first.path),
                self.conn.execute(
                    "SELECT transcript_sha256 FROM sessions WHERE id=?", (sid,)
                ).fetchone()[0],
                self.out_dir,
            ),
            publish.Ownership.NOT_OWNED,
        )
        self.assertIs(seen["overwrite"], False)
        # consequence: the stranger survives and publication went somewhere else
        self.assertEqual(
            first.path.read_text(encoding="utf-8"), "an unrelated vault note")
        self.assertNotEqual(second.path, first.path)
        self.assertTrue(second.path.exists())

    def test_republish_heals_a_deleted_transcript_back_to_its_recorded_name(self):
        # The third ownership outcome. A transcript deleted with NOTHING taking its
        # name must heal back to that same name rather than mint a duplicate -- but it
        # installs no-clobber, so a file appearing in the race window is still never
        # destroyed. Without OWN_VACANT, requiring a hash match would push this case to
        # a fresh filename and quietly move every healed transcript.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        first = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        first.path.unlink()

        self.conn.execute("UPDATE sessions SET status='ended' WHERE id=?", (sid,))
        second, seen = self._publish_capturing_overwrite(sid, self.out_dir)

        self.assertIs(seen["overwrite"], False)  # vacant is not permission to clobber
        self.assertEqual(second.path, first.path)  # same name, not a duplicate
        self.assertEqual(len(list(self.out_dir.iterdir())), 1)

    def test_recorded_path_without_a_recorded_digest_is_not_ownership(self):
        # R14 requires tolerating a store written before transcript_sha256 existed, and
        # a pre-v3 row carries a path with no evidence. No evidence must resolve to the
        # safe direction (no-clobber), never to "the directory matched, so overwrite".
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        first = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        # simulate the pre-migration row: a path, but no digest
        self.conn.execute(
            "UPDATE sessions SET status='ended', transcript_sha256=NULL WHERE id=?",
            (sid,),
        )
        self.assertIs(
            publish.classify_recorded_path(str(first.path), None, self.out_dir),
            publish.Ownership.NOT_OWNED,
        )
        _, seen = self._publish_capturing_overwrite(sid, self.out_dir)
        self.assertIs(seen["overwrite"], False)

    def _publish_crashing_at_commit(self, sid):
        """Publish, revealing the transcript but failing at COMMIT.

        This is the exact crash window: atomic_publish has installed the file, the stamp
        is rolled back, so the transcript exists with no row pointing at it."""
        outer = self

        class CommitFails:
            def execute(proxy_self, sql, params=()):
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("simulated crash before COMMIT")
                return outer.conn.execute(sql, params)

        with self.assertRaises(sqlite3.OperationalError):
            publish_session(CommitFails(), sid, self.out_dir, self.staging, now=BASE)

    def test_crash_between_install_and_commit_is_adopted_not_duplicated(self):
        # PRE-EXISTING DEFECT (Wave-4 carry-forward item 1), the one the module's own
        # "a re-publish reconverges" comment denied. Publish reveals the file BEFORE it
        # commits. A crash in that window leaves an installed transcript with
        # transcript_path NULL; the retry has no ownership evidence, finds the orphan
        # occupying the name it wants, and uniquifies past it -- TWO transcripts, one
        # permanently unreferenced, surfacing to the user as a duplicate note.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')

        self._publish_crashing_at_commit(sid)

        # the crash state: a file on disk, no row pointing at it, intent left behind
        orphan = next(p for p in self.out_dir.iterdir() if p.suffix == ".md")
        row = self.conn.execute(
            "SELECT status, transcript_path FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        self.assertIsNone(row["transcript_path"])
        self.assertNotEqual(row["status"], "published")
        self.assertTrue(publish_intent.publish_intent_path(self.staging, sid).is_file())

        # reconciliation ADOPTS the orphan rather than leaving it to be duplicated
        result = publish_intent.reconcile_publish_intents(self.conn, self.staging, now=BASE)
        self.assertEqual(result["adopted"], [sid])

        row = self.conn.execute(
            "SELECT status, transcript_path, transcript_sha256 FROM sessions WHERE id=?",
            (sid,),
        ).fetchone()
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["transcript_path"], str(orphan))
        self.assertEqual(
            row["transcript_sha256"],
            publish.content_digest(orphan.read_text(encoding="utf-8")),
        )
        self.assertFalse(publish_intent.publish_intent_path(self.staging, sid).exists())

        # THE POINT: still exactly one transcript, and a later heal overwrites it in
        # place instead of minting the seconds variant.
        self.conn.execute("UPDATE sessions SET status='ended' WHERE id=?", (sid,))
        again = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(again.path, orphan)
        self.assertEqual(len([p for p in self.out_dir.iterdir() if p.suffix == ".md"]), 1)

    def test_unreconciled_crash_still_duplicates_which_is_why_the_intent_exists(self):
        # NON-VACUITY for the test above. It must be shown that adoption is what
        # prevents the duplicate, not something else in the publish path: with the
        # SAME crash and the intent removed (modelling the pre-fix world, where no
        # intent was ever written), the retry does produce a second transcript.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        self._publish_crashing_at_commit(sid)
        publish_intent.publish_intent_path(self.staging, sid).unlink()

        self.conn.execute("UPDATE sessions SET status='ended' WHERE id=?", (sid,))
        publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(len([p for p in self.out_dir.iterdir() if p.suffix == ".md"]), 2)

    def test_staged_bytes_match_the_recorded_digest_regardless_of_newline_mode(self):
        # CODEX P1. Staging used Path.write_text, whose text mode newline-translates on
        # Windows ("\n" -> "\r\n"), while content_digest hashes the LF-only string. The
        # recorded digest could then never match the installed file, so EVERY same-root
        # re-publish would resolve NOT_OWNED and duplicate, and reconciliation would
        # reject every valid orphan. Publish still runs on Windows (the 2026-07-22 ruling
        # scopes only the DRAIN to macOS), so this is a live path, not a hypothetical.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        result = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        recorded = self.conn.execute(
            "SELECT transcript_sha256 FROM sessions WHERE id=?", (sid,)
        ).fetchone()[0]
        on_disk = hashlib.sha256(result.path.read_bytes()).hexdigest()
        self.assertEqual(recorded, on_disk)

        # PLATFORM-INDEPENDENT PIN, and the whole reason this test exists. The equality
        # above passes on macOS even with the bug present, because text mode only
        # translates where os.linesep is "\r\n". A macOS-only assertion would therefore
        # have shipped the Windows break -- the same blind spot that let the O_DIRECTORY
        # bug through, since the suite runs on macOS and win-smoke is import-only.
        # So pin the mechanism instead: staging must not go through newline-translating
        # text mode at all. Reverting to write_text fails HERE, on every platform.
        sid2 = self._session(user_title="Other", uuid="s2")  # sessions.uuid is UNIQUE
        self._segment(sid2, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')

        def refuse_text_mode(self, *a, **k):
            raise AssertionError(
                "staging used Path.write_text; text mode newline-translates on Windows "
                "and would break the content digest"
            )

        with unittest.mock.patch.object(Path, "write_text", refuse_text_mode):
            second = publish_session(
                self.conn, sid2, self.out_dir, self.staging, now=BASE
            )
        self.assertTrue(second.path.exists())

    def test_heal_that_crashes_at_commit_is_adopted_not_duplicated(self):
        # CODEX P1. The first-publish crash was covered; the HEAL crash was not, and it
        # defeated the whole intent mechanism. On a re-publish the row already holds a
        # path, so a failed COMMIT rolls back to the PRIOR path and PRIOR digest while
        # the file already holds the NEW bytes. Reconciliation read the non-null path as
        # proof the commit landed, discarded the intent, and the next publish then saw a
        # digest mismatch, judged the file NOT_OWNED and duplicated it.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"first","en"]]')
        first = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        original_sha = self.conn.execute(
            "SELECT transcript_sha256 FROM sessions WHERE id=?", (sid,)
        ).fetchone()[0]

        # content changes, so the heal writes different bytes to the SAME path
        self._segment(sid, 1, "mic", "transcribed", 30, 60, 30.0,
                      '[[0,5,"second","en"]]')
        self.conn.execute("UPDATE sessions SET status='ended' WHERE id=?", (sid,))
        self._publish_crashing_at_commit(sid)

        # the crash state that used to be misread: path still set, but stale
        row = self.conn.execute(
            "SELECT transcript_path, transcript_sha256 FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        self.assertEqual(row["transcript_path"], str(first.path))
        self.assertEqual(row["transcript_sha256"], original_sha)
        self.assertIn("second", first.path.read_text(encoding="utf-8"))

        result = publish_intent.reconcile_publish_intents(self.conn, self.staging, now=BASE)
        self.assertEqual(result["adopted"], [sid])

        # the row now describes the bytes actually on disk
        row = self.conn.execute(
            "SELECT transcript_path, transcript_sha256 FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        self.assertEqual(row["transcript_path"], str(first.path))
        self.assertEqual(
            row["transcript_sha256"],
            hashlib.sha256(first.path.read_bytes()).hexdigest(),
        )

        # THE POINT: no duplicate, then or on the next heal
        self.conn.execute("UPDATE sessions SET status='ended' WHERE id=?", (sid,))
        publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(len([p for p in self.out_dir.iterdir() if p.suffix == ".md"]), 1)

    def test_reconciliation_refuses_to_run_inside_a_caller_transaction(self):
        # CODEX P2. Reconciliation stamps a row then UNLINKS the sidecar that is that
        # row's only recovery evidence. Inside a caller's transaction the stamp can roll
        # back while the unlink cannot, destroying the intent and leaving the orphan for
        # the next publish to duplicate.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(RuntimeError, "autocommit"):
                publish_intent.reconcile_publish_intents(self.conn, self.staging, now=BASE)
        finally:
            self.conn.execute("ROLLBACK")

    def test_one_malformed_intent_does_not_strand_the_others(self):
        # CODEX P2. A sidecar with a valid schema/final_path/sha256 but an unusable
        # session_id used to raise mid-loop, aborting reconciliation and leaving every
        # LATER intent unexamined -- one bad file silently becoming unrecovered orphans
        # across every other session.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        self._publish_crashing_at_commit(sid)
        orphan = next(p for p in self.out_dir.iterdir() if p.suffix == ".md")

        # a malformed sidecar that sorts BEFORE the real one, so a raising loop would
        # never reach the valid intent
        bad = self.staging / f"{publish_intent._INTENT_PREFIX}0000{publish_intent._INTENT_SUFFIX}"
        bad.write_text(json.dumps({
            "schema": publish_intent.PUBLISH_INTENT_SCHEMA,
            "final_path": str(self.out_dir / "whatever.md"),
            "sha256": "0" * 64,
            "session_id": "not-an-integer",
        }), encoding="utf-8")

        result = publish_intent.reconcile_publish_intents(self.conn, self.staging, now=BASE)

        self.assertEqual(result["adopted"], [sid])  # the valid intent still resolved
        row = self.conn.execute(
            "SELECT transcript_path FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        self.assertEqual(row["transcript_path"], str(orphan))

    def test_losing_the_no_clobber_race_never_leaves_an_intent(self):
        # CODEX ADVERSARIAL [high]. The failure path used to KEEP the intent whenever the
        # destination happened to match the intended digest. If another writer wins the
        # no-clobber race with byte-identical content, os.link raises
        # DestinationTakenError while the digest still matches -- so publish retained an
        # intent for a file it never created, reconciliation would adopt it, and a later
        # heal would overwrite a stranger's file. Digest equality proves CONTENT, not
        # authorship, so installation is now recorded explicitly by the installer.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')

        def lose_the_race(staged, final, **kw):
            # Model the racer: byte-identical content appears at the destination, then
            # our no-clobber install refuses. on_installed must NOT fire.
            Path(final).write_bytes(Path(staged).read_bytes())
            raise publish.DestinationTakenError(f"raced: {final}")

        with unittest.mock.patch.object(publish, "atomic_publish", lose_the_race):
            with self.assertRaises(publish.DestinationTakenError):
                publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        # the racer's bytes are identical to ours, so a digest check alone cannot tell
        # them apart -- which is precisely why the intent must be gone
        racer = next(p for p in self.out_dir.iterdir() if p.suffix == ".md")
        self.assertEqual(
            hashlib.sha256(racer.read_bytes()).hexdigest(),
            publish.content_digest(racer.read_text(encoding="utf-8")),
        )
        self.assertFalse(publish_intent.publish_intent_path(self.staging, sid).exists())
        result = publish_intent.reconcile_publish_intents(
            self.conn, self.staging, now=BASE
        )
        self.assertEqual(result["adopted"], [])  # nothing this publish may claim

    def test_reconciliation_that_loses_its_cas_retains_the_intent(self):
        # CODEX ADVERSARIAL [medium]. The row read, the file hash and the UPDATE were
        # three separate autocommit statements, so a concurrent publish landing between
        # them had its NEWER path/digest/partial overwritten with stale intent data.
        # Adoption is now a compare-and-set against the exact row state the decision was
        # made on, and a lost CAS RETAINS the intent instead of destroying the evidence.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        self._publish_crashing_at_commit(sid)
        intent = publish_intent.publish_intent_path(self.staging, sid)
        self.assertTrue(intent.is_file())

        newer = str(self.out_dir / "someone-elses-newer.md")
        real_matches = publish_intent.file_matches_digest
        fired = []

        def settle_row_first(path, digest):
            # A concurrent publisher settles the row after it was read but before the
            # UPDATE, which is exactly the window the CAS closes.
            if not fired:
                fired.append(True)
                self.conn.execute(
                    "UPDATE sessions SET status='published', transcript_path=?, "
                    "transcript_sha256=? WHERE id=?", (newer, "f" * 64, sid),
                )
            return real_matches(path, digest)

        with unittest.mock.patch.object(
            publish_intent, "file_matches_digest", settle_row_first
        ):
            result = publish_intent.reconcile_publish_intents(
                self.conn, self.staging, now=BASE
            )

        self.assertEqual(result["adopted"], [])
        self.assertEqual(result["failed"], [intent.name])
        self.assertTrue(intent.is_file())  # evidence retained for the next pass
        row = self.conn.execute(
            "SELECT transcript_path, transcript_sha256 FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        self.assertEqual(row["transcript_path"], newer)   # newer state survived
        self.assertEqual(row["transcript_sha256"], "f" * 64)

    def test_a_publish_that_revealed_nothing_leaves_no_intent(self):
        # The mirror hole. An intent that outlives a publish which never revealed
        # anything would be reconciled against whatever later occupies that name, so it
        # is dropped on the failure path -- decided by hash evidence, not by the name.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')

        def refuse(staged, final, **kw):
            raise publish.DestinationTakenError("simulated race")

        with unittest.mock.patch.object(publish, "atomic_publish", refuse):
            with self.assertRaises(publish.DestinationTakenError):
                publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        self.assertFalse(publish_intent.publish_intent_path(self.staging, sid).exists())
        self.assertEqual(
            publish_intent.reconcile_publish_intents(self.conn, self.staging, now=BASE),
            {"adopted": [], "discarded": [], "failed": []},
        )

    def test_republish_ownership_refuses_a_symlink_loop(self):
        loop = Path(self.tmp.name) / "loop"
        loop.symlink_to(loop, target_is_directory=True)

        self.assertFalse(
            publish.reuses_recorded_path(str(loop / "transcript.md"), self.out_dir)
        )

    def test_new_publication_refuses_a_destination_created_after_selection(self):
        # The occupancy check and the install are not one atomic step. A file created
        # in that window used to be destroyed by os.replace. A NEW transcript now
        # installs no-clobber, so the racer's bytes survive and publish aborts.
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        self.out_dir.mkdir(parents=True, exist_ok=True)
        real_publish = publish.atomic_publish

        def racing_publish(staged, final, **kw):
            Path(final).write_text("racer wrote first", encoding="utf-8")
            return real_publish(staged, final, **kw)

        with unittest.mock.patch.object(publish, "atomic_publish", racing_publish):
            with self.assertRaises(publish.DestinationTakenError):
                publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        written = list(self.out_dir.iterdir())
        self.assertTrue(written)
        self.assertTrue(all(
            p.read_text(encoding="utf-8") == "racer wrote first" for p in written))
        self.assertNotEqual(self._row(sid)["status"], "published")

    def test_dangling_symlink_destination_does_not_wedge_publication(self):
        # The occupancy test must agree with the INSTALLER. os.link fails EEXIST on a
        # dangling symlink, while Path.exists() follows it and reports absent. With
        # exists(), _free returned a name os.link would always reject, the uniquifier
        # was never reached, and publish raised identically on EVERY retry with
        # transcript_path left NULL. Verified stuck across repeated attempts.
        self.out_dir.mkdir(parents=True, exist_ok=True)
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"hello","en"]]')
        base = titling.transcript_filename(_iso(0), "Notes")
        os.symlink(self.out_dir / "nonexistent-target.md", self.out_dir / base)
        self.assertFalse((self.out_dir / base).exists())      # follows the link
        self.assertTrue(os.path.lexists(self.out_dir / base))  # but the name IS taken

        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertNotEqual(res.filename, base)
        self.assertTrue(res.path.exists())
        self.assertEqual(self._row(sid)["status"], "published")

    def test_published_filename_falls_back_to_bilingual_heuristic(self):
        # No user title: the name comes from titling's bilingual first-words
        # heuristic (accents retained), still in the SAT-G1 shape.
        sid = self._session(user_title=None)
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"Reunión mensual del equipo","es"]]')
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertRegex(res.filename, r"^\d{4}-\d{2}-\d{2} \d{4} - ")
        self.assertIn("Reunión", res.filename)

    def _assert_refused_no_side_effects(self, sid):
        """publish_session raises ValueError and leaves NO trace: session status/path
        unchanged, and nothing written to the vault or staging dirs."""
        before = self._row(sid)
        with self.assertRaises(ValueError):
            publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        after = self._row(sid)
        self.assertEqual(after["status"], before["status"])   # not stamped 'published'
        self.assertEqual(after["transcript_path"], None)       # no path recorded
        # out_dir may not have been created; if it was, it must be empty. No transcript.
        if self.out_dir.exists():
            self.assertEqual(list(self.out_dir.iterdir()), [])
        if self.staging.exists():
            self.assertEqual([p for p in self.staging.iterdir() if p.is_file()], [])

    def test_captured_segment_refuses_publish(self):
        # An ended session that STILL holds a 'captured' segment is UNFINISHED. Publishing
        # it would silently OMIT that span and stamp the session 'published' as complete.
        # It must be REFUSED with no side effects (no file, status unchanged).
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"start","en"]]')
        self._segment(sid, 1, "mic", "captured", 30, 60, 30.0, '[[0,5,"NOTDONE","en"]]')
        self._assert_refused_no_side_effects(sid)

    def test_transcribing_segment_refuses_publish(self):
        # Same guard for a mid-transcription ('transcribing') segment.
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"start","en"]]')
        self._segment(sid, 1, "mic", "transcribing", 30, 60, 30.0,
                      '[[0,5,"NOTDONE","en"]]')
        self._assert_refused_no_side_effects(sid)

    def test_recording_segment_refuses_publish(self):
        # A still-'recording' segment is unfinished work; publication is REFUSED. (This
        # supersedes the earlier codified behavior that published around it silently.)
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"kept","en"]]')
        self._segment(sid, 1, "mic", "recording", 30, 31, None, None)
        self._assert_refused_no_side_effects(sid)

    def test_discarded_and_gated_do_not_block_and_clock_not_advanced(self):
        # discarded/gated are terminal-and-intentionally-absent, NOT unfinished work, so
        # they never block publication. They are also dropped from the body and must NOT
        # advance the rebased clock: the later transcribed segment must rebase to 0:00:30
        # (only seg0's 30 s), NOT 0:01:30 as it would if the two 30 s dropped segments had
        # been counted. This preserves the clock-not-advancing coverage in a scenario that
        # is now (correctly) publishable.
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"start","en"]]')
        self._segment(sid, 1, "mic", "discarded", 30, 60, 30.0, '[[0,5,"blip","en"]]')
        self._segment(sid, 2, "mic", "gated", 60, 90, 30.0, '[[0,5,"gated","en"]]')
        self._segment(sid, 3, "mic", "transcribed", 90, 120, 30.0, '[[0,5,"end","en"]]')
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        text = res.path.read_text(encoding="utf-8")
        self.assertIn("start", text)
        self.assertNotIn("blip", text)
        self.assertNotIn("gated", text)
        # clock NOT advanced by the dropped segments: seg3 rebases to 30 s, not 90 s
        self.assertIn("[0:00:30 - 0:00:35] end", res.body)
        self.assertNotIn("0:01:", res.body)
        # only the two terminal segments are counted, and the transcript is complete
        self.assertIn("segments: 2", text)
        self.assertFalse(res.partial)
        self.assertEqual(self._row(sid)["status"], "published")
        self.assertEqual(self._row(sid)["partial"], 0)

    # -- FR-36 rules through the DB -------------------------------------------

    def test_paused_boundary_through_db(self):
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"a","en"]]')
        # gap 61 s (> 60)
        self._segment(sid, 1, "mic", "transcribed", 91, 121, 30.0, '[[0,5,"b","en"]]')
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertIn("[PAUSED]", res.body)

    def test_no_paused_just_under_through_db(self):
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"a","en"]]')
        self._segment(sid, 1, "mic", "transcribed", 90, 120, 30.0, '[[0,5,"b","en"]]')
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertNotIn("[PAUSED]", res.body)

    def test_source_switch_through_db(self):
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"a","en"]]')
        self._segment(sid, 1, "omi", "transcribed", 30, 60, 30.0, '[[0,5,"b","en"]]')
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertIn("[SOURCE omi]", res.body)
        self.assertNotIn("[SOURCE mic]", res.body)

    def test_rotation_renders_nothing_through_db(self):
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 1800, 1800.0, '[[0,10,"x","en"]]')
        self._segment(sid, 1, "mic", "transcribed", 1800, 1900, 100.0, '[[0,10,"y","en"]]')
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertNotIn("[PAUSED]", res.body)
        self.assertNotIn("[SOURCE", res.body)

    def test_marker_offsets_through_db(self):
        sid = self._session()
        seg0 = self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                             '[[0,5,"first","en"],[5,12,"second","en"]]')
        self._marker(sid, seg0, wall_offset_s=8, audio_offset_s=8.0)
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        lines = res.body.split("\n")
        self.assertEqual(lines[-1], "[MARKED 09:00:08]")

    # -- failed segment sets partial=1 ----------------------------------------

    def test_failed_segment_sets_partial(self):
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"a","en"]]')
        self._segment(sid, 1, "mic", "failed", 30, 60, 30.0)
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertTrue(res.partial)
        self.assertEqual(self._row(sid)["partial"], 1)
        self.assertIn("[TRANSCRIPTION FAILED (audio retained)]", res.path.read_text("utf-8"))

    # -- atomic move: no partial file on a mid-write failure -------------------

    def test_publish_fsyncs_staged_content_before_installation(self):
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"durable content","en"]]')
        name = titling.transcript_filename(_iso(0), "Notes")
        expected_staged = self.staging / name
        events = []
        real_link = os.link

        def record_fsync(fd):
            staged_inode = (
                expected_staged.stat().st_ino if expected_staged.exists() else None
            )
            if staged_inode is not None and os.fstat(fd).st_ino == staged_inode:
                events.append("staged-fsync")
            else:
                events.append("other-fsync")

        def record_link(src, dst, *args, **kwargs):
            self.assertEqual(Path(src), expected_staged)
            self.assertIn("durable content", Path(src).read_text(encoding="utf-8"))
            events.append("install")
            return real_link(src, dst, *args, **kwargs)

        with unittest.mock.patch.object(publish.os, "fsync", record_fsync), \
                unittest.mock.patch.object(publish.os, "link", record_link):
            publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        self.assertIn("staged-fsync", events)
        self.assertLess(events.index("staged-fsync"), events.index("install"))

    def test_publish_fsyncs_transcript_directory_before_commit(self):
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                      '[[0,5,"a","en"]]')
        events = []
        # A DISTINCT fake fd per opened directory. A single shared sentinel cannot
        # distinguish this sync from any other directory sync in the same publish (the
        # durable publish intent fsyncs the STAGING directory before the reveal), so the
        # fd is what ties the fsync/close pair to the transcript directory specifically.
        opened_fds = {}

        class RecordingConnection:
            def execute(proxy_self, sql, params=()):
                if sql == "COMMIT":
                    events.append(("commit",))
                return self.conn.execute(sql, params)

        def record_open(path, flags):
            fd = 900 + len(opened_fds)
            opened_fds[fd] = Path(path)
            events.append(("open", Path(path), flags, fd))
            return fd

        def record_fsync(fd):
            events.append(("fsync", fd))

        def record_close(fd):
            events.append(("close", fd))

        with unittest.mock.patch.object(publish.os, "open", record_open), \
                unittest.mock.patch.object(publish.os, "fsync", record_fsync), \
                unittest.mock.patch.object(publish.os, "close", record_close):
            result = publish_session(
                RecordingConnection(), sid, self.out_dir, self.staging, now=BASE
            )

        out_dir_opens = [
            e for e in events
            if e[0] == "open" and e[1] == result.path.parent
            and e[2] == os.O_RDONLY | os.O_DIRECTORY
        ]
        self.assertEqual(len(out_dir_opens), 1, events)
        directory_fd = out_dir_opens[0][3]
        positions = [
            events.index(out_dir_opens[0]),
            events.index(("fsync", directory_fd)),
            events.index(("close", directory_fd)),
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(positions[-1], events.index(("commit",)))

    def test_atomic_move_leaves_no_partial_on_write_failure(self):
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"a","en"]]')

        # Staging writes BYTES, not text (text mode would newline-translate on Windows and
        # break the content digest). The fault must be injected at the method actually
        # used, or this test silently stops exercising the failure it names.
        real_write = Path.write_bytes

        def boom(self, *a, **k):
            # Simulate a crash after some bytes are staged: the exception propagates
            # BEFORE os.replace, so the destination is never revealed.
            real_write(self, b"PARTIAL-GARBAGE")
            raise OSError("simulated mid-write failure")

        with unittest.mock.patch.object(Path, "write_bytes", boom):
            with self.assertRaises(OSError):
                publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        # No transcript in the vault dir, and no stray hidden temp.
        self.assertEqual(list(self.out_dir.iterdir()), [])
        self.assertEqual(
            [p for p in self.staging.iterdir() if p.is_file()], []
        )

    def test_atomic_move_leaves_no_partial_on_install_failure(self):
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"a","en"]]')
        # A NEW transcript installs no-clobber via os.link; a re-publish onto the
        # session's own recorded path uses os.replace. Fail BOTH so the assertion is
        # about install failure generally, not about one primitive: whichever path
        # runs, publish must raise and reveal nothing in the vault dir.
        with unittest.mock.patch(
            "escuchito_core.pipeline.publish.os.link",
            side_effect=OSError("link boom"),
        ), unittest.mock.patch(
            "escuchito_core.pipeline.publish.os.replace",
            side_effect=OSError("replace boom"),
        ):
            with self.assertRaises(OSError):
                publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(list(self.out_dir.iterdir()), [])

    # -- partial healing ------------------------------------------------------

    def test_partial_healing_clears_partial_and_updates_transcript(self):
        # First publish: segment 1 failed -> partial=1, FAILED line in the file.
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"intro","en"]]')
        seg1 = self._segment(sid, 1, "mic", "failed", 30, 60, 30.0)
        res1 = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertTrue(res1.partial)
        self.assertEqual(self._row(sid)["partial"], 1)
        self.assertIn("[TRANSCRIPTION FAILED (audio retained)]",
                      res1.path.read_text("utf-8"))
        first_name = res1.filename

        # The failed segment is later re-transcribed successfully.
        self.conn.execute(
            "UPDATE segments SET status='transcribed', asr_segments=? WHERE id=?",
            ('[[0,8,"the healed content","en"]]', seg1),
        )
        res2 = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        # partial cleared, same file overwritten (idempotent name), FAILED line gone.
        self.assertFalse(res2.partial)
        self.assertEqual(self._row(sid)["partial"], 0)
        self.assertEqual(res2.filename, first_name)          # reused path, no duplicate
        healed = res2.path.read_text("utf-8")
        self.assertNotIn("[TRANSCRIPTION FAILED (audio retained)]", healed)
        self.assertIn("the healed content", healed)
        self.assertEqual([p.name for p in self.out_dir.iterdir()], [first_name])

    def test_republish_is_idempotent(self):
        sid = self._session(user_title="Same")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"x","en"]]')
        a = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        first = a.path.read_text("utf-8")
        b = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(a.filename, b.filename)
        self.assertEqual(first, b.path.read_text("utf-8"))
        self.assertEqual(len(list(self.out_dir.iterdir())), 1)

    # -- session-status guard -------------------------------------------------

    def test_publish_refuses_non_ended_session(self):
        # A void and an open session must both be refused, with NO side effects: the
        # status must NOT be flipped to 'published', no transcript file written.
        for bad in ("void", "open"):
            with self.subTest(status=bad):
                sid = self._session(status=bad, uuid=f"s-{bad}")
                self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                              '[[0,5,"a","en"]]')
                with self.assertRaises(ValueError):
                    publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
                # not resurrected to 'published', and nothing leaked to the vault dir
                self.assertEqual(self._row(sid)["status"], bad)
                self.assertEqual(self._row(sid)["transcript_path"], None)
        self.assertEqual(list(self.out_dir.iterdir()), [])

    def test_publish_refuses_failed_session(self):
        sid = self._session(status="failed")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"a","en"]]')
        with self.assertRaises(ValueError):
            publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(self._row(sid)["status"], "failed")

    def test_republish_allowed_on_published_session(self):
        # Idempotency/healing depend on re-publishing an already-'published' session, so
        # 'published' must remain publishable (the guard is not ended-only).
        sid = self._session(user_title="Keep")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"x","en"]]')
        a = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(self._row(sid)["status"], "published")
        b = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(a.filename, b.filename)

    # -- TOCTOU race: concurrent non-terminal segment aborts publish ----------

    def test_concurrent_nonterminal_segment_aborts_publish(self):
        # TOCTOU regression. The entry guard passes on a fully-terminal segment set, then
        # a CONCURRENT connection moves a segment back to 'captured' (e.g. a retry /
        # re-transcribe) AFTER the entry guard but BEFORE BEGIN IMMEDIATE. The locked
        # revalidate-and-CAS must ABORT: NO file is revealed in the vault, and the session
        # is NOT stamped 'published'.
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"start","en"]]')
        seg1 = self._segment(sid, 1, "mic", "transcribed", 30, 60, 30.0,
                             '[[0,5,"second","en"]]')

        other = open_db(self.path)  # a second connection to the same store
        self.addCleanup(other.close)
        fired = {"raced": False}

        class RaceBeforeBegin:
            def execute(proxy_self, sql, params=()):
                if sql == "BEGIN IMMEDIATE" and not fired["raced"]:
                    fired["raced"] = True
                    other.execute(
                        "UPDATE segments SET status='captured' WHERE id=?", (seg1,)
                    )
                return self.conn.execute(sql, params)

        with self.assertRaises(publish.PublishRacedError):
            publish_session(
                RaceBeforeBegin(), sid, self.out_dir, self.staging, now=BASE
            )

        self.assertTrue(fired["raced"])  # the race actually fired
        # ABORTED with no side effects: session untouched, nothing in the vault/staging.
        row = self._row(sid)
        self.assertEqual(row["status"], "ended")           # NOT stamped 'published'
        self.assertIsNone(row["transcript_path"])          # no path recorded
        if self.out_dir.exists():
            self.assertEqual(list(self.out_dir.iterdir()), [])   # no transcript revealed
        if self.staging.exists():
            self.assertEqual(
                [p for p in self.staging.iterdir() if p.is_file()], []  # staged discarded
            )

    def test_terminal_retry_before_lock_reloads_publish_snapshot(self):
        # With the pre-fix ordering, the initial snapshot sees a terminal failure.
        # Immediately before the publisher takes its BEGIN IMMEDIATE lock, a retry commits
        # a different TERMINAL outcome with fresh ASR. A non-terminal-only revalidation
        # cannot detect this transition; the publish must instead load its content snapshot
        # after taking the lock.
        sid = self._session()
        seg0 = self._segment(sid, 0, "mic", "failed", 0, 30, 30.0)

        other = open_db(self.path)
        self.addCleanup(other.close)
        fired = {"retried": False}

        class RetryBeforeBegin:
            def execute(proxy_self, sql, params=()):
                if sql == "BEGIN IMMEDIATE" and not fired["retried"]:
                    fired["retried"] = True
                    other.execute(
                        "UPDATE segments SET status='transcribed', asr_segments=? "
                        "WHERE id=?",
                        ('[[0,8,"fresh terminal content","en"]]', seg0),
                    )
                return self.conn.execute(sql, params)

        res = publish_session(
            RetryBeforeBegin(), sid, self.out_dir, self.staging, now=BASE
        )

        self.assertTrue(fired["retried"])
        self.assertFalse(res.partial)
        published = res.path.read_text(encoding="utf-8")
        self.assertIn("fresh terminal content", published)
        self.assertNotIn("[TRANSCRIPTION FAILED (audio retained)]", published)
        row = self._row(sid)
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["partial"], 0)

    # -- SAT-G5: byte-for-byte golden -----------------------------------------

    def test_sat_g5_byte_format_matches_golden(self):
        sid = self._session(user_title="Team Sync", language="en",
                            model="whisper-large-v3")
        seg0 = self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0,
                             '[[0,5,"Hello everyone.","en"],'
                             '[5,12,"Let us begin the sync.","en"]]')
        self._marker(sid, seg0, wall_offset_s=8, audio_offset_s=8.0)
        # rotation continuation: same source, zero gap
        self._segment(sid, 1, "mic", "transcribed", 30, 60, 30.0,
                      '[[0,8,"First topic is the roadmap.","en"]]')
        # pause (240 s gap) + source switch to omi
        self._segment(sid, 2, "omi", "transcribed", 300, 320, 20.0,
                      '[[0,10,"Switching to the omi pendant now.","en"]]')
        # failed omi segment (audio retained), same source -> no switch line
        self._segment(sid, 3, "omi", "failed", 320, 335, 15.0)

        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        produced = res.path.read_bytes()
        golden = (FIXTURES / "publish_golden_g5.md").read_bytes()
        self.assertEqual(produced, golden)
        self.assertTrue(res.partial)  # the failed segment makes it partial


if __name__ == "__main__":
    unittest.main()


# ===========================================================================
# FR-61: a transcript accounts for every terminal segment of its session
# ===========================================================================


def _withheld(seq, status, duration_s, reason, retained=True, source="omi_offline"):
    return Withheld(
        seq=seq, source=source, status=status,
        duration_s=duration_s, reason=reason, retained=retained,
    )


class RenderWithheldTests(unittest.TestCase):
    """The structural line itself, in isolation."""

    def test_gated_line_names_reason_quarantine_and_length(self):
        line = _withheld(1, "gated", 290.0, "junk_gate")
        self.assertEqual(
            render_withheld(line),
            "[QUARANTINED: junk_gate (audio retained in the gated quarantine, 290s)]",
        )

    def test_discarded_line_uses_its_own_verb(self):
        self.assertEqual(
            render_withheld(_withheld(2, "discarded", 12.0, "micro_discard", retained=False)),
            "[DISCARDED: micro_discard (audio not retained, 12s)]",
        )

    def test_sub_second_length_does_not_round_to_zero(self):
        # A micro-discard is BY DEFINITION sub-second, so rounding its length to "0s"
        # would erase the one number the line exists to report.
        self.assertIn("0.4s", render_withheld(
            _withheld(2, "discarded", 0.4, "micro_discard", retained=False)))

    def test_retention_is_reported_not_assumed(self):
        # Status 'gated' does NOT imply the audio survives: the 7-day purge, an operator
        # delete and a failed quarantine copy all leave the row saying gated.
        self.assertIn("audio no longer present", render_withheld(
            _withheld(1, "gated", 60.0, "junk_gate", retained=False)))

    def test_missing_reason_degrades_to_the_bare_verb(self):
        self.assertEqual(
            render_withheld(_withheld(1, "gated", 0, None)),
            "[QUARANTINED (audio retained in the gated quarantine)]",
        )

    def test_nested_brackets_in_the_reason_are_neutralized(self):
        # LOAD-BEARING, not cosmetic. titling strips a LEADING bracket group only up to
        # the FIRST ']', so a nested bracket would leave this line's tail as the first
        # "content" the naming heuristic sees.
        rendered = render_withheld(_withheld(1, "gated", 60.0, "gate [rms] 865.4"))
        self.assertNotIn("]", rendered[:-1])
        self.assertIn("gate (rms) 865.4", rendered)

    def test_a_wholly_withheld_body_never_names_the_transcript(self):
        # The regression this pins: a session whose every segment was quarantined would
        # otherwise take its FILENAME from the quarantine notice.
        body = render_withheld(_withheld(1, "gated", 290.0, "gate [rms] 865.4"))
        self.assertEqual(titling.resolve_title(body).title, titling.FALLBACK_TITLE)


class WithheldPlacementTests(unittest.TestCase):
    """Placement is by seq, and it moves no timestamp."""

    def test_withheld_lines_interleave_by_seq(self):
        segs = [_seg(1, "mic", "transcribed", 0, 10, 10.0, asr=[(0, 5, "one")]),
                _seg(3, "mic", "transcribed", 10, 20, 10.0, asr=[(0, 5, "two")])]
        rebase(segs)
        body = render_body(segs, [_withheld(0, "gated", 60.0, "a"),
                                  _withheld(2, "gated", 60.0, "b"),
                                  _withheld(4, "gated", 60.0, "c")])
        kinds = [ln.split(":")[0].lstrip("[") for ln in body.splitlines()]
        self.assertEqual(
            kinds, ["QUARANTINED", "0", "QUARANTINED", "0", "QUARANTINED"])

    def test_withheld_segments_move_no_timestamp(self):
        segs = [_seg(1, "mic", "transcribed", 0, 10, 10.0, asr=[(0, 5, "one")]),
                _seg(2, "mic", "transcribed", 10, 20, 10.0, asr=[(0, 5, "two")])]
        rebase(segs)
        without = render_body(segs)
        rebase(segs)
        with_withheld = render_body(segs, [_withheld(0, "gated", 600.0, "a")])
        content_without = [ln for ln in without.splitlines() if ln.startswith("[0:")]
        content_with = [ln for ln in with_withheld.splitlines() if ln.startswith("[0:")]
        self.assertEqual(content_without, content_with)
        self.assertEqual(total_duration(segs), 20.0)

    def test_withheld_line_precedes_the_transition_lines_of_the_segment_after_it(self):
        # [PAUSED] / [SOURCE] describe the transition INTO the following segment, so a
        # withheld span that came FIRST must be printed before them, not after.
        segs = [_seg(1, "mic", "transcribed", 0, 10, 10.0, asr=[(0, 5, "one")]),
                _seg(3, "omi", "transcribed", 200, 210, 10.0, asr=[(0, 5, "two")])]
        rebase(segs)
        lines = render_body(segs, [_withheld(2, "gated", 60.0, "a")]).splitlines()
        self.assertEqual(lines[1], "[QUARANTINED: a (audio retained in the gated quarantine, 60s)]")
        self.assertEqual(lines[2], "[PAUSED]")
        self.assertEqual(lines[3], "[SOURCE omi]")

    def test_no_withheld_renders_byte_identical_to_before(self):
        segs = [_seg(1, "mic", "transcribed", 0, 10, 10.0, asr=[(0, 5, "one")])]
        rebase(segs)
        self.assertEqual(render_body(segs, []), render_body(segs))


class WithheldFrontmatterTests(unittest.TestCase):
    def test_counts_appear_after_segments_when_nonzero(self):
        fm = build_frontmatter(
            "2026-07-14T09:00:00+00:00", 0.0, None, None, None, [], 0,
            quarantined=2, discarded=1,
        )
        lines = [ln for ln in fm.splitlines() if ln and ":" in ln]
        i = lines.index("segments: 0")
        self.assertEqual(lines[i + 1], "quarantined: 2")
        self.assertEqual(lines[i + 2], "discarded: 1")

    def test_keys_are_absent_when_zero_so_existing_transcripts_are_unchanged(self):
        # Every transcript that withheld nothing must be byte-identical to pre-FR-61
        # output, so no existing parser meets a key it has to learn.
        before = build_frontmatter(
            "2026-07-14T09:00:00+00:00", 95.0, "en", "m", "T", ["mic"], 4)
        after = build_frontmatter(
            "2026-07-14T09:00:00+00:00", 95.0, "en", "m", "T", ["mic"], 4,
            quarantined=0, discarded=0)
        self.assertEqual(before, after)
        self.assertNotIn("quarantined:", after)


class WithheldPublishSessionTests(_PublishStoreCase):
    """End to end, against the real store."""

    def _withheld_segment(self, session_id, seq, status, duration_s, *,
                          reason=None, media_path=None, source="omi_offline"):
        # withheld_reason, because that is what every production withholding path writes.
        # The earlier fixture wrote `error` for gated and `end_reason` for discarded, which
        # matched the code under test and matched NEITHER writer -- so the mainline FR-61
        # assertions passed while production rendered no reason at all.
        self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, "
            "ended_at, duration_s, start_reason, media_path, withheld_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (session_id, seq, source, status, _iso(0), _iso(duration_s), duration_s,
             "offline_drain", media_path, reason),
        )

    def _published_text(self, sid):
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        return res.path.read_text()

    def test_a_wholly_quarantined_session_says_so_instead_of_publishing_empty(self):
        # THE 2026-07-31 REGRESSION. A 290 s real conversation was quarantined and the
        # transcript said segments: 0 with an empty body, so the only conclusion
        # available to a reader was that nothing had been recorded.
        sid = self._session(kind="offline", language=None, model=None)
        held = self.staging / "held.opus"
        held.parent.mkdir(parents=True, exist_ok=True)
        held.write_bytes(b"audio")
        self._withheld_segment(sid, 0, "gated", 290.0, reason="junk_gate",
                               media_path=str(held))
        text = self._published_text(sid)
        self.assertIn("segments: 0", text)
        self.assertIn("quarantined: 1", text)
        self.assertIn("QUARANTINED: junk_gate", text)
        self.assertIn("290s", text)
        self.assertNotEqual(text.strip().splitlines()[-1], "---")

    def test_retention_reflects_the_filesystem_not_the_status(self):
        sid = self._session(kind="offline", language=None, model=None)
        self._withheld_segment(sid, 0, "gated", 60.0, reason="junk_gate",
                               media_path=str(self.staging / "purged.opus"))
        self.assertIn("audio no longer present", self._published_text(sid))

    def test_a_partly_quarantined_session_keeps_its_content_and_names_the_gap(self):
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"hello","en"]]')
        self._withheld_segment(sid, 1, "gated", 60.0, reason="standby_ambient",
                               media_path=None)
        text = self._published_text(sid)
        self.assertIn("[0:00:00 - 0:00:05] hello", text)
        self.assertIn("QUARANTINED: standby_ambient", text)
        self.assertIn("segments: 1", text)
        self.assertIn("quarantined: 1", text)
        # The withheld span contributes no duration: 30 s of audio, not 90 s.
        self.assertIn("- Duration: 30s", text)

    def test_a_session_with_nothing_withheld_gains_no_new_keys(self):
        sid = self._session(user_title="Notes")
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"hello","en"]]')
        text = self._published_text(sid)
        self.assertNotIn("quarantined:", text)
        self.assertNotIn("discarded:", text)

    def test_a_recovered_truncated_pull_says_so_in_its_transcript(self):
        # FR-60 obligation 3: the operator recovery stamps incomplete_reason, and the reader
        # has to be told the recording stops early rather than discovering it.
        sid = self._session(kind="offline")
        self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at, "
            "duration_s, start_reason, asr_segments, incomplete_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, 0, "omi_offline", "transcribed", _iso(0), _iso(30), 30.0,
             "offline_drain", '[[0,5,"the deposit is four thousand","en"]]',
             "truncated pull recovered by operator: 1587960 of 1642520 bytes"),
        )
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        text = res.path.read_text()
        self.assertIn("[truncated pull recovered by operator: 1587960 of 1642520 bytes]", text)
        self.assertIn("the deposit is four thousand", text)
        # The same fact, machine-readable. A truncated session must never publish as
        # complete just because its words transcribed cleanly.
        self.assertTrue(res.partial)
        self.assertEqual(self._row(sid)["partial"], 1)

    def test_a_note_never_names_the_transcript(self):
        sid = self._session(kind="offline")
        self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at, "
            "duration_s, start_reason, asr_segments, incomplete_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, 0, "omi_offline", "transcribed", _iso(0), _iso(30), 30.0,
             "offline_drain", '[[0,5,"","en"]]', "truncated [pull] recovered"),
        )
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertNotIn("truncated", res.path.name)
        self.assertIn("[truncated (pull) recovered]", res.path.read_text())

    def test_an_existing_error_on_a_healthy_segment_changes_nothing(self):
        # THE CODEX FINDING. `controller` stamps error='input_overflow xN' and
        # `device_controller` stamps 'opus_decode_failed xN' on segments that go on to
        # transcribe successfully, and the transcribed transition clears neither. The
        # first version of this rule read `error`, so republishing any such existing
        # session would have inserted a new structural line into a healthy transcript.
        sid = self._session()
        self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at, "
            "duration_s, start_reason, asr_segments, error) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, 0, "mic", "transcribed", _iso(0), _iso(30), 30.0, "user_start",
             '[[0,5,"hello","en"]]', "input_overflow x3"),
        )
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        text = res.path.read_text()
        self.assertNotIn("input_overflow", text)
        self.assertFalse(res.partial)          # a recoverable overflow is not incompleteness
        self.assertEqual(text.strip().splitlines()[-1], "[0:00:00 - 0:00:05] hello")

    def test_a_failed_segment_keeps_exactly_its_existing_line(self):
        # Scoping check: a failed segment does not grow a second line.
        sid = self._session()
        self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at, "
            "duration_s, start_reason, error) VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, 0, "mic", "failed", _iso(0), _iso(30), 30.0, "user_start", "decoder exploded"),
        )
        text = self._published_text(sid)
        self.assertIn("[TRANSCRIPTION FAILED (audio retained)]", text)
        self.assertNotIn("decoder exploded", text)

    def test_a_truncated_recording_stays_partial_after_the_junk_gate_moves_it(self):
        # THE SECOND CODEX ROUND. Operator recovery creates a `captured` segment carrying
        # incomplete_reason; the junk gate can then move it to `gated`, which the
        # projection excludes. Computing completeness from the projection alone published
        # that session partial=0 -- a session asserting a wholeness nobody established.
        sid = self._session(kind="offline", language=None, model=None)
        self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at, "
            "duration_s, start_reason, incomplete_reason, withheld_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, 0, "omi_offline", "gated", _iso(0), _iso(30), 30.0, "offline_drain",
             "truncated pull recovered by operator: 1587960 of 1642520 bytes",
             "low audio energy: max windowed RMS 100 at or below 600"),
        )
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertTrue(res.partial)
        self.assertEqual(self._row(sid)["partial"], 1)
        text = res.path.read_text()
        # And the disclosure survives the transition rather than being replaced by the
        # quarantine notice.
        self.assertIn("QUARANTINED: low audio energy", text)
        self.assertIn("truncated pull recovered by operator", text)

    def test_a_discarded_segment_still_sets_partial(self):
        # Renamed 2026-08-31 on the review gate. The old name and comment claimed the
        # code queries every segment through a backstop; that backstop was deliberately
        # removed as unreachable, and this passes via the withheld list because
        # `discarded` is in _WITHHELD_STATUSES. A green test asserting an unimplemented
        # safety property is worse than no test.
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"hi","en"]]')
        self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at, "
            "duration_s, start_reason, incomplete_reason) VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, 1, "omi_offline", "discarded", _iso(30), _iso(31), 0.4, "offline_drain",
             "truncated pull recovered by operator"),
        )
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertTrue(res.partial)

    def test_gated_segments_still_do_not_block_publication(self):
        # The allowlist rule this must not disturb: gated/discarded are terminal, so
        # they never make publish refuse the way an in-flight segment does.
        sid = self._session()
        self._segment(sid, 0, "mic", "transcribed", 0, 30, 30.0, '[[0,5,"hi","en"]]')
        self._withheld_segment(sid, 1, "discarded", 0.4, reason="micro_discard")
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)
        self.assertEqual(self._row(sid)["status"], "published")
        self.assertIn("DISCARDED: micro_discard", res.path.read_text())
