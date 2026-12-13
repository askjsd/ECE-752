#!/usr/bin/env python3
"""Clock analysis for the final report: CARBS tunes the DVFS compiler pass on each flagbench kernel,
then the best clock-boosted binary is run with the prefetcher configurations to see how clock
boosting and prefetching combine.

1. dvfs_carbs.py (CARBS only) on each kernel's C source, minimizing ED2P against the unhinted
   binary at the base clock (2 GHz). Each sample compiles, runs the boost pass, traces with
   DynamoRIO and simulates.
2. For the best setting: the unhinted and the hinted trace, each with prefetching off, default
   and the online learner (dyn). Time, energy (dvfs_energy.py model), EDP and ED2P for each.
   Static per-instruction hints are not applied here: they are tied to the instruction addresses
   of the binary they were tuned on, and these kernels are rebuilt.

  run_clock.py [--jobs 4] [--budget 24]
"""
import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "dvfs"))
import common  # noqa: E402
from dvfs_energy import metrics, parse_time_at_period  # noqa: E402

KERNELS = HERE.parent.parent / "benchmarks" / "flagbench" / "kernels"
OUT = HERE / "results" / "clock"
BASE = 500
PREFETCH = {"off": {"EDP_ENABLED": "0", "NNL_DEGREE": "0"}, "default": {}, "dyn": {"DUEL_LEARN": "1"}}


def sim(trace, warm, n, env):
    full = {k: v for k, v in os.environ.items() if not k.startswith(("DUEL_", "EDP_", "NNL_", "CHAMPSIM_DVFS"))}
    full.update(env, LD_LIBRARY_PATH=common.LIBS)
    p = subprocess.run([common.BINARY, "--warmup-instructions", str(warm), "--simulation-instructions", str(n), str(trace)],
                       env=full, capture_output=True, text=True)
    lines = [l for l in p.stdout.splitlines() if "DVFS transitions" in l]
    if not lines:
        return None
    tap, trans = parse_time_at_period(lines[-1])
    r = common.parse(p.stdout)
    r.update(metrics(tap, BASE, static_frac=0.3), transitions=trans)
    r.pop("pc", None)
    return r


def kernel(src, a):
    k = src.stem
    d = OUT / k
    d.mkdir(parents=True, exist_ok=True)
    carbs = d / "carbs.json"
    if not carbs.exists():
        with open(d / "carbs.log", "w") as f:
            subprocess.run([sys.executable, str(HERE.parent / "dvfs" / "dvfs_carbs.py"), str(src), "--out", str(carbs),
                            "--tuners", "carbs", "--seeds", "1", "--budget", str(a.budget), "--metric", "ed2p",
                            "--binary", common.BINARY, "--workdir", str(d / "work")], stdout=f, stderr=subprocess.STDOUT,
                           env=dict(os.environ, LD_LIBRARY_PATH=common.LIBS))
    if not carbs.exists():
        print(f"{k}: tuning failed, see {d / 'carbs.log'}", flush=True)
        return
    c = json.loads(carbs.read_text())
    best = min(((v, key) for key, v in c["cache"].items() if v is not None), default=(1.0, None))
    knobs = c["detail"].get(best[1], {}).get("knobs") if best[1] else None
    hinted = (d / "work" / f"h_{best[1].split('|')[2]}.champsim") if (best[1] and best[0] < 1.0) else None
    rec = {"kernel": k, "best_ed2p_ratio": best[0], "knobs": knobs, "carbs_trace": c["traces"]["carbs"],
           "detail": c["detail"].get(best[1], {}) if best[1] else {}, "runs": {}}
    warm, n = 100_000, 5_000_000
    for pf, env in PREFETCH.items():
        rec["runs"][f"base/{pf}"] = sim(d / "work" / "baseline.champsim", warm, n,
                                        dict(env, CHAMPSIM_DVFS_PERIODS_PS=f"{BASE},{BASE}"))
        if hinted:
            rec["runs"][f"boost/{pf}"] = sim(hinted, warm, n, dict(
                env, CHAMPSIM_DVFS_PERIODS_PS=f"{BASE},{knobs['boost']}", CHAMPSIM_DVFS_PENALTY_NS="2000",
                CHAMPSIM_DVFS_MIN_DWELL_NS=str(knobs["dwell"])))
    (d / "report.json").write_text(json.dumps(rec, indent=1))
    print(f"{k}: best ED2P ratio {best[0]:.3f} {knobs}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--budget", type=int, default=24)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    for v in ("DR", "PY"):
        if v not in os.environ:
            sys.exit(f"set {v} (see champsim/dvfs/README.md)")
    srcs = [p for p in sorted(KERNELS.glob("k_*.c")) if not a.only or p.stem in a.only.split(",")]
    with ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(lambda s: kernel(s, a), srcs))


if __name__ == "__main__":
    main()
