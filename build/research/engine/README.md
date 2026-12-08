# Speech engine comparison (issue #16)

These scripts measured whether Parakeet Ultra, run through `transcribe.cpp`, matches Whisper large-v3-turbo on the owner's real recordings. SAT-3 cites this comparison. The scripts are kept here as a record of what was run. Their outputs, logs and every transcript stay on the owner's Mac and are not committed.

## What was compared

| Engine | What it is |
|---|---|
| `P-auto` | Parakeet Ultra Q8_0 through `transcribe.cpp`, language detected by the model |
| `P-en` | The same, forced to English (pilot, field-B and memo-1 only) |
| `W-gguf` | Whisper large-v3-turbo Q8_0 through `transcribe.cpp` |
| `W-mlx` | The 0.2.x engine (`mlx_whisper`), called exactly as the app called it |

## What was measured

Each engine was run on each recording, one job at a time under `nice -n 10`. The measures:

1. Speed and peak memory footprint.
2. Long input: one call against 30-minute pieces.
3. Word agreement with the reference, in both directions.
4. A three-way vote between the engines to find likely invented words and likely missed words.
5. Mixed English and Spanish, cross-checked with the language-ID model.
6. Words invented in quiet stretches.
7. Repetition loops and gaps.
8. Timestamp sanity.

Every reference is itself a machine transcript, not ground truth.

## Scripts

| Script | Role |
|---|---|
| `fetch_models.py` | Downloads the test models into `models/` and checks their sha256. The speaker test uses the same models. |
| `caps.py` | Prints what `transcribe.cpp` reports about a model's capabilities. |
| `measure.py` | Runs one job under `nice -n 10` and records wall time, load average and peak footprint (`/usr/bin/footprint`). The speaker scripts use it too. |
| `run_tcpp.py`, `run_mlx.py`, `run_langid.py` | One runner per engine. Each writes a raw JSON result. |
| `run_all.sh` | Runs every job in order. |
| `score.py`, `tables.py` | Score the raw results and write the markdown tables. |
| `show_windows.py` | Prints chosen 30-second windows to the terminal, for reading by eye. It writes nothing. |
| `make_listening.py`, `listening_check.mjs` | Build the blind listening page of 20 clips and check it in a headless browser. |

## Where the inputs live

Nothing below is in the repository. Each script reads its inputs from an argument or from these environment variables:

| Variable | Role |
|---|---|
| `RESEARCH_PROBE_DIR` | The probe's working folder: `models/`, `pilot/`, `results/engine/` and the test `venv/` |
| `RESEARCH_FIELD_DIR` | The field recordings and their WhisperX references: `session-A/`, `session-B/`, `wx2-A/`, `wx2-B/` |
| `RESEARCH_MEETING_WAV`, `RESEARCH_MEMO_WAV` | The meeting-1 and memo-1 audio. Their file names carry a title and a name, so they are given only here. |
| `RESEARCH_MEETING_VTT` | The meeting platform's own transcript of meeting-1, used as its reference |
| `RESEARCH_APP_PYTHON`, `RESEARCH_APP_SRC` | The 0.2.x app's Python environment, and the `core` folder of a read-only export of its source (for `W-mlx`) |
| `RESEARCH_PLAYWRIGHT` | Playwright's `index.mjs`, for `listening_check.mjs` |

A script needs a variable only where it uses it. `run_all.sh` checks, before its first job, the variables of the engines it is asked to run (`langid`, for example, needs `RESEARCH_FIELD_DIR` and `RESEARCH_MEMO_WAV` only). `score.py`, and `show_windows.py` and `make_listening.py` that import it, start without `RESEARCH_FIELD_DIR`; a field recording's path then names the variable when it is opened.

Recordings are referred to only by label: `pilot` (5 minutes cut from field-B), `field-A` and `field-B` (pendant audio), `meeting-1` (an online meeting) and `memo-1` (a phone voice memo).
