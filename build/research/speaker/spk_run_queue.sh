#!/bin/bash
# Run speaker jobs one at a time, each under measure.py (nice -n 10, footprint, wall time,
# stop above $KILL_MB, default 2048 MB). Usage: spk_run_queue.sh JOB [JOB ...]
# JOB is CANDIDATE:LABEL[:EXTRA], where CANDIDATE is S-sort, S-sort-default, S-pya-wes,
# S-pya-tit or S-pya-3ds, and EXTRA names a variant:
#   n<N>      give the true head count N (S-pya only)        -> raw/<cand>-n<N>/<label>.json
#   p<M>      pieces of M minutes (linking voiceprint: S-pya uses its own model,
#             S-sort uses $LINK_EMB)                          -> raw/<cand>/<label>.p<M>.json
set -u
P=${RESEARCH_PROBE_DIR:?set RESEARCH_PROBE_DIR (README.md)}
R=$P/results/speaker
OUT=${OUT:-$R}   # where raw/, meta/, logs/ and progress.log go (round 2: $R/round2)
H=$(cd "$(dirname "$0")" && pwd)   # this folder
MEASURE=$H/../engine/measure.py
PY=$P/venv/bin/python
export HF_HUB_OFFLINE=1
LINK_EMB=${LINK_EMB:-tit}
KILL_MB=${KILL_MB:-2048}   # stop a job whose footprint passes this
V=${RESEARCH_FIELD_DIR:-}   # needed by the field jobs only; checked before the first
for job in "$@"; do
  case $job in *:field-*) : "${RESEARCH_FIELD_DIR:?set RESEARCH_FIELD_DIR (README.md)}" ;; esac
done

threshold() {  # clustering thresholds chosen on the pilot sweep
  case $1 in wes) echo 1.1 ;; tit) echo 0.5 ;; 3ds) echo ${TH_3DS:-0.6} ;; esac  # TH_3DS: round-2 tuned value
}

audio_of() {
  case $1 in
    pilot) echo "$P/pilot/B-580-880.wav" ;;
    field-A) echo "$V/session-A/session-A.wav" ;;
    field-B) echo "$V/session-B/session-B.wav" ;;
    meeting-1|memo-1) "$PY" -I -c "import json; print(json.load(open('$R/paths.json'))['$1'])" ;;  # local file
    synth-1) echo "$R/synth/synth-1.wav" ;;
    *-kept) l=${1%-kept}; [ -f "$R/round2/kept/$l.16k.wav" ] && echo "$R/round2/kept/$l.16k.wav" || echo "$R/kept/$l.16k.wav" ;;  # kept-format copy, decoded
  esac
}

for job in "$@"; do
  IFS=: read -r cand label extra <<< "$job"
  extra=${extra:-}
  audio=$(audio_of "$label")
  name=$cand; outname=$label; args=()
  # EXTRA may combine both, e.g. n3p30: head count 3, 30-minute pieces
  nspk=$(echo "$extra" | sed -n 's/.*n\([0-9][0-9]*\).*/\1/p')
  pmin=$(echo "$extra" | sed -n 's/.*p\([0-9][0-9]*\).*/\1/p')
  if [ -n "$nspk" ]; then name=$cand-n$nspk; args+=(--num-speakers "$nspk"); fi
  if [ -n "$pmin" ]; then outname=$label.p$pmin; args+=(--piece-min "$pmin"); fi
  mkdir -p "$OUT/raw/$name" "$OUT/meta" "$OUT/logs"
  case $cand in
    S-sort) cmd=("$PY" -I "$H/spk_run_sortformer.py" "$audio" "$OUT/raw/$name/$outname.json" --preset very_high_latency)
            [ -n "$pmin" ] && args+=(--link-emb "$LINK_EMB") ;;
    S-sort-default) cmd=("$PY" -I "$H/spk_run_sortformer.py" "$audio" "$OUT/raw/$name/$outname.json" --preset default) ;;
    S-pya-*) e=${cand#S-pya-}
             cmd=("$PY" -I "$H/spk_run_pyannote.py" "$audio" "$OUT/raw/$name/$outname.json" --emb "$e" --threshold "$(threshold "$e")") ;;
  esac
  echo "$(date +%T) start $name $outname load: $(uptime | sed 's/.*averages: //')" >> "$OUT/progress.log"
  "$PY" -I "$MEASURE" "$OUT/meta/$name.$outname.json" --kill-above-mb "$KILL_MB" -- "${cmd[@]}" ${args[@]+"${args[@]}"} \
      > "$OUT/logs/$name.$outname.log" 2> "$OUT/logs/$name.$outname.err"
  echo "$(date +%T) end   $name $outname rc=$? $(tail -1 "$OUT/logs/$name.$outname.log")" >> "$OUT/progress.log"
done
