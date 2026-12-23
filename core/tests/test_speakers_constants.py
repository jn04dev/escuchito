"""The speaker step's fixed values (SPK-14, the entity rules of spec section 2, OD-5).

Each expected value is copied from the spec's text, not from the module: a changed value
is a question for the coordinator and must be measured again on the kept format (SAT-35).
One value is a setting's default instead: the clustering threshold, the setting
``speaker_threshold`` (SPK-14 in spec revision 5, the SPK-T ruling of 2026-11-23).
"""
import unittest

from escuchito_core.speakers import constants as c


class Spk14ValuesTests(unittest.TestCase):
    def test_pieces_and_clustering(self):
        self.assertEqual(c.PIECE_S, 600.0)            # fixed 600-second stretches, no overlap
        # The setting speaker_threshold: default 0.8, from 0.7 to 1.1 (SPK-14, revision 5).
        self.assertEqual(c.CLUSTER_THRESHOLD, 0.8)    # clustering threshold 0.8 ...
        self.assertEqual((c.CLUSTER_THRESHOLD_MIN, c.CLUSTER_THRESHOLD_MAX), (0.7, 1.1))
        self.assertEqual(c.NUM_CLUSTERS, -1)          # ... with no speaker count given
        self.assertEqual(c.MIN_DURATION_ON, 0.3)
        self.assertEqual(c.MIN_DURATION_OFF, 0.5)

    def test_piece_voiceprints(self):
        self.assertEqual(c.PIECE_VOICEPRINT_MIN_S, 1.0)   # at least 1 s of solo speech
        self.assertEqual(c.VOICEPRINT_MAX_S, 60.0)        # from up to 60 s of it
        self.assertEqual(c.SOLO_SPAN_MIN_S, 0.5)          # solo stretches under 0.5 s dropped
        self.assertEqual(c.VOICEPRINT_WINDOW_S, 10.0)     # embeddings of 10-second windows
        self.assertEqual(c.LAST_WINDOW_MIN_S, 2.0)        # a last window under 2 s dropped

    def test_the_repair(self):
        self.assertEqual(c.FOLD_UNDER_S, 5.0)        # fold a speaker with under 5 s
        self.assertEqual(c.MERGE_SIMILARITY, 0.5)    # merge at 0.5
        self.assertEqual(c.LINK_SIMILARITY, 0.5)     # link at 0.5
        self.assertEqual((c.LABELLER_MERGE_SIMILARITY, c.LABELLER_LINK_SIMILARITY), (0.80, 0.60))


class SuggestionAndBoundaryTests(unittest.TestCase):
    def test_the_suggestion_rule(self):
        self.assertEqual(c.SUGGEST_MIN_SCORE, 0.46)
        self.assertEqual(c.SUGGEST_MIN_MARGIN, 0.38)
        self.assertEqual((c.SUGGEST_HIGH_SCORE, c.SUGGEST_HIGH_MARGIN), (0.70, 0.10))
        self.assertEqual(c.STORED_VOICEPRINT_MIN_S, 20.0)   # 20 to 60 seconds of solo speech
        self.assertEqual(c.WINDOW_AGREE_BELOW, 0.60)
        self.assertEqual(c.STORED_VOICEPRINT_MAX_S, 60.0)

    def test_who_gets_speakers_and_the_queue(self):
        self.assertEqual(c.MIN_SPEECH_LINES_S, 20.0)   # at least 20 seconds of speech lines
        self.assertEqual(c.QUEUE_MIN_TALK_S, 30.0)     # the queue's 30 seconds of talk
        self.assertEqual(c.CLIP_S, 5.0)                # a five-second clip (SPK-5)

    def test_the_models_are_the_catalogue_entries(self):
        # OD-5 and MOD-2: pyannote segmentation 3.0 and 3D-Speaker CAM++, reached only by
        # their catalogue ids through models.store.resolve (plan 6.2, W15).
        self.assertEqual(c.SEGMENTATION_MODEL_ID, "sherpa-onnx-pyannote-segmentation-3-0")
        self.assertEqual(c.VOICEPRINT_MODEL_ID,
                         "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced")


if __name__ == "__main__":
    unittest.main()
