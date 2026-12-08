#!/bin/bash
# check_frozen_paths.sh <base> <head>: SAT-20, the frozen paths of spec section 5.
#
# Prints one line for each frozen file that differs between <base> and <head>.
# Prints nothing and exits 0 when the range is clean; exits 1 after printing a
# finding; exits 2, with a message on stderr, when it cannot run.
set -euo pipefail

FROZEN=(
  core/escuchito_core/capture
  core/escuchito_core/pipeline
  core/escuchito_core/supervisor.py
  core/escuchito_core/empty_service.py
  core/escuchito_core/recognition_service.py
  core/escuchito_core/startup.py
  core/escuchito_core/commands.py
  core/escuchito_core/runtime.py
  core/escuchito_core/fs_durability.py
  ':(exclude)core/escuchito_core/capture/resample.py'
  ':(exclude)core/escuchito_core/pipeline/transcribe.py'
)

# Files at their file-size baselines (sizes at 5a743e6): each may stay or shrink, never grow.
BASELINES=(
  core/escuchito_core/worker.py=26692
  core/escuchito_core/pipeline/transcribe.py=24918
  shell/ui/app.js=117714
  shell/ui/styles.css=56896
  shell/ui/resources/en.js=31472
  shell/ui/resources/es.js=34637
)

if [ "$#" -ne 2 ]; then
  echo "usage: $0 <base> <head>" >&2
  exit 2
fi
cd "$(dirname "$0")/.."

for ref in "$1" "$2"; do
  if ! git rev-parse --quiet --verify "$ref^{commit}" >/dev/null; then
    echo "check_frozen_paths: not a commit: $ref" >&2
    exit 2
  fi
done

if ! diff=$(git diff --numstat --no-renames "$1..$2" -- "${FROZEN[@]}"); then
  echo "check_frozen_paths: git diff failed for $1..$2" >&2
  exit 2
fi
findings=$(printf '%s' "$diff" | awk -F'\t' 'NF { printf "frozen path changed: %s (+%s -%s)\n", $3, $1, $2 }')

for entry in "${BASELINES[@]}"; do
  path=${entry%=*}
  limit=${entry#*=}
  if [ -z "$(git ls-tree "$1" -- "$path")" ]; then  # a mistyped path would pass silently
    echo "check_frozen_paths: baseline file missing at $1: $path" >&2
    exit 2
  fi
  [ -n "$(git ls-tree "$2" -- "$path")" ] || continue  # gone at head: no larger
  if ! size=$(git cat-file -s "$2:$path" 2>/dev/null); then  # held but unreadable: a damaged store
    echo "check_frozen_paths: cannot read $path at $2" >&2
    exit 2
  fi
  if [ "$size" -gt "$limit" ]; then
    findings+="${findings:+$'\n'}size over baseline: $path is $size bytes, over its baseline of $limit"
  fi
done

if [ -n "$findings" ]; then
  printf '%s\n' "$findings"
  exit 1
fi
