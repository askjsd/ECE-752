#!/usr/bin/env python3
"""Turn the logs from compare_wait.sh into results.csv and a table of scores.

Score = energy x time x time (ED2P, see dvfs_energy.py), divided by the normal clock's,
so 1.00 is the normal clock and lower is better.

usage: wait_summary.py RESULTS_FOLDER
"""
import csv
import math
import re
import sys
from pathlib import Path

from dvfs_energy import metrics, parse_time_at_period

BASE_PERIOD = 500
BOOSTS = ("1.25x", "1.5x", "2x")
WAYS = ("decimal", "boost-all", "skips")


def read(log):
    """Time, energy, cycles and clock changes of the measured part, or None if the run failed."""
    text = log.read_text()
    clock = [l for l in text.splitlines() if "DVFS transitions" in l]
    done = re.search(r"Simulation complete CPU 0 instructions: (\d+) cycles: (\d+)", text)
    if not clock or not done:
        return None
    periods, changes = parse_time_at_period(clock[-1])
    return {**metrics(periods, BASE_PERIOD), "instructions": int(done[1]), "cycles": int(done[2]), "changes": changes}


def main():
    folder = Path(sys.argv[1])
    rows, scores = [], {}
    for program in sorted(p for p in folder.iterdir() if p.is_dir()):
        runs = {log.stem: read(log) for log in sorted(program.glob("*.log"))}
        normal = runs.get("normal")
        for name, r in runs.items():
            row = {"program": program.name, "way": name, "status": "ok" if r and normal else "failed"}
            if r and normal:
                score = r["ed2p"] / normal["ed2p"]
                scores[program.name, name] = score
                row.update(instructions=r["instructions"], cycles=r["cycles"], time_ps=r["time_ps"], clock_changes=r["changes"],
                           speedup=round(normal["time_ps"] / r["time_ps"], 4), energy=round(r["energy"] / normal["energy"], 4),
                           score=round(score, 4))
            rows.append(row)
    with open(folder / "results.csv", "w", newline="") as f:
        fields = ["program", "way", "instructions", "cycles", "time_ps", "clock_changes", "speedup", "energy", "score", "status"]
        out = csv.DictWriter(f, fields, lineterminator="\n")
        out.writeheader()
        out.writerows(rows)

    columns = [f"{way}-{b}" for b in BOOSTS for way in WAYS]
    programs = sorted({p for p, _ in scores})
    print("| Program | " + " | ".join(columns) + " |\n|---|" + "---:|" * len(columns))
    for p in programs:
        print(f"| {p} | " + " | ".join(f"{scores[p, c]:.2f}" if (p, c) in scores else "failed" for c in columns) + " |")
    means = []
    for c in columns:
        got = [scores[p, c] for p in programs if (p, c) in scores]
        means.append(f"{math.exp(sum(map(math.log, got)) / len(got)):.2f}" if len(got) == len(programs) else "-")
    print("| average (geometric) | " + " | ".join(means) + " |")


if __name__ == "__main__":
    main()
