#!/usr/bin/env bash
# Record a program three ways: no hints, Daphne's decimal-maths hints, and the new
# boost-all + skip-chase + skip-lookup hints. A program with both kinds of waiting loop is
# also recorded with each skip flag alone, for wait_carbs.py.
#   usage: bash record_wait.sh k_ptrchase                          a flagbench program
#          LABEL=mixed_chase_little DEFS=-DCHASE=500 START_AT=whole \
#              bash record_wait.sh mixed_wait.c               any C file
#   env:   FLAGS    flags for wait_hints.py  (default: all three)
#          COUNT    instructions to record   (default: 6000000; shorter programs are fine)
#          START_AT function to start recording at, to leave out the set-up part
#          TRACES   where recordings go      (default: ~/traces/static-clock)
#          DR, PY   DynamoRIO and a Python with capstone (see README.md)
# Output: $TRACES/LABEL_{base,decimal,wait[,chase,lookup]}.champsim.xz and LABEL.log
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
export DR="${DR:-$HOME/pin-dl/dr/DynamoRIO-Linux-11.3.0-1}" PY="${PY:-$HOME/pin-dl/venv/bin/python}"
src="${1:?usage: bash record_wait.sh PROGRAM}"
[[ -f "$src" ]] || src="$repo/benchmarks/flagbench/kernels/$src.c"
LABEL="${LABEL:-$(basename "$src" .c)}"      # not NAME: WSL sets that to the computer's name
FLAGS="${FLAGS:---boost-all --skip-chase --skip-lookup}"
out="${TRACES:-$HOME/traces/static-clock}"; mkdir -p "$out"
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
cc=(gcc -O2 -march=x86-64 -DNO_M5OPS -I "$repo/include" -I "$repo/benchmarks/flagbench/kernels" ${DEFS:-})

exec 3>&1 > "$out/$LABEL.log" 2>&1
trap 'echo "$LABEL FAILED, see $out/$LABEL.log" >&3' ERR
"${cc[@]}" -S "$src" -o "$work/p.s"
cp "$work/p.s" "$work/base.s"
"$PY" "$repo/champsim/dvfs/fp_boost_pass.py" "$work/p.s" -o "$work/decimal.s" --level 1
"$PY" "$here/wait_hints.py" "$work/p.s" -o "$work/wait.s" $FLAGS --report
versions=(base decimal wait)
for skip in chase lookup; do
    "$PY" "$here/wait_hints.py" "$work/p.s" -o "$work/$skip.s" --boost-all --skip-$skip 2> /dev/null
done
"$PY" "$here/wait_hints.py" "$work/p.s" -o "$work/all.s" --boost-all 2> /dev/null
if ! cmp -s "$work/chase.s" "$work/all.s" && ! cmp -s "$work/lookup.s" "$work/all.s"; then
    versions+=(chase lookup)
fi
for v in "${versions[@]}"; do
    gcc -static -no-pie "$work/$v.s" -o "$work/$v"
    "$work/$v" > "$work/$v.out"
    cmp "$work/base.out" "$work/$v.out"        # hints must not change the answer
done
for v in "${versions[@]}"; do
    # no loop chosen: the hinted program is the normal one, so share its recording
    if [[ $v == decimal ]] && cmp -s "$work/base.s" "$work/decimal.s"; then
        cp "$out/${LABEL}_base.champsim.xz" "$out/${LABEL}_decimal.champsim.xz"; continue
    fi
    skip=0
    if [[ -n "${START_AT:-}" ]]; then
        # Count the instructions before START_AT, using a copy that exits when it gets there.
        # (trace_dr.sh -S can stop without an error: its "nm | awk ... exit" races under pipefail.)
        sed -E "s/^(\\s+call\\s+)${START_AT}(\\.[A-Za-z0-9.]+)?\$/\\1exit/" "$work/$v.s" > "$work/count.s"
        ! cmp -s "$work/count.s" "$work/$v.s" || { echo "no call to $START_AT"; false; }
        gcc -static -no-pie "$work/count.s" -o "$work/count"
        skip=$({ "$DR/bin64/drrun" -c "$DR/samples/bin64/libinscount.so" -- "$work/count" 2>&1 || true; } | grep -oE '[0-9]+ instructions' | cut -d' ' -f1)
        echo "$v: starts after $skip instructions"
    fi
    bash "$repo/champsim/dynamorio/dr_trace/trace_dr.sh" -o "$work/t" -s "$skip" -t "${COUNT:-6000000}" -- "$work/$v"
    xz -T2 -1 -c "$work/t" > "$out/${LABEL}_$v.champsim.xz"
    echo "$v: $(( $(stat -c %s "$work/t") / 64 )) instructions"
done
echo "recorded $LABEL" >&3
