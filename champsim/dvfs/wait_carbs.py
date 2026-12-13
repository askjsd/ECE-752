#!/usr/bin/env python3
"""Let the tuner (CARBS) choose the static clock flags for each program.

Like dvfs_carbs.py, but for the flags of wait_hints.py. Each try picks:

    speed        normal, 1.25x, 1.5x or 2x clock
    boost_all    on: boost the whole program.  off: boost only the loops that
                 fp_boost_pass.py chooses (decimal maths)
    skip_chase   normal clock in loops that follow pointers      (needs boost_all)
    skip_lookup  normal clock in loops that look up x[col[i]]    (needs boost_all)
    dwell        shortest time between two clock changes: 0, 5, 20 or 50 us

That is 7 bits, so 128 settings, but many of them run the same simulation: a program
with no waiting loop does not care about the skip flags, for example. So this script
first simulates every setting that really differs, then lets the tuner pick from the
finished table. Simulations always give the same answer, so the tuner sees what it
would see if each try were simulated on the spot, and we also know the true best.

CARBS is run twice: "carbs" starts with no idea, and "carbs-warm" makes its first try
every flag on at 2x (the "skips-2x" of compare_wait.sh). Random search and hill climbing
are there to compare with.

Score = energy x time x time, divided by the normal clock's. Lower is better.

usage: wait_carbs.py OUT [program ...]          (default: every recording in $TRACES)
   env: TRACES   recordings from record_wait.sh (default: ~/traces/static-clock)
        BIN      simulator                      (default: ~/champsim-knobbed-linux/bin/champsim_knobbed)
        JOBS     simulations at a time          (default: 12)
        REUSE    results folder from compare_wait.sh whose logs may be used instead of
                 simulating again; it must come from the same BIN and settings
Output: OUT/<program>/<setting>.log for new simulations, OUT/table.csv with every
setting's score ("same" = not simulated, because no dwell up to 50 us changes anything),
and OUT/tuned.csv with what each tuner found.
"""
import csv
import filecmp
import math
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from dvfs_carbs import THRASH_PENALTY, ungray   # also puts flagbench on the path
from flagbench import tuners
from wait_summary import read

HOME = Path.home()
TRACES = Path(os.environ.get("TRACES", HOME / "traces/static-clock"))
BIN = os.environ.get("BIN", str(HOME / "champsim-knobbed-linux/bin/champsim_knobbed"))
JOBS = int(os.environ.get("JOBS", 12))
REUSE = os.environ.get("REUSE")

FIELDS = [  # (name, bits, values), lowest bit first; two-bit fields are Gray coded
    ("speed", 2, ["normal", "1.25x", "1.5x", "2x"]),
    ("boost_all", 1, [False, True]),
    ("skip_chase", 1, [False, True]),
    ("skip_lookup", 1, [False, True]),
    ("dwell", 2, [0, 5, 20, 50]),
]
N_BITS = sum(bits for _, bits, _ in FIELDS)
PERIOD = {"1.25x": 400, "1.5x": 333, "2x": 250}     # ps; the normal clock is 500
RECORDING = {"normal": "base", "boost-all": "base", "decimal": "decimal",
             "skips": "wait", "skip-chase": "chase", "skip-lookup": "lookup"}
NORMAL = ("normal", "normal", 0)
BUDGETS = (8, 16, 24)       # tries; dvfs_carbs.py was run with 24
SEEDS = 200
ALL_FLAGS_2X = 0b0011110    # every flag on at 2x, no dwell
TUNERS = {"carbs": (tuners.carbs, {"bootstrap": False}), "carbs-warm": (tuners.carbs, {"bootstrap": True}),
          "random": (tuners.random_search, {}), "hillclimb": (tuners.hill_climb, {})}


def decode(config):
    knobs = {}
    for name, bits, values in FIELDS:
        knobs[name] = values[ungray(config & ((1 << bits) - 1))]
        config >>= bits
    return knobs


def log_name(setting):
    way, speed, dwell = setting
    if way == "normal":
        return "normal.log"
    return f"{way}-dwell{dwell}us-{speed}.log" if dwell else f"{way}-{speed}.log"


class Program:
    def __init__(self, name, out):
        self.name, self.out = name, out / name
        self.out.mkdir(parents=True, exist_ok=True)
        log = (TRACES / f"{name}.log").read_text()
        # same length as compare_wait.sh: a little short of the recording
        self.length = int(re.search(r"^base: (\d+) instructions", log, re.M)[1]) - 150000
        # the waiting loops that wait_hints.py found: "chase", "lookup", both or neither
        self.waits = set(re.findall(r"chase|lookup", " ".join(re.findall(r"at normal clock \((.*)\)", log))))
        self.has_decimal = not filecmp.cmp(self.recording("base"), self.recording("decimal"), shallow=False)
        self.runs = {}      # setting -> result of read(), or None if the simulation stopped
        self.same = set()   # settings whose result was copied from another dwell

    def recording(self, version):
        return TRACES / f"{self.name}_{version}.champsim.xz"

    def setting(self, knobs):
        """The simulation these flags lead to, so that flags with no effect share one."""
        if knobs["speed"] == "normal":
            return NORMAL
        if not knobs["boost_all"]:
            return ("decimal", knobs["speed"], knobs["dwell"]) if self.has_decimal else NORMAL
        skip = {kind for kind in self.waits if knobs[f"skip_{kind}"]}
        if not skip:
            return ("boost-all", knobs["speed"], 0)
        way = "skips" if skip == self.waits else f"skip-{skip.pop()}"
        return (way, knobs["speed"], knobs["dwell"])

    def simulate(self, setting):
        way, speed, dwell = setting
        log = self.out / log_name(setting)
        for old in [log] + ([Path(REUSE) / self.name / log.name] if REUSE else []):
            if old.exists():
                self.runs[setting] = read(old)
                return
        env = dict(os.environ)
        if way not in ("normal", "decimal"):        # start boosted
            env["CHAMPSIM_FREQ_SCHEDULE"] = f"0:{PERIOD[speed]}"
        if way not in ("normal", "boost-all"):      # obey the hints
            env["CHAMPSIM_DVFS_PERIODS_PS"] = f"500,{PERIOD[speed]}"
            env["CHAMPSIM_DVFS_MIN_DWELL_NS"] = str(dwell * 1000)
        part = log.with_suffix(".part")             # so that a stopped run is not taken for a finished one
        with open(part, "w") as f:
            subprocess.run([BIN, "--hide-heartbeat", "-w", "100000", "-i", str(self.length),
                            str(self.recording(RECORDING[way]))], env=env, stdout=f, stderr=subprocess.STDOUT)
        part.rename(log)
        self.runs[setting] = read(log)
        print(f"{self.name} {log.stem}: {'done' if self.runs[setting] else 'STOPPED, see ' + str(log)}", flush=True)

    def simulate_dwells(self, way, speed, pool):
        """One way at one speed, with every dwell. Skips the runs that cannot differ."""
        def run(*dwells):
            list(pool.map(self.simulate, [(way, speed, d) for d in dwells]))
            return [self.runs[way, speed, d] for d in dwells]

        def copy(source, *dwells):
            for d in dwells:
                self.runs[way, speed, d] = self.runs[way, speed, source]
                self.same.add((way, speed, d))

        if REUSE and (Path(REUSE) / self.name / log_name((way, speed, 0))).exists():
            free, = run(0)
            if free and free["changes"] == 0:       # the clock never changes, so nothing to hold back
                return copy(0, 5, 20, 50)
        free, held = run(0, 50)
        if free and free == held:                   # 50 us held nothing back, so 5 and 20 would not either
            copy(0, 5, 20)
        else:
            run(5, 20)

    def score(self, setting):
        run = self.runs[setting]
        return run["ed2p"] / self.runs[NORMAL]["ed2p"] if run else THRASH_PENALTY


class Table:
    """What flagbench.tuners expects: evaluate(config) gives the number to make small."""

    def __init__(self, program):
        self.n, self.o3, self.program, self.tried = N_BITS, ALL_FLAGS_2X, program, []     # o3: the warm start

    @staticmethod
    def bits(config):
        return np.array([(config >> j) & 1 for j in range(N_BITS)], dtype=np.int8)

    def evaluate(self, config):
        setting = self.program.setting(decode(int(config)))
        self.tried.append(setting)
        return self.program.score(setting)


def tune(program, name):
    """Average over SEEDS of the best score after each number of tries, how often that is
    the true best, and how many different simulations the tries needed."""
    best = min(program.score(s) for s in program.runs)
    search, options = TUNERS[name]
    rows = []
    for budget in BUDGETS:
        scores, sims = [], []
        for seed in range(SEEDS):
            table = Table(program)
            scores.append(search(table, budget, seed, **options)[-1])
            sims.append(len(set(table.tried) - {NORMAL}))
        rows.append({"program": program.name, "tuner": name, "tries": budget, "score": round(float(np.mean(scores)), 4),
                     "worst_score": round(max(scores), 4), "best_possible": round(best, 4),
                     "found_best": round(float(np.mean([s <= best * 1.001 for s in scores])), 3),
                     "simulations": round(float(np.mean(sims)), 1)})
    return rows


def write(path, rows):
    with open(path, "w", newline="") as f:
        out = csv.DictWriter(f, list(rows[0]), lineterminator="\n")
        out.writeheader()
        out.writerows(rows)


def average(values):
    return math.exp(sum(map(math.log, values)) / len(values))


def main():
    if len(sys.argv) < 2 or sys.argv[1].startswith("-"):
        sys.exit(__doc__)
    out = Path(sys.argv[1])
    names = sys.argv[2:] or sorted(f.name[:-len("_wait.champsim.xz")] for f in TRACES.glob("*_wait.champsim.xz"))
    programs = [Program(n, out) for n in names]
    with ThreadPoolExecutor(JOBS) as pool, ThreadPoolExecutor(500) as waiting:
        jobs = []
        for p in programs:
            jobs.append(pool.submit(p.simulate, NORMAL))
            for way, speed in sorted({p.setting(decode(c))[:2] for c in range(1 << N_BITS)} - {NORMAL[:2]}):
                if way == "boost-all":
                    jobs.append(pool.submit(p.simulate, (way, speed, 0)))
                else:
                    jobs.append(waiting.submit(p.simulate_dwells, way, speed, pool))
        for job in jobs:
            job.result()

    table, tuned = [], []
    for p in programs:
        for setting, run in sorted(p.runs.items()):
            way, speed, dwell = setting
            row = {"program": p.name, "way": way, "speed": speed, "dwell_us": dwell, "clock_changes": "",
                   "speedup": "", "energy": "", "score": "", "status": "same" if setting in p.same else "ok" if run else "stopped"}
            if run:
                normal = p.runs[NORMAL]
                row.update(clock_changes=run["changes"], speedup=round(normal["time_ps"] / run["time_ps"], 4),
                           energy=round(run["energy"] / normal["energy"], 4), score=round(p.score(setting), 4))
            table.append(row)
        for name in TUNERS:
            tuned += tune(p, name)
    write(out / "table.csv", table)
    write(out / "tuned.csv", tuned)

    all_flags = decode(ALL_FLAGS_2X)
    print("\n| Program | Best setting | Best score | All flags at 2x | " + " | ".join(f"CARBS, {b} tries" for b in BUDGETS) + " |")
    print("|---|---|---:|---:|" + "---:|" * len(BUDGETS))
    for p in programs:
        best = min(p.runs, key=lambda s: (round(p.score(s), 4), s[2]))      # on a tie, the shorter dwell
        got = [r["score"] for r in tuned if (r["program"], r["tuner"]) == (p.name, "carbs")]
        print(f"| {p.name} | {log_name(best)[:-4]} | {p.score(best):.3f} | {p.score(p.setting(all_flags)):.3f} | " + " | ".join(f"{g:.3f}" for g in got) + " |")
    start = average([p.score(p.setting(all_flags)) for p in programs])
    for name in TUNERS:
        rows = [r for r in tuned if r["tuner"] == name]
        got = [average([r["score"] for r in rows if r["tries"] == b]) for b in BUDGETS]
        best = average([r["best_possible"] for r in rows if r["tries"] == BUDGETS[0]])
        print(f"| average, {name} | | {best:.3f} | {start:.3f} | " + " | ".join(f"{g:.3f}" for g in got) + " |")


if __name__ == "__main__":
    main()
