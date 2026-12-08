#!/bin/bash
# Make the kept-format copy the app stores (HE-AAC mono 32 kbps .m4a) and decode it back to
# 16 kHz mono WAV for the speaker tools. Usage: spk_kept_convert.sh LABEL IN.wav
# Writes results/speaker/kept/LABEL.m4a and LABEL.16k.wav; prints the durations to compare.
set -eu
R=${RESEARCH_PROBE_DIR:?set RESEARCH_PROBE_DIR (README.md)}/results/speaker
label=$1; in=$2
mkdir -p "$R/kept"
nice -n 10 /usr/bin/afconvert -f m4af -d aach -b 32000 "$in" "$R/kept/$label.m4a"
nice -n 10 /usr/bin/afconvert -f WAVE -d LEI16@16000 -c 1 "$R/kept/$label.m4a" "$R/kept/$label.16k.wav"
for kind in original m4a decoded; do
  case $kind in original) f=$in ;; m4a) f=$R/kept/$label.m4a ;; decoded) f=$R/kept/$label.16k.wav ;; esac
  d=$(/usr/bin/afinfo "$f" | sed -n 's/.*estimated duration: \([0-9.]*\).*/\1/p')
  echo "$label $kind duration_s=$d bytes=$(stat -f %z "$f")"
done
