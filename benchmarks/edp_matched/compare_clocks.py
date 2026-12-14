"""Compare matched retirement times from runs with and without a clock schedule."""
from contextlib import chdir
from pathlib import Path
import re
import sys

from analyse import checkrows, modes
from suite import kernels, marks, sha, table

BOUNDARY = re.compile(r'^\[boundary\] n=(\d+) retired=(\d+) cycles=(\d+) time_ps=(\d+)$', re.M)


def read_run(folder, scheduled):
    with chdir(folder):
        rows = checkrows("matrix.csv", scheduled)
        runs = {}
        for row in rows:
            key = row["kernel"], row["mode"]
            if key in runs:
                raise ValueError(f"Duplicate run for {key}")
            log = Path(row["log"]).read_text()
            periods = re.search(r"time_at_period_ps: (.*)", log)[1].split()
            ticks = {int(k): int(v) for k, v in (p.split("=") for p in periods)}
            samples = {n: {} for n in marks}
            for target, retired, cycles, time in BOUNDARY.findall(log):
                n, i, c, t = map(int, (target, retired, cycles, time))
                if i in samples[n] or not (n-512 < i <= n and 250*c <= t <= 500*c):
                    raise ValueError(f"Invalid retirement sample for {key}")
                samples[n][i] = t
            runs[key] = row, ticks, samples
        if set(runs) != {(k, m) for k in kernels for m in modes}:
            raise ValueError("Missing or unexpected kernel/mode pair")
        return runs


def compare(fixed, dvfs, output):
    if (fixed/"binaries.sha256").read_bytes() != (dvfs/"binaries.sha256").read_bytes():
        raise ValueError("Simulator binaries differ")
    for name in ["test.map", "hints.bin", *(f"test-{k}.champsim" for k in kernels)]:
        if sha(fixed/name) != sha(dvfs/name):
            raise ValueError(f"Different inputs for {name}")
    base = read_run(fixed, False)
    changed = read_run(dvfs, True)
    out = []
    for key, (row, _, a) in base.items():
        other, ticks, b = changed[key]
        for field in ("trace", "warmup_retired", "instructions_requested", "seed_cap", "seed_fill"):
            if row[field] != other[field]:
                raise ValueError(f"{key} disagrees on {field}")
        for n in marks:
            common = a[n].keys() & b[n].keys()
            if not common:
                raise ValueError(f"No shared retirement boundary for {key} at {n}")
            i = max(common)
            if n <= 100000 and a[n][i] != b[n][i]:
                raise ValueError(f"Unexpected difference before first clock switch for {key}")
            out.append(dict(kernel=key[0], mode=key[1], target=n, matched_retired=i,
                            fixed_clock_ps=a[n][i], scheduled_clock_ps=b[n][i],
                            elapsed_change_pct=round(100*(b[n][i]/a[n][i]-1), 5),
                            full_roi_transitions=other["clock_transitions"],
                            full_roi_at_500_ps=ticks[500], full_roi_at_250_ps=ticks[250]))
    table(output, out)
    print(f"PASS {len(out)} paired checkpoints with matched work and clock accounting")


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Run with assertions enabled")
    if len(sys.argv) != 4:
        sys.exit("Usage: python3 compare_clocks.py FIXED_DIR DVFS_DIR OUTPUT.csv")
    compare(*(Path(arg).resolve() for arg in sys.argv[1:]))
