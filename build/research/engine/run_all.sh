#!/bin/bash
# Full runs, strictly one job at a time, in the brief's order:
#   P-auto (4 recordings), P-en (field-B, memo-1), W-gguf (4 recordings), W-mlx (4 recordings),
#   then the language-ID model over field-B and memo-1.
# Every job runs under measure.py (nice -n 10, footprint sampling, load average).
# field-A is first tried whole in one call, stopped if its footprint passes 2 GB;
# if that fails or is stopped it is rerun in 30-minute pieces.
# Usage: run_all.sh [ENGINE ...]   (default: all four engines, then langid)
set -u
export HF_HUB_OFFLINE=1
# Local inputs come from the environment (README.md); none of them is committed.
P=${RESEARCH_PROBE_DIR:?set RESEARCH_PROBE_DIR (README.md)}
R=$P/results/engine
H=$(cd "$(dirname "$0")" && pwd)   # this folder
PY=$P/venv/bin/python
WHISPER=$P/models/whisper-large-v3-turbo-Q8_0/whisper-large-v3-turbo-Q8_0.gguf
LANGID=$P/models/lang-id-voxlingua107-ecapa-Q8_0/lang-id-voxlingua107-ecapa-Q8_0.gguf
ENGINES=${*:-P-auto P-en W-gguf W-mlx langid}

# Each engine needs only the inputs of the recordings it runs; all are checked before the
# first job, so a missing one stops the run at once rather than after hours of jobs.
need() {
  for name in "$@"; do
    [ -n "${!name:-}" ] || { echo "run_all.sh: set $name (README.md)" >&2; exit 1; }
  done
}
for e in $ENGINES; do
  case $e in
    P-auto|W-gguf) need RESEARCH_FIELD_DIR RESEARCH_MEETING_WAV RESEARCH_MEMO_WAV ;;
    P-en|langid)   need RESEARCH_FIELD_DIR RESEARCH_MEMO_WAV ;;
    W-mlx)         need RESEARCH_APP_PYTHON RESEARCH_APP_SRC RESEARCH_FIELD_DIR RESEARCH_MEETING_WAV RESEARCH_MEMO_WAV ;;
  esac
  case $e in P-*) PARAKEET=$(cat "$R/parakeet_path.txt") || exit 1 ;; esac
done
APPPY=${RESEARCH_APP_PYTHON:-}
SRC=${RESEARCH_APP_SRC:-}
V=${RESEARCH_FIELD_DIR:-}
MEETING_WAV=${RESEARCH_MEETING_WAV:-}
MEMO_WAV=${RESEARCH_MEMO_WAV:-}

audio_for() {
  case $1 in
    field-A) echo "$V/session-A/session-A.wav" ;;
    field-B) echo "$V/session-B/session-B.wav" ;;
    meeting-1) echo "$MEETING_WAV" ;;
    memo-1) echo "$MEMO_WAV" ;;
  esac
}

# job ENGINE LABEL TAG [measure options --] COMMAND...
job() {
  local engine=$1 label=$2 tag=$3; shift 3
  echo "$(date '+%H:%M:%S') start $engine $label $tag" >> "$R/progress.log"
  "$PY" -I "$H/measure.py" "$R/meta/$engine.$label$tag.json" "$@" \
    > "$R/logs/$engine.$label$tag.stdout.log" 2> "$R/logs/$engine.$label$tag.stderr.log"
  local rc=$?
  echo "$(date '+%H:%M:%S') end   $engine $label $tag rc=$rc $(tail -1 "$R/logs/$engine.$label$tag.stdout.log")" >> "$R/progress.log"
  return $rc
}

tcpp() {  # tcpp ENGINE MODEL LABEL [runner options]
  local engine=$1 model=$2 label=$3; shift 3
  local wav; wav=$(audio_for "$label")
  if [ "$label" = field-A ]; then
    job "$engine" "$label" .whole --kill-above-mb 2048 -- \
      "$PY" -I "$H/run_tcpp.py" "$model" "$wav" "$R/raw/$engine/field-A.whole.json" "$@" \
    || job "$engine" "$label" .pieces -- \
      "$PY" -I "$H/run_tcpp.py" "$model" "$wav" "$R/raw/$engine/field-A.json" --piece-min 30 "$@"
    [ -f "$R/raw/$engine/field-A.json" ] || cp "$R/raw/$engine/field-A.whole.json" "$R/raw/$engine/field-A.json"
  else
    job "$engine" "$label" "" -- "$PY" -I "$H/run_tcpp.py" "$model" "$wav" "$R/raw/$engine/$label.json" "$@"
  fi
}

for e in $ENGINES; do
  case $e in
    P-auto) for l in field-A field-B meeting-1 memo-1; do tcpp P-auto "$PARAKEET" $l; done ;;
    P-en)   for l in field-B memo-1; do tcpp P-en "$PARAKEET" $l --language en; done ;;
    W-gguf) for l in field-A field-B meeting-1 memo-1; do tcpp W-gguf "$WHISPER" $l; done ;;
    W-mlx)  for l in field-A field-B meeting-1 memo-1; do
              job W-mlx $l "" -- "$APPPY" -I -B "$H/run_mlx.py" "$SRC" "$(audio_for $l)" "$R/raw/W-mlx/$l.json"
            done ;;
    langid) for l in field-B memo-1; do
              job langid $l "" -- "$PY" -I "$H/run_langid.py" "$LANGID" "$(audio_for $l)" "$R/raw/langid/$l.json"
            done ;;
  esac
done
echo "$(date '+%H:%M:%S') ALL DONE" >> "$R/progress.log"
