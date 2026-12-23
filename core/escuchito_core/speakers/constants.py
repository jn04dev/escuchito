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

from ..models.store import DIARIZATION_MODEL_ID, SEGMENTATION_MODEL_ID, VOICEPRINT_MODEL_ID

# -- Step 1: each piece labelled by itself (SPK-14) --------------------------------------
# By Nemotron 3 Diarization (``labeller``) since 2026-12-23, at the owner's request. The
# sherpa-onnx pipeline of #17 labels a piece when that model is not installed or does not
# load, and one with more than ``LABELLER_MAX_SPEAKERS`` people, which is all the model can
# tell apart. The clustering threshold and the setting that holds it are the pipeline's.
LABELLER_MAX_SPEAKERS = 8
LABELLER_THREADS = 4      # for the part of the model that runs on the processor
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
# The same two for a piece Nemotron 3 labelled. The two above mend the pipeline, which often
# makes two speakers of one person; Nemotron 3 seldom does, and there they joined different
# people. On 24 mixes of 2 to 5 voices (2026-12-23), 0.5 gave 10.5 % of the speech to the
# wrong person and lost 10 people, 0.80 gave 2.7 % and lost 2, and so did no merging at
# all. Across pieces of 14 more, one person was at least 0.79 alike and two people at
# most 0.65; linking at 0.55 to 0.75 made no mistake, and at 0.5 it lost 2 people.
LABELLER_MERGE_SIMILARITY = 0.80
LABELLER_LINK_SIMILARITY = 0.60

# -- The name-suggestion rule (spec section 2, SPK-10, OD-5; read by lane L12) -----------
# A name is offered when either pair passes: a clear lead, or a score that is high by itself.
# The first pair alone left out most known voices, as people of one language and microphone
# are often within 0.38 of each other. On 1,000 speeches of 388 people (VoxPopuli, with a
# room, noise and the kept-audio format added; 2026-12-23), it offered the right name for 10
# to 21 in 100 known voices, and both together for 97 to 100, with a wrong name offered for 2
# to 5 in 100 strangers. An offer names nobody until the user takes it.
SUGGEST_MIN_SCORE = 0.46        # the best person's cosine similarity
SUGGEST_MIN_MARGIN = 0.38       # over the second-best person
SUGGEST_HIGH_SCORE = 0.70       # or this similar (always needed with one person known) ...
SUGGEST_HIGH_MARGIN = 0.10      # ... with this lead
# A stored or compared voiceprint: this much of the speaker's speech with nobody else
# speaking. In the same study 20 s found 99.5 in 100 known voices with 1 in 1,000 strangers
# wrong, as good as 30 s or 60 s, and 10 s found 95; and 20 s from each of three recordings
# did better (98.9) than 60 s from one (93.4): variety counts for more than length.
STORED_VOICEPRINT_MIN_S = 20.0
STORED_VOICEPRINT_MAX_S = 60.0
# A 10-second window this unlike the rest of its voiceprint's is left out while more than half
# remain: it is likely someone else, given to this speaker by mistake. With one window of six
# wrong, this found 97 in 100 again instead of 92; with none wrong it changed nothing.
WINDOW_AGREE_BELOW = 0.60

# Raised when a change to the rules here or in ``profile``, ``suggest`` or ``auto_match`` should
# have every voice compared again: it is part of what a check is recorded against.
VOICE_RULE = 2

# -- A person's voice profile (v1.3; ``profile``) -----------------------------------------
# Measured leave-one-recording-out on a real store of 139 voiceprints of 19 people
# (2026-12-16): a talk-weighted, outlier-trimmed centroid ranked the right person first in
# 130 of 133 trials (the best single voiceprint: 129) and pulled the highest score an
# unenrolled voice reached from 0.862 to 0.859. Voiceprints from speakers with under 120 s
# of talk agreed less with the rest of their person's (median 0.80 against 0.88).
PROFILE_WEIGHT_TALK_S = 300.0   # a voiceprint's weight is its speaker's talk over this ...
PROFILE_WEIGHT_FLOOR = 0.25     # ... clipped to this floor and to 1
PROFILE_TRIM_MIN_PRINTS = 4     # with this many voiceprints a person's outliers are left out:
PROFILE_TRIM_BELOW = 0.60       # one this far from the rest of the person's (leave-one-out)
PROFILE_KEEP_AT_LEAST = 3       # unless fewer than this would be left
# The size limit: a profile is made of the voiceprints of this many recordings, the newest that
# agree. In the study above a profile stopped improving after 5 to 7 recordings, so nothing is
# lost, and one voice, microphone or room of years ago stops counting. None is deleted.
PROFILE_MAX_RECORDINGS = 20

# -- Auto-matching a voice to a person (v1.3, opt-in ``auto_approve_speakers``) -------------
# Every gate must pass. On the same store, at these values, 56 of 133 known voices would
# have been matched and none wrongly, in 272 trials (133 known voices, 139 voices of people
# left out of the store); the highest score a wrong person reached was 0.859, so 0.88 holds
# a 0.02 buffer. Zero seen in 272 trials still allows a rate of up to about 1 in 90 (the rule
# of three), so every auto-match can be undone in one click, and none feeds a voiceprint.
#
# MATURITY. How well a person's voice is known is the second measure: a profile of 1 or 2
# recordings names nobody, and a mature one needs a little less similarity. In the study
# (see "The name-suggestion rule") the highest score of a stranger was about the same for
# profiles of any size (0.84 to 0.865), while known voices scored higher the more recordings
# there were: at 0.88, 57 in 100 were named from 1 recording, 90 from 3 and 95 from 10. At
# 0.86 a mature profile names 99, and no stranger was named, in 134,000 trials. Lower gains
# almost nothing and passes the 0.859 a wrong person reached on the real store.
AUTO_MIN_SCORE = 0.88      # the best person's profile score
AUTO_MIN_SCORE_MATURE = 0.86   # and with a mature profile: MATURE_RECORDINGS or more
MATURE_RECORDINGS = 10
AUTO_MIN_MARGIN = 0.15     # over the second-best person's (passed with one person)
AUTO_MIN_SESSIONS = 3      # the person's kept voiceprints come from this many recordings
AUTO_MIN_TALK_S = 60.0     # the speaker's talk in its recording
AUTO_MIN_SPEECH_S = 30.0   # solo speech in the voice's own voiceprint

# -- Who gets speakers, the queue and the clip (spec section 2, SPK-5) -------------------
MIN_SPEECH_LINES_S = 20.0   # a recording needs this much speech in its lines
QUEUE_MIN_TALK_S = 30.0     # "Voices to name" lists speakers with this much talk
CLIP_S = 5.0                # each speaker's clip

# -- The measured set-up (not SPK-14 values, but what #17 ran with) ----------------------
SAMPLE_RATE = 16000   # the models take 16 kHz mono
# ONNX Runtime threads per model. #17 ran 4; one gives the same labels for about a third of
# the processor time (2026-12-23), and leaves the other cores to whatever the user is doing.
NUM_THREADS = 1
# How far the pipeline moves its 10-second window each time, as a share of the window. #17
# ran sherpa-onnx's 0.1; at 0.3 a piece takes a third of the time, and its total error on
# five recordings was within 2 points of 0.1's, better on two and worse on three.
SEGMENTATION_WINDOW_SHIFT = 0.3

# The speaker models, by their catalogue ids (MOD-2, lane L06's catalogue):
# ``DIARIZATION_MODEL_ID``, ``SEGMENTATION_MODEL_ID`` and ``VOICEPRINT_MODEL_ID``, imported above from
# ``models.store``, which defines them once (R28). The step reaches them only through
# ``models.store.resolve`` (plan 6.2, W15); the segmentation entry resolves to the
# archive's ``model.onnx``, not its 8-bit file.
