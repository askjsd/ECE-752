#!/usr/bin/env python3
"""CARBS tunes gcc optimization flags per benchmark, then measures the best build with prefetching.

The flag space is 24 flags: every flagbench candidate (benchmarks/flagbench/flags.py) except
prefetch-loop-arrays (a no-op on x86-64), plus tree-pre, inline-small-functions, reorder-blocks,
tree-loop-distribution and if-conversion. None changes program results. Bit j on = -f<flag>, off =
-fno-<flag>, passed on top of the benchmark's own flags (compiled.recipe).
CARBS starts from the benchmark's usual build, whose bits come from `gcc -Q --help=optimizers`.

Different flags run different numbers of instructions for the same work, so every build is scored
on the cycles of its whole region of interest (ROI), with default prefetching. Only benchmarks
whose trace holds the complete ROI qualify; marathon (traced for its first 20M instructions) and
any other trace cut by its instruction cap are skipped.

For each benchmark, the usual build and the best flag build each run with prefetching off, at
default and with the learner (DUEL_LEARN=1). Every sample is kept.

    flags_carbs.py [--jobs 20] [--budget 24] [--only suite,suite]

Output: results/flags/<suite>/<name>/flags.json, results/flags/summary.json
"""
import argparse
import json
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent / "benchmarks"))
import common  # noqa: E402
import compiled  # noqa: E402
from flagbench import flags as fb  # noqa: E402
from flagbench import tuners  # noqa: E402

OUT = HERE / "results" / "flags"
FLAGS = [f for f in fb.CANDIDATES if f != "prefetch-loop-arrays"] + [
    "tree-pre", "inline-small-functions", "reorder-blocks", "tree-loop-distribution", "if-conversion"]
lock = threading.Lock()


def log(msg):
    with lock:
        print(msg, flush=True)


def defaults(cflags, names):
    """Which of the flags are on in a build with these cflags."""
    out = subprocess.run(["gcc", *cflags, "-Q", "--help=optimizers"], capture_output=True, text=True).stdout
    table = {}
    for line in out.splitlines():
        m = re.match(r"\s+-f(\S+?)\s+\[?(enabled|disabled)\]?", line)
        if m:
            table[m.group(1)] = m.group(2) == "enabled"
    d = {f: table.get(f, False) for f in names}
    # gcc -Q says -O3 enables unroll-loops, but plain -O3 builds as if it were off (flags.py)
    if "-O3" in cflags and "unroll-loops" in d:
        d["unroll-loops"] = False
    for c in cflags:  # explicit -f / -fno- in the recipe win
        for f in names:
            if c == f"-f{f}":
                d[f] = True
            elif c == f"-fno-{f}":
                d[f] = False
    return d


class Bench:
    def __init__(self, suite, name, rule, a):
        self.suite, self.name, self.rule, self.a = suite, name, rule, a
        self.r = compiled.recipe(suite, name)
        self.names = list(FLAGS)
        base = defaults(self.r["cflags"], self.names)
        self.base_cid = sum(1 << j for j, f in enumerate(self.names) if base[f])
        self.samples = {}  # cid -> record
        self.n, self.o3 = len(self.names), self.base_cid

    def flags_of(self, cid):
        return [f"-f{f}" if (cid >> j) & 1 else f"-fno-{f}" for j, f in enumerate(self.names)]

    def recipe_for(self, cid):
        return dict(self.r, cflags=list(self.r["cflags"]) + self.flags_of(cid))

    def run(self, cid, env, tag):
        t = compiled.build_and_trace(self.recipe_for(cid), None)
        n = compiled.instructions(t)
        res = common.simulate(t, 0, n - 1, env, tag=tag)
        return t, n, res

    # flagbench.tuners LUT interface
    def evaluate(self, cid):
        if cid not in self.samples:
            if len(self.samples) >= self.a.budget:
                raise _Spent
            t, n, res = self.run(cid, {}, "flags")
            self.samples[cid] = {"cid": cid, "flags": self.flags_of(cid), "instructions": n,
                                 "cycles": res["cycles"] if res else None, "trace": str(t)}
            log(f"  {self.suite}/{self.name} [{len(self.samples):2d}] {res['cycles'] if res else 'FAILED'}")
        return self.samples[cid]["cycles"]

    def bits(self, cid):
        return np.array([(cid >> j) & 1 for j in range(self.n)], dtype=np.int8)


class _Spent(Exception):
    pass


def tune(b):
    d = OUT / b.suite / b.name
    d.mkdir(parents=True, exist_ok=True)
    if (d / "flags.json").exists():
        return json.loads((d / "flags.json").read_text())
    base_trace = compiled.build_and_trace(b.r, None)
    if compiled.instructions(base_trace) >= b.r["count"] - 1000:
        rec = {"suite": b.suite, "name": b.name, "skipped": "trace is cut by its instruction cap (ROI incomplete)"}
        (d / "flags.json").write_text(json.dumps(rec, indent=1))
        log(f"skip {b.suite}/{b.name}: ROI incomplete")
        return rec
    b.evaluate(b.base_cid)
    try:
        tuners.carbs(b, 8 * b.a.budget, b.a.seed, bootstrap=True)
    except _Spent:
        pass
    ok = [s for s in b.samples.values() if s["cycles"]]
    best = min(ok, key=lambda s: s["cycles"])
    evals = {}
    for which, cid in (("usual", b.base_cid), ("best", best["cid"])):
        for cfg, env in (("off", {"EDP_ENABLED": 0, "NNL_DEGREE": 0}), ("default", {}), ("dyn", {"DUEL_LEARN": "1"})):
            t, n, res = b.run(cid, env, f"flags-{cfg}")
            evals[f"{which}/{cfg}"] = {"cycles": res["cycles"] if res else None, "instructions": n,
                                       "l1d_miss": res and res["l1d_miss"], "l1i_miss": res and res["l1i_miss"]}
    rec = {"suite": b.suite, "name": b.name, "flag_names": b.names, "usual_cid": b.base_cid,
           "usual_flags": b.flags_of(b.base_cid), "best_cid": best["cid"], "best_flags": best["flags"],
           "samples": sorted(b.samples.values(), key=lambda s: s["cycles"] or 1e30), "evals": evals}
    (d / "flags.json").write_text(json.dumps(rec, indent=1))
    u, bb = evals["usual/default"]["cycles"], evals["best/default"]["cycles"]
    log(f"tuned {b.suite}/{b.name}: best flags {100 * (u / bb - 1):+.1f}% at default prefetching")
    return rec


def summarize(recs):
    def gm(xs):
        xs = [x for x in xs if x]
        return float(np.exp(np.mean(np.log(xs)))) if xs else None

    groups = {}
    for r in recs:
        if "evals" not in r:
            continue
        e = {k: v["cycles"] for k, v in r["evals"].items()}
        if not all(e.values()):
            continue
        ref = e["usual/off"]
        row = {k: ref / v for k, v in e.items()}  # speedup over usual flags, no prefetching
        for g in (r["suite"], "all"):
            groups.setdefault(g, []).append(row)
    out = {g: {k: gm([row[k] for row in rows]) for k in rows[0]} | {"n": len(rows)} for g, rows in groups.items()}
    skipped = [f"{r['suite']}/{r['name']}" for r in recs if "skipped" in r]
    summary = {"speedup_over_usual_flags_no_prefetch": out, "skipped": skipped}
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jobs", type=int, default=20)
    ap.add_argument("--budget", type=int, default=24, help="distinct flag builds CARBS may try")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    entries = [t for t in common.traces() if (not a.only or t[0] in a.only.split(",")) and t[0] != "marathon"
               and compiled.recipe(t[0], t[1]) is not None]
    benches = [Bench(s, n, rule, a) for s, n, _, rule in entries]
    with ThreadPoolExecutor(a.jobs) as ex:
        recs = list(ex.map(tune, benches))
    summarize(recs)


if __name__ == "__main__":
    main()
