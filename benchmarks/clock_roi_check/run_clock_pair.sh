#!/usr/bin/env bash
# Run against an existing checkout; never clones, fetches, commits, or pushes.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
[[ $# -eq 3 ]] || { echo "Usage: bash run_clock_pair.sh EXISTING_CHECKOUT CHAMPSIM_BINARY NEW_OUTPUT_DIR" >&2; exit 2; }
ROOT=$(realpath "$1")
SIM=$(realpath "$2")
OUT=$(realpath -m "$3")
PIN=9859a66a0f9d575bc18f74149ff25d7c43e698ba
[[ $(git -C "$ROOT" rev-parse HEAD) == "$PIN" ]] || { echo "Checkout does not match pinned main: $PIN" >&2; exit 2; }
[[ -x $SIM ]] || { echo "Build or supply a compatible ChampSim binary with the project clock code" >&2; exit 2; }
case "$OUT/" in "$ROOT/"*) echo "Select an output directory outside the checkout" >&2; exit 2;; esac
mkdir "$OUT"
TRACE="$OUT/hinted.champsim.xz"
if [[ -n ${CLOCK_TRACE:-} ]]; then
  cp "$CLOCK_TRACE" "$TRACE"
  printf 'Reused preconverted hinted trace from %s\n' "$CLOCK_TRACE" >"$OUT/trace.log"
else
  : "${DR:?Set DR to the extracted Linux DynamoRIO directory}"
  PY=${PY:-python3}
  "$PY" -c 'import capstone'
  DEMO="$ROOT/champsim/dynamorio/dr_trace/examples/fp_dvfs_demo.c"
  TRACER="$ROOT/champsim/dynamorio/dr_trace/trace_dr.sh"
  cc -O2 -static -fno-pie -no-pie -DHINT=1 "$DEMO" -o "$OUT/fp-demo"
  DR="$DR" PY="$PY" bash "$TRACER" -S roi -W 20000000 -t 1400000 -o "$TRACE" -- "$OUT/fp-demo" >"$OUT/trace.log" 2>&1
fi
sha256sum "$SIM" "$TRACE" >"$OUT/checksums.txt"
printf '%s\n' "$PIN" > "$OUT/source_commit.txt"
for cfg in off:500,500,500,500 on:500,500,500,250; do
  CHAMPSIM_DVFS_PERIODS_PS="${cfg#*:}" CHAMPSIM_DVFS_PENALTY_NS=2000 CHAMPSIM_DVFS_MIN_DWELL_NS=0 \
    "$SIM" --warmup-instructions 100000 --simulation-instructions 1000000 "$TRACE" >"$OUT/${cfg%%:*}.log" 2>&1
done
for log in "$OUT/off.log" "$OUT/on.log"; do
  echo "$log"
  grep -E 'DVFS transitions|time_ps:' "$log"
done
python3 "$HERE/compare_roi.py" --require-clock-switch "$OUT/off.log" "$OUT/on.log" | tee "$OUT/comparison.json"
