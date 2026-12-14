#!/usr/bin/env bash
# Simulate the recordings from record_wait.sh with each way of choosing where to boost.
#   normal      normal clock for the whole run
#   decimal     Daphne's hints: boost loops with a lot of decimal maths (fp_boost_pass.py)
#   boost-all   boosted clock for the whole run, no hints
#   skips       boost-all, but normal clock where wait_hints.py finds waiting
#
#   usage: bash compare_wait.sh [program ...]     (default: every recording in $TRACES)
#   env:   TRACES   recordings                 (default: ~/traces/static-clock)
#          OUT      results folder             (default: static-clock-results next to this script)
#          BIN      simulator                  (default: ~/champsim-knobbed-linux/bin/champsim_knobbed)
#          JOBS     simulations at a time      (default: 12)
#          DWELL_US also run decimal with these minimum waits between clock changes, in us
#                   (default: none; example: DWELL_US="5 20 50")
# Output: $OUT/<program>/<way>.log, one per run, and $OUT/results.csv
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
T="${TRACES:-$HOME/traces/static-clock}"
OUT="${OUT:-$here/static-clock-results}"
BIN="${BIN:-$HOME/champsim-knobbed-linux/bin/champsim_knobbed}"
JOBS="${JOBS:-12}"
if (( $# )); then names=("$@"); else
    names=(); for f in "$T"/*_wait.champsim.xz; do f="${f##*/}"; names+=("${f%_wait.champsim.xz}"); done
fi
run() { # PROGRAM WAY TRACE INSTRUCTIONS     (the clock settings come from the environment)
    while (( $(jobs -rp | wc -l) >= JOBS )); do wait -n || true; done
    ("$BIN" --hide-heartbeat -w 100000 -i "$4" "$T/$1_$3.champsim.xz" > "$OUT/$1/$2.log" 2>&1 \
        || echo "FAILED: $1 $2, see $OUT/$1/$2.log") &
}
for p in "${names[@]}"; do
    mkdir -p "$OUT/$p"; rm -f "$OUT/$p"/*.log
    # every version runs the same number of instructions, a little short of the recording
    len=$(grep -E '^base: [0-9]+ instructions' "$T/$p.log" | awk '{print $2 - 150000}')
    run "$p" normal base "$len"
    for pair in 1.25x:400 1.5x:333 2x:250; do
        boost="${pair%:*}"; ps="${pair#*:}"
        CHAMPSIM_FREQ_SCHEDULE=0:$ps run "$p" "boost-all-$boost" base "$len"
        CHAMPSIM_DVFS_PERIODS_PS=500,$ps run "$p" "decimal-$boost" decimal "$len"
        for us in ${DWELL_US:-}; do
            CHAMPSIM_DVFS_MIN_DWELL_NS=$((us * 1000)) CHAMPSIM_DVFS_PERIODS_PS=500,$ps \
                run "$p" "decimal-dwell${us}us-$boost" decimal "$len"
        done
        # start boosted, because a recording can begin after the hint at the start of main()
        CHAMPSIM_FREQ_SCHEDULE=0:$ps CHAMPSIM_DVFS_PERIODS_PS=500,$ps run "$p" "skips-$boost" wait "$len"
    done
done
wait
python3 "$here/wait_summary.py" "$OUT"
