#!/bin/bash
# Second half of the speaker runs, one heavy job at a time (escuchito #17):
# voiceprint pilot, reference voiceprints, memo-1 and meeting-1 runs, head-count runs,
# candidate-sourced voiceprints. Every job under measure.py (nice -n 10, 4096 MB cap).
set -u
P=${RESEARCH_PROBE_DIR:?set RESEARCH_PROBE_DIR (README.md)}
: "${RESEARCH_FIELD_DIR:?set RESEARCH_FIELD_DIR (README.md)}"  # the field jobs, checked before any job
R=$P/results/speaker
H=$(cd "$(dirname "$0")" && pwd)   # this folder
MEASURE=$H/../engine/measure.py
PY=$P/venv/bin/python
Q=$H/spk_run_queue.sh
export HF_HUB_OFFLINE=1 KILL_MB=4096 LINK_EMB=3ds
mkdir -p "$R/voiceprints" "$R/voiceprints-pilot"

vp() {  # vp NAME LABEL OUT [--turns RAW]
  local name=$1 label=$2 out=$3; shift 3
  echo "$(date +%T) start voiceprints $name load: $(uptime | sed 's/.*averages: //')" >> "$R/progress.log"
  "$PY" -I "$MEASURE" "$R/meta/voiceprints.$name.json" --kill-above-mb "$KILL_MB" -- \
      "$PY" -I "$H/spk_voiceprints.py" "$label" "$out" "$@" > "$R/logs/voiceprints.$name.log" 2>&1
  echo "$(date +%T) end   voiceprints $name $(tail -1 "$R/logs/voiceprints.$name.log")" >> "$R/progress.log"
}

vp pilot pilot "$R/voiceprints-pilot/pilot.json"
vp field-B field-B "$R/voiceprints/field-B.json"
vp field-A field-A "$R/voiceprints/field-A.json"
/bin/bash "$Q" S-sort:memo-1 S-pya-3ds:memo-1 S-pya-tit:memo-1 \
             S-sort:meeting-1 S-pya-3ds:meeting-1:p30 S-pya-tit:meeting-1:p30 \
             S-pya-3ds:field-B:n3p30 S-pya-3ds:field-A:n2p30
vp memo-1 memo-1 "$R/voiceprints/memo-1.json" --turns "$R/raw/S-pya-3ds/memo-1.json"
vp meeting-1 meeting-1 "$R/voiceprints/meeting-1.json" --turns "$R/raw/S-sort/meeting-1.json"
echo "$(date +%T) chain2 done" >> "$R/progress.log"
