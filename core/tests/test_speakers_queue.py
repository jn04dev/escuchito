"""The "Voices to name" queue and Dismiss (SPK-11, SPK-12; spec section 2; SAT-10's queue
part at the core), through ``speakers.queue`` and ``speakers.dismiss``."""
import unittest

from escuchito_core import review

from tests._voices_fakes import VoicesTestCase


class QueueTests(VoicesTestCase):
    def recorded(self, voices, when):
        sid, ids = self.labelled(voices)
        self.conn.execute("UPDATE sessions SET started_at = ? WHERE id = ?", (when, sid))
        return sid, ids

    def queue(self, **params):
        return [(v["session_id"], v["label"]) for v in self.call("speakers.queue", params or None)["voices"]]

    def test_unnamed_voices_with_thirty_seconds_are_listed_newest_recording_first(self):
        old, _ = self.recorded([[(0, 30)], [(30, 59.5)]], "2026-11-01T09:00:00+00:00")
        new, (_, named, _) = self.recorded([[(0, 40)], [(40, 80)], [(80, 120)]], "2026-11-02T09:00:00+00:00")
        self.call("speakers.name", {"speaker_id": named, "name": "Person A"})
        self.assertEqual(self.queue(), [(new, 1), (new, 3), (old, 1)])
        voice = self.call("speakers.queue")["voices"][0]
        self.assertEqual(
            {k: voice[k] for k in ("label", "talk_s", "clip_path", "recorded_at", "suggestion")},
            {"label": 1, "talk_s": 40.0, "clip_path": str(self.paths.clips_dir / f"{new}-1.m4a"),
             "recorded_at": "2026-11-02T09:00:00+00:00", "suggestion": None})

    def test_a_dismissed_voice_leaves_the_queue_and_stays_a_numbered_speaker(self):
        sid, (one, two) = self.recorded([[(0, 40)], [(40, 80)]], "2026-11-02T09:00:00+00:00")
        self.call("speakers.dismiss", {"speaker_id": one})
        self.assertEqual(self.queue(), [(sid, 2)])
        kept = self.speaker(one)
        self.assertEqual((kept["label"], kept["person_id"], kept["dismissed"]), (1, None, 1))
        self.assertEqual(self.turns(one), [(0, 40)])
        self.call("speakers.undo", {"session_id": sid})
        self.assertEqual(self.queue(), [(sid, 1), (sid, 2)])

    def test_merged_voices_and_recordings_in_deleted_are_not_listed(self):
        sid, (one, two, three) = self.recorded([[(0, 20)], [(20, 40)], [(40, 80)]], "2026-11-02T09:00:00+00:00")
        gone, _ = self.recorded([[(0, 40)]], "2026-11-03T09:00:00+00:00")
        self.call("speakers.merge", {"speaker_id": two, "into_speaker_id": one})
        review.update(self.conn, gone, {"deleted": True})
        self.assertEqual(self.queue(), [(sid, 1), (sid, 3)])

    def test_the_queue_comes_in_pages(self):
        sids = [self.recorded([[(0, 40)]], f"2026-11-0{d}T09:00:00+00:00")[0] for d in (1, 2, 3)]
        page = self.call("speakers.queue", {"limit": 2})
        self.assertEqual(([v["session_id"] for v in page["voices"]], page["total"], page["next_offset"]),
                         ([sids[2], sids[1]], 3, 2))
        page = self.call("speakers.queue", {"limit": 2, "offset": 2})
        self.assertEqual(([v["session_id"] for v in page["voices"]], page["next_offset"]), ([sids[0]], None))
        for params in ({"limit": 0}, {"limit": "2"}, {"offset": -1}, {"limit": 10_000}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("speakers.queue", params)


if __name__ == "__main__":
    unittest.main()
