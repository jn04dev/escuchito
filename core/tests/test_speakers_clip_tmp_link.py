"""A link planted at a clip's fallback name refuses the clip, whatever is at its final
name (AUD-7; ``DEFERRED - speakers-engine`` row 13).

``atomic_publish`` falls back to copying into ``.tmp-<name>`` when its replace onto
``<name>`` fails; a link there would take the copy out of the home. With ``<name>`` absent
the replace would succeed, so only the check that ``.tmp-<name>`` is a regular file
(``clips._own_entry``) refuses this case: without it the suite stayed green.
"""
import unittest

from tests._speakers_fakes import SpeakerJobTestCase


class FallbackLinkTests(SpeakerJobTestCase):
    def test_a_link_at_the_fallback_name_with_no_final_entry_refuses_the_clip(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        outside = self.paths.home.parent / "outside.m4a"
        outside.write_bytes(b"not the step's")
        self.paths.clips_dir.mkdir()
        link = self.paths.clips_dir / f".tmp-{sid}-1.m4a"
        link.symlink_to(outside)
        with self.assertLogs("escuchito_core.speakers.job", "ERROR"):
            self.step()
        self.assertEqual(self.store.status(sid)[0], "failed")
        self.assertEqual(self.store.speakers(sid), [])
        self.assertFalse((self.paths.clips_dir / f"{sid}-1.m4a").exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_bytes(), b"not the step's")


if __name__ == "__main__":
    unittest.main()
