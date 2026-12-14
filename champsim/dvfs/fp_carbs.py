#!/usr/bin/env python3
"""Tune the decimal-maths hints (fp_boost_pass.py) the way wait_carbs.py tunes the new flags.

These hints were first tuned with dvfs_carbs.py; those results are on the final_report
branch, in champsim/final_report/results/clock/, and stay as they are. They were made
before the simulator stopped skipping some clock-change pauses, and with one run of one
tuner. This script tunes the same 13 bits (8192 settings) again on the fixed simulator.

The four knobs that pick loops can be combined in 512 ways, but a program only ever comes
out in a few different versions (at most 20 here). So every version is recorded and
simulated at every speed and dwell, and then the tuners pick from the finished table. That
also tells us the true best.

usage: fp_carbs.py record [program ...]      make the recordings (skips the ones that exist)
       fp_carbs.py OUT [program ...]         simulate and tune
       fp_carbs.py compare FOLDER            FOLDER/compare.csv: the first results, the new
                                             ones in FOLDER/fixed and FOLDER/learner, and the
                                             new flags, side by side
   env: TRACES, BIN, JOBS, REUSE as for wait_carbs.py (REUSE: several folders, split by ":")
        DR, PY for "record", as for record_wait.sh; RECORD_JOBS recordings at a time (default: 5)
Output: OUT/<program>/<version>-<speed>.log, OUT/versions.csv with the knobs that give each
version, and OUT/table.csv and OUT/tuned.csv as from wait_carbs.py.
Versions: "normal" has no hints, "decimal" is what the default knobs give, "fp-..." the rest.
"""
import csv
import hashlib
import itertools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import dvfs_carbs
import wait_carbs
from wait_carbs import HOME, JOBS, NORMAL, PERIOD, TRACES, average, write

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
KERNELS = REPO / "benchmarks/flagbench/kernels"
CFLAGS = ["-O2", "-march=x86-64", "-DNO_M5OPS", "-I", str(REPO / "include"), "-I", str(KERNELS)]
KNOBS = {"fp_min": "--fp-min", "mem_max": "--mem-max", "hoist": "--hoist-fp-min", "min_size": "--min-instrs"}
VALUES = {name: values for name, _, values in dvfs_carbs.FIELDS}
SPEED = {500: "normal", **{ps: speed for speed, ps in PERIOD.items()}}
TUNERS = ("carbs", "random", "hillclimb")

# name: source, compiler flags, function to start recording at, instructions to record
PROGRAMS = {f.stem: (f, [], None, 6_000_000) for f in sorted(KERNELS.glob("k_*.c"))}
PROGRAMS["k_ptrchase"] = (KERNELS / "k_ptrchase.c", [], None, 2_250_000)
PROGRAMS["k_mix2_slice"] = (KERNELS / "k_mix2.c", [], "ph_ptrchase", 9_000_000)
for label, flag in (("mixed_chase_little", "-DCHASE=500"), ("mixed_chase_lots", "-DCHASE=3000"), ("mixed_lookup", "-DLOOKUP=4000")):
    PROGRAMS[label] = (HERE / "mixed_wait.c", [flag], "whole", 6_000_000)


def sh(*command, **options):
    return subprocess.run([str(c) for c in command], check=True, text=True, capture_output=True, **options)


def make_versions(name, work):
    """Write work/<version>.s for every different program the knobs can give.
    Returns {(fp_min, mem_max, hoist, min_size): version}."""
    source, defs, _, _ = PROGRAMS[name]
    plain = work / "base.s"
    sh("gcc", *CFLAGS, *defs, "-S", source, "-o", plain)

    def hinted(knobs):
        out = work / ("_".join(map(str, knobs)) + ".tmp") if knobs else work / "default.tmp"
        options = [x for flag, value in zip(KNOBS.values(), knobs) for x in (flag, value)]
        sh(sys.executable, HERE / "fp_boost_pass.py", plain, "-o", out, "--level", "1", *options)
        text = out.read_text()
        out.unlink()
        return text

    name_of = {hinted(()): "decimal", plain.read_text(): "normal"}      # "normal" wins if they are the same
    combos = list(itertools.product(*(VALUES[k] for k in KNOBS)))
    versions = {}
    with ThreadPoolExecutor(JOBS) as pool:
        for knobs, text in zip(combos, pool.map(hinted, combos)):
            version = name_of.setdefault(text, "fp-" + hashlib.sha1(text.encode()).hexdigest()[:6])
            versions[knobs] = version
            if version != "normal":
                (work / f"{version}.s").write_text(text)
    return versions


def record(name, version, work):
    """Record one version, the same way as record_wait.sh."""
    target = TRACES / f"{name}_{version}.champsim.xz"
    if target.exists():
        return
    _, _, start_at, count = PROGRAMS[name]
    asm, here = work / f"{version}.s", work / version
    here.mkdir()
    exe = here / version
    sh("gcc", "-static", "-no-pie", asm, "-o", exe)
    if version != "base" and sh(exe).stdout != sh(work / "base_exe").stdout:
        sys.exit(f"{name} {version}: the hints changed the program's answer")
    dr = Path(os.environ.get("DR", HOME / "pin-dl/dr/DynamoRIO-Linux-11.3.0-1"))
    env = dict(os.environ, DR=str(dr), PY=os.environ.get("PY", str(HOME / "pin-dl/venv/bin/python")))
    skip = 0
    if start_at:        # count the instructions before START_AT with a copy that exits there
        text, found = re.subn(rf"(?m)^(\s+call\s+){start_at}(\.[\w.]+)?$", r"\1exit", asm.read_text())
        if not found:
            sys.exit(f"{name} {version}: no call to {start_at}")
        (here / "count.s").write_text(text)
        sh("gcc", "-static", "-no-pie", here / "count.s", "-o", here / "count")
        counted = subprocess.run([dr / "bin64/drrun", "-c", dr / "samples/bin64/libinscount.so", "--", here / "count"],
                                 text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout
        skip = int(re.search(r"(\d+) instructions", counted)[1])
    sh("bash", REPO / "champsim/dynamorio/dr_trace/trace_dr.sh", "-o", here / "t", "-s", skip, "-t", count, "--", exe, env=env)
    length = (here / "t").stat().st_size // 64
    part = target.with_suffix(".part")
    with open(part, "wb") as f:
        subprocess.run(["xz", "-T2", "-1", "-c", here / "t"], stdout=f, check=True)
    (here / "t").unlink()
    if version == "base":
        (TRACES / f"{name}.log").write_text(f"base: {length} instructions\n")
    part.rename(target)
    print(f"{name} {version}: recorded {length} instructions, starting after {skip}", flush=True)


def record_all(names):
    with ThreadPoolExecutor(int(os.environ.get("RECORD_JOBS", 5))) as pool, tempfile.TemporaryDirectory() as tmp:
        jobs = []
        for name in names:
            work = Path(tmp) / name
            work.mkdir()
            versions = make_versions(name, work)
            sh("gcc", "-static", "-no-pie", work / "base.s", "-o", work / "base_exe")
            different = sorted(set(versions.values()) - {"normal"})
            write(TRACES / f"{name}_versions.csv", [{**dict(zip(KNOBS, knobs)), "version": v} for knobs, v in versions.items()])
            print(f"{name}: {len(different)} versions with hints", flush=True)
            jobs += [pool.submit(record, name, v, work) for v in ["base"] + different]
        for job in jobs:
            job.result()


class Program(wait_carbs.Program):
    def __init__(self, name, out):
        self.start(name, out)
        with open(TRACES / f"{name}_versions.csv") as f:
            rows = list(csv.DictReader(f))
        self.versions = {tuple(float(r[k]) for k in KNOBS): r["version"] for r in rows}

    def setting(self, knobs):
        version = self.versions[tuple(float(knobs[k]) for k in KNOBS)]
        if version == "normal" or knobs["boost"] == 500:
            return NORMAL
        return (version, SPEED[knobs["boost"]], knobs["dwell"] // 1000)

    def simulate_version(self, version, pool):
        """Every speed and dwell. A version whose hints are never reached needs one run."""
        first = (version, "2x", 0)
        pool.submit(self.simulate, first).result()
        run = self.runs[first]
        if run and run["changes"] == 0 and math.isclose(run["energy"], run["time_ps"]):     # never left the normal clock
            for other in itertools.product([version], PERIOD, VALUES["dwell"]):
                other = (*other[:2], other[2] // 1000)
                if other != first:
                    self.runs[other] = run
                    self.same.add(other)
            return
        with ThreadPoolExecutor(len(PERIOD)) as speeds:
            list(speeds.map(lambda speed: self.simulate_dwells(version, speed, pool), PERIOD))


class Table(wait_carbs.Table):
    n, o3 = dvfs_carbs.N_BITS, None
    decode = staticmethod(dvfs_carbs.decode)


def tune_all(out, names):
    programs = [Program(n, out) for n in names]
    with ThreadPoolExecutor(JOBS) as pool, ThreadPoolExecutor(500) as waiting:
        jobs = []
        for p in programs:
            jobs.append(pool.submit(p.simulate, NORMAL))
            jobs += [waiting.submit(p.simulate_version, v, pool) for v in sorted(set(p.versions.values()) - {"normal"})]
        for job in jobs:
            job.result()

    table, tuned, versions = [], [], []
    for p in programs:
        table += wait_carbs.table_rows(p)
        for name in TUNERS:
            tuned += wait_carbs.tune(p, name, Table)
        for version in sorted(set(p.versions.values())):
            knobs = [k for k, v in p.versions.items() if v == version]
            versions.append({"program": p.name, "version": version, "knob_settings": len(knobs),
                             **{f"example_{k}": f"{v:g}" for k, v in zip(KNOBS, knobs[0])}})
    write(out / "table.csv", table)
    write(out / "tuned.csv", tuned)
    write(out / "versions.csv", versions)
    wait_carbs.summary(programs, tuned, TUNERS)


def best_rows(path, ways=None):
    """Each program's best row of a table.csv; on a tie, the shorter dwell."""
    best = {}
    with open(path) as f:
        for row in csv.DictReader(f):
            if row["score"] and (ways is None or row["way"] in ways):
                key = (float(row["score"]), int(row["dwell_us"]))
                if row["program"] not in best or key < best[row["program"]][0]:
                    best[row["program"]] = (key, row)
    return {program: row for program, (_, row) in best.items()}


def first_results(program):
    """The best score dvfs_carbs.py found, from the final_report branch."""
    got = subprocess.run(["git", "-C", str(REPO), "show", f"origin/final_report:champsim/final_report/results/clock/{program}/carbs.json"],
                         text=True, capture_output=True)
    if got.returncode:
        return None
    data = json.loads(got.stdout)
    score, key = min((v, k) for k, v in data["cache"].items() if v is not None)
    return score, data["detail"][key]


def compare(folder):
    fixed, learner = best_rows(folder / "fixed/table.csv"), best_rows(folder / "learner/table.csv")
    flags = best_rows(HERE / "static-clock-tuning/table.csv", ("normal", "boost-all", "skips", "skip-chase", "skip-lookup"))
    rows = []
    for program in sorted(learner):
        first = first_results(program)
        row = {"program": program, "first_score": "", "first_speed": "", "first_dwell_us": "", "first_clock_changes": ""}
        if first:
            knobs = first[1]["knobs"]
            row.update(first_score=round(first[0], 4), first_speed=SPEED[knobs["boost"]],
                       first_dwell_us=knobs["dwell"] // 1000, first_clock_changes=first[1]["transitions"])
        for label, best in (("rerun", fixed.get(program)), ("rerun_learner", learner[program]), ("new_flags_learner", flags.get(program))):
            row[f"{label}_score"] = best["score"] if best else ""
            row[f"{label}_best"] = " ".join([best["way"]] + ([best["speed"], f"dwell{best['dwell_us']}us"] if best["way"] != "normal" else [])) if best else ""
        rows.append(row)
    write(folder / "compare.csv", rows)
    columns = ["first_score", "rerun_score", "rerun_learner_score", "new_flags_learner_score"]
    print("| Program | " + " | ".join(columns) + " |\n|---|" + "---:|" * len(columns))
    for row in rows:
        print(f"| {row['program']} | " + " | ".join(f"{float(row[c]):.3f}" if row[c] != "" else "-" for c in columns) + " |")
    for label, chosen in (("programs with all four", [r for r in rows if all(r[c] != "" for c in columns)]),
                          ("the first 13", [r for r in rows if r["first_score"] != ""]),
                          ("wait_carbs.py's 16", [r for r in rows if r["new_flags_learner_score"] != ""])):
        print(f"| average, {label} ({len(chosen)}) | " + " | ".join(
            f"{average([float(r[c]) for r in chosen]):.3f}" if all(r[c] != "" for r in chosen) else "-" for c in columns) + " |")


def main():
    if len(sys.argv) < 2 or sys.argv[1].startswith("-"):
        sys.exit(__doc__)
    if sys.argv[1] == "compare":
        return compare(Path(sys.argv[2]))
    names = sys.argv[2:] or list(PROGRAMS)
    record_all(names) if sys.argv[1] == "record" else tune_all(Path(sys.argv[1]), names)


if __name__ == "__main__":
    main()
