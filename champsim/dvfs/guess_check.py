#!/usr/bin/env python3
"""Do the static clock results hold if the two guessed numbers are different?

1. Energy formula: recalculated from the logs of compare_wait.sh. Nothing is simulated again.
     static share   part of the power that is static (leakage) at the normal clock   (normally 0.3)
     voltage        voltage goes up as clock^voltage                                 (normally 1.0)
2. Cost of one clock change: read from the logs of switch_cost.sh                    (normally 2 us)

Scores are divided by the normal clock's, so 1.00 is the normal clock and lower is better.
Programs that failed with any of the ways are left out of the averages.

usage: guess_check.py BASE_RESULTS OUT     writes OUT/energy.csv and OUT/switch-cost.csv
"""
import csv
import math
import sys
from pathlib import Path

from dvfs_energy import metrics, parse_time_at_period
from wait_summary import BASE_PERIOD, BOOSTS, WAYS, read

STATIC = (0.1, 0.2, 0.3, 0.4, 0.5)
VOLTAGE = (0.5, 1.0, 1.2)
BASE_COST = 2000


def periods(log):
    line = [l for l in log.read_text().splitlines() if "DVFS transitions" in l][-1]
    return parse_time_at_period(line)[0]


def mean(values):
    return math.exp(sum(map(math.log, values)) / len(values))


def write(path, rows):
    with open(path, "w", newline="") as f:
        out = csv.DictWriter(f, list(rows[0]), lineterminator="\n")
        out.writeheader()
        out.writerows(rows)


def summary(scores):
    """Average, worst and number of programs better than the normal clock."""
    return {"average": round(mean(scores), 4), "worst": round(max(scores), 4), "better": sum(s < 0.995 for s in scores), "programs": len(scores)}


def main():
    base, out = Path(sys.argv[1]), Path(sys.argv[2])
    ways = [f"{w}-{b}" for b in BOOSTS for w in WAYS]
    good = [p for p in sorted(base.iterdir()) if p.is_dir() and all(read(p / f"{w}.log") for w in ["normal", *ways])]
    time = {(p.name, w): periods(p / f"{w}.log") for p in good for w in ["normal", *ways]}
    names = [p.name for p in good]
    out.mkdir(exist_ok=True)

    rows = []
    for metric in ("ed2p", "edp"):
        for v in VOLTAGE:
            for s in STATIC:
                for w in ways:
                    got = [metrics(time[p, w], BASE_PERIOD, static_frac=s, vf_exp=v)[metric]
                           / metrics(time[p, "normal"], BASE_PERIOD, static_frac=s, vf_exp=v)[metric] for p in names]
                    way, boost = w.rsplit("-", 1)
                    rows.append({"metric": metric, "voltage": v, "static_share": s, "boost": boost, "way": way, **summary(got)})
    write(out / "energy.csv", rows)

    folders = {BASE_COST: base, **{int(f.name[:-2]): f for f in (out / "switch-cost").glob("*ns")}}
    rows = []
    for cost, folder in sorted(folders.items()):
        for p in sorted(x for x in base.iterdir() if x.is_dir()):
            normal = read(p / "normal.log")
            for w in ways:
                log = folder / p.name / f"{w}.log"
                unchanged = read(p / f"{w}.log")
                if not log.exists():
                    if cost != BASE_COST and not (unchanged and unchanged["changes"] == 0):
                        continue    # not run at this cost
                    log = p / f"{w}.log"    # no clock changes, so the cost makes no difference
                r = read(log)
                way, boost = w.rsplit("-", 1)
                rows.append({"cost_ns": cost, "program": p.name, "boost": boost, "way": way, "clock_changes": r["changes"] if r else "",
                             "speedup": round(normal["time_ps"] / r["time_ps"], 4) if r else "",
                             "score": round(r["ed2p"] / normal["ed2p"], 4) if r else "", "status": "ok" if r else "failed"})
    write(out / "switch-cost.csv", rows)

    print("Average score (worst program) with other switch costs")
    print("| Cost | " + " | ".join(ways) + " |\n|---|" + "---:|" * len(ways))
    for cost in sorted(folders):
        cells = []
        for w in ways:
            got = [r["score"] for r in rows if r["cost_ns"] == cost and f"{r['way']}-{r['boost']}" == w and r["program"] in names and r["status"] == "ok"]
            cells.append(f"{mean(got):.2f} ({max(got):.2f})" if len(got) == len(names) else f"{len(got)} of {len(names)} ran")
        print(f"| {cost / 1000:g} us | " + " | ".join(cells) + " |")


if __name__ == "__main__":
    main()
