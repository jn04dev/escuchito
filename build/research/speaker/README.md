# Speaker labelling and voice matching test (issue #17)

These scripts tested how well two torch-free engines label speakers in the owner's real recordings, and whether a voice named in one recording can be recognised in another. SPK-14 cites this test, and SAT-35 uses its scoring scripts. The scripts are kept here as a record of what was run. Their outputs, logs, voiceprints and the local identity file stay on the owner's Mac and are not committed.

## What was compared

| Candidate | What it is |
|---|---|
| `S-sort` | Sortformer through `transcribe.cpp` (capped at four speakers) |
| `S-pya-wes`, `S-pya-tit`, `S-pya-3ds` | The pyannote-style pipeline through `sherpa-onnx`, one run for each voiceprint model (WeSpeaker CAM++, TitaNet large, 3D-Speaker CAM++) |

## What was measured

1. Labelling against the reference on a 100 ms grid: confusion, missed speech, extra speech, purity and coverage. The same figures are also given candidate against candidate.
2. More than four speakers: meeting-1, and one synthetic recording built from many voices.
3. Label stability over a long recording.
4. Bounded pieces (30 and 10 minutes), with speakers linked across pieces by voiceprint, and peak memory.
5. Voice matching: the spread of similarity scores, the equal-error threshold and a suggestion trial.
6. Pairing turns with the transcript's words and segments.
7. The 5-second naming clip.
8. Speed and peak memory.

The field references come from a WhisperX and pyannote run, so they are machine labels, not ground truth. People appear only as roles (`owner`, `speaker-1`, `speaker-2`, `speaker-3`, `meeting-N`, `tag-N`). Reference labels stay as the reference wrote them.

## The roles

| Role | Meaning |
|---|---|
| `owner` | The pendant's owner, the one person in every recording |
| `speaker-1` | The second person in field-A |
| `speaker-2` | The second person in field-B, who is also in memo-1 and may be in meeting-1 (`spk_vtt.py --speaker-2`) |
| `speaker-3` | The third person in field-B |
| `meeting-N` | Further voices in meeting-1, numbered in order of solo speech |
| `tag-N` | The meeting platform's other voice tags, numbered in order of talk time |

The first run of #17 used older role labels. Before re-running on files from that run, rename each role to the label above with the same meaning, wherever it appears in the local results folder. That covers the keys and values of `identities.json`, the speakers in `ref/meeting-1.json`, and the speaker keys of any voiceprint file built from that reference. The alternative is to rebuild those files with `spk_vtt.py`, `spk_voiceprints.py` and `spk_identify.py`.

The relabel can also change synth-1: `spk_synth.py` sorts the people by role name before its seeded draw, so new labels can give a different recording from the same seed. To compare with the first run, keep that run's local `results/speaker/synth/synth-1.wav` and `synth-1.json` rather than rebuilding them.

## Scripts

| Script | Role |
|---|---|
| `spk_common.py` | Shared code: the recordings table, reference loading, voiceprints and grid scoring. |
| `spk_pieces.py` | The piece loop shared by the two runners. |
| `spk_run_sortformer.py`, `spk_run_pyannote.py` | One runner per candidate. Each writes turns as JSON. |
| `spk_run_queue.sh`, `spk_chain2.sh` | Run jobs one at a time under `../engine/measure.py`. |
| `spk_show.py` | Pilot check: times and scores only, no text. |
| `spk_sweep.py`, `spk_sweep_pieces.py` | Sweep the clustering threshold. |
| `spk_vtt.py` | Turns the meeting platform's VTT transcript into a reference of cue times and roles. Names given with `--owner` or `--speaker-2` are matched and never written out. |
| `spk_voiceprints.py`, `spk_identify.py` | Compute voiceprints per speaker, then work out which label is which role. `spk_identify.py` writes the local `identities.json`, which is not committed. |
| `spk_synth.py` | Builds the synthetic recording with more than four speakers. |
| `spk_kept_convert.sh`, `spk_kept_score.py` | Repeat the voice matching on the stored audio format (HE-AAC 32 kbps). |
| `spk_score.py`, `spk_round2.py`, `spk_tables.py` | Score every measure (round 1, then the round-2 tuning) and write the tables. |

Models come from `../engine/fetch_models.py`.

## Where the inputs live

Nothing below is in the repository. Each script reads its inputs from an argument or from these environment variables:

| Variable or file | Role |
|---|---|
| `RESEARCH_PROBE_DIR` | The probe's working folder: `models/`, `pilot/`, the test `venv/`, `results/engine/raw/` (the engine test's transcripts, used for pairing) and `results/speaker/` (the outputs) |
| `RESEARCH_FIELD_DIR` | The field recordings and their WhisperX references: `session-A/`, `session-B/`, `wx2-A/`, `wx2-B/` |
| `results/speaker/paths.json` | A local file under the probe folder that maps `meeting-1` and `memo-1` to their audio. Their file names carry a title and a name, so they live only in this uncommitted file (`spk_common.py`, `spk_run_queue.sh`). |
| `results/speaker/identities.json` | The local mapping from reference labels to roles, written by `spk_identify.py`. Not committed. |
| The meeting VTT | Given to `spk_vtt.py` as an argument. |

A script needs `RESEARCH_FIELD_DIR` only where it opens a field recording: `spk_common.py` and the scripts that import it start without it (a field recording's path then names the variable), `spk_run_queue.sh` checks it before its first job when a job is a field one, and `spk_chain2.sh`, whose jobs include field ones, checks it at the start. Every script needs `RESEARCH_PROBE_DIR`.
