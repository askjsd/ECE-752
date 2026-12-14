#!/usr/bin/env bash
# Rerun compare_wait.sh's runs with other guesses for the cost of one clock change (normally 2 us).
# Only runs that change the clock are repeated: the cost makes no difference to the others.
# The defaults cover what real chips do: well under 1 us with a voltage regulator on the chip, 21-24 us measured on
# Intel Haswell and 390 us on AMD Zen 2 (https://arxiv.org/abs/2108.00808).
#
#   usage: bash switch_cost.sh [cost in ns ...]     (default: 100 10000 25000 100000 400000)
#   env:   TRACES, BIN, JOBS   as in compare_wait.sh
#          BASE     results with the 2 us cost, from compare_wait.sh   (default: static-clock-results)
#          OUT      results folder                                     (default: static-clock-guesses)
#          ONLY     pattern for "<program>/<way>", to run fewer        (default: everything)
# Output: $OUT/switch-cost/<cost>ns/<program>/<way>.log, then the tables from guess_check.py
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
T="${TRACES:-$HOME/traces/static-clock}"
BASE="${BASE:-$here/static-clock-results}"
OUT="${OUT:-$here/static-clock-guesses}"
BIN="${BIN:-$HOME/champsim-knobbed-linux/bin/champsim_knobbed}"
JOBS="${JOBS:-12}"
ONLY="${ONLY:-.}"
if (( $# )); then costs=("$@"); else costs=(100 10000 25000 100000 400000); fi

# columns: program, way, instructions, cycles, time_ps, clock_changes, speedup, energy, score, status
runs=$(awk -F, 'NR > 1 && $2 !~ /dwell/ && ($6 > 0 || $10 == "failed") {print $1, $2}' "$BASE/results.csv" | grep -E "${ONLY//\// }")
for cost in "${costs[@]}"; do
    while read -r p way; do
        case "${way##*-}" in 1.25x) ps=400;; 1.5x) ps=333;; 2x) ps=250;; esac
        len=$(grep -E '^base: [0-9]+ instructions' "$T/$p.log" | awk '{print $2 - 150000}')
        # same settings as compare_wait.sh, plus the cost
        settings=(CHAMPSIM_DVFS_PERIODS_PS=500,$ps CHAMPSIM_DVFS_PENALTY_NS="$cost")
        case "$way" in
            decimal-*) trace=decimal;;
            skips-*)   trace=wait; settings+=(CHAMPSIM_FREQ_SCHEDULE=0:$ps);;
            *)         echo "unknown way: $way"; exit 1;;
        esac
        log="$OUT/switch-cost/${cost}ns/$p/$way.log"
        mkdir -p "$(dirname "$log")"
        while (( $(jobs -rp | wc -l) >= JOBS )); do wait -n || true; done
        (env "${settings[@]}" "$BIN" --hide-heartbeat -w 100000 -i "$len" "$T/${p}_$trace.champsim.xz" > "$log" 2>&1 < /dev/null \
            || echo "FAILED: $log") &
    done <<< "$runs"
done
wait
python3 "$here/guess_check.py" "$BASE" "$OUT"
