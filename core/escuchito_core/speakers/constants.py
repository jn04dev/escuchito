"""Every fixed value of the speaker step and of the name-suggestion rule (SPK-14, OD-5).

These are constants, not settings, with one exception: the clustering threshold is the
setting ``speaker_threshold`` (SPK-14 in spec revision 5, the SPK-T ruling of 2026-11-23).
``CLUSTER_THRESHOLD`` is its default, written only here (``settings.Settings`` takes it
from here), and ``CLUSTER_THRESHOLD_MIN`` and ``CLUSTER_THRESHOLD_MAX`` bound what
``settings.validate`` accepts. The step reads the setting before it claims each job and
builds that job's pipeline with it (``job.reconcile_step``, ``diarize.SpeakerModels.load``).
The values come from the speaker test of issue #17 (round 2, reference code under
``build/research/speaker/``: ``spk_pieces.py`` and ``spk_round2.py``). A changed value
must be measured again on the kept audio format (SPK-15, SAT-35), so a change here is a
question for the coordinator, never an edit in passing. Lane L11 writes this module
whole; lane L12 reads the suggestion values and does not edit it.
"""
from __future__ import annotations

from ..models.store import SEGMENTATION_MODEL_ID, VOICEPRINT_MODEL_ID

# -- Step 1: each piece labelled by itself by the sherpa-onnx pipeline (SPK-14) ---------
PIECE_S = 600.0           # fixed 600-second stretches of the recording, no overlap
# The clustering threshold is the setting ``speaker_threshold``; this is its default (SAT-11
# and SAT-35 run at it). #17 measured 1.0, which joined distinct `say` voices (SAT-11 gave 4
# of 8); 0.8 kept eight. The setting takes 0.7 to 1.1, the range round 2 of #17 swept.
CLUSTER_THRESHOLD = 0.8   # the clustering threshold's default ...
CLUSTER_THRESHOLD_MIN = 0.7
CLUSTER_THRESHOLD_MAX = 1.1
NUM_CLUSTERS = -1         # ... with no speaker count given
MIN_DURATION_ON = 0.3     # seconds
MIN_DURATION_OFF = 0.5    # seconds

# -- Step 2: one piece voiceprint per speaker of a piece (SPK-14) ------------------------
PIECE_VOICEPRINT_MIN_S = 1.0   # a speaker needs this much solo speech in the piece
VOICEPRINT_MAX_S = 60.0        # a voiceprint uses up to this much solo speech
SOLO_SPAN_MIN_S = 0.5          # solo stretches shorter than this are dropped
VOICEPRINT_WINDOW_S = 10.0     # the unit-length mean of the embeddings of these windows
LAST_WINDOW_MIN_S = 2.0        # a last window shorter than this is dropped, unless alone

# -- Steps 3 to 5: the repair and the link across pieces (SPK-14) ------------------------
FOLD_UNDER_S = 5.0        # a speaker with less speech in its piece is folded
MERGE_SIMILARITY = 0.5    # speakers of one piece this similar are merged
LINK_SIMILARITY = 0.5     # a speaker links to an earlier one this similar, one to one

# -- The name-suggestion rule (spec section 2, SPK-10, OD-5; read by lane L12) -----------
SUGGEST_MIN_SCORE = 0.46        # the best person's cosine similarity
SUGGEST_MIN_MARGIN = 0.38       # over the second-best person (passed with one person)
STORED_VOICEPRINT_MIN_S = 30.0  # a stored or compared voiceprint: 30 to 60 seconds of
STORED_VOICEPRINT_MAX_S = 60.0  # the speaker's speech with nobody else speaking

# -- Who gets speakers, the queue and the clip (spec section 2, SPK-5) -------------------
MIN_SPEECH_LINES_S = 20.0   # a recording needs this much speech in its lines
QUEUE_MIN_TALK_S = 30.0     # "Voices to name" lists speakers with this much talk
CLIP_S = 5.0                # each speaker's clip

# -- The measured set-up (not SPK-14 values, but what #17 ran with) ----------------------
SAMPLE_RATE = 16000   # the models take 16 kHz mono
NUM_THREADS = 4       # ONNX Runtime threads per model, as in #17

# The two speaker models, by their catalogue ids (MOD-2, lane L06's catalogue):
# ``SEGMENTATION_MODEL_ID`` and ``VOICEPRINT_MODEL_ID``, imported above from
# ``models.store``, which defines them once (R28). The step reaches them only through
# ``models.store.resolve`` (plan 6.2, W15); the segmentation entry resolves to the
# archive's ``model.onnx``, not its 8-bit file.
