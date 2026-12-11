#!/usr/bin/env python3
"""Learn a set-dueling config list for a trace, then compare it with fixed settings.

Uses a simulator built from champsim_config_duel.json (next_n_line in L1I, the
Entangling data prefetcher in L1D; see modules/prefetcher/set_duel.h). For each trace:

  learn    one screening run (DUEL_SCREEN_OUT): 16 candidate configs per cache share
           the sets, reshuffled every epoch; writes both caches' configs, fewest
           misses first, and the instructions with the most L1D misses.
  default  both prefetchers at their built-in knobs, no dueling
  off      both prefetchers off
  best     the top config of each list, applied to the whole cache (no dueling)
  duel     N-way set dueling among the top N configs of each list (DUEL_CONFIGS)

  run_set_duel.py --binary ~/champsim-duel/bin/champsim_duel --out results/ \\
      --warmup 2000000 --sim 10000000 trace1.xz trace2.xz ...
"""
import argparse
import json
import lzma
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CYCLES = re.compile(r"^CPU 0 cumulative IPC: [0-9.]+ instructions: \d+ cycles: (\d+)", re.M)
DUEL_ENV = ("DUEL_SCREEN_OUT", "DUEL_CONFIGS", "DUEL_N", "DUEL_POOL", "NNL_DEGREE",
            "NNL_DISTANCE", "EDP_ENABLED", "EDP_MAX_REQUESTS_PER_TARGET",
            "EDP_L1_FILL_THRESHOLD_PERCENT")


# pfbench kernels whose first traversal is what a Markov-style prefetcher learns from
HALF_WARMUP = ("chase", "jump", "mixload", "spmv")


def records(path):
    """Instructions in a ChampSim trace."""
    if str(path).endswith(".xz"):
        n = 0
        with lzma.open(path, "rb") as f:
            while chunk := f.read(1 << 24):
                n += len(chunk)
        return n // 64
    return os.path.getsize(path) // 64


def lengths(args, trace):
    """(warmup, sim) for a trace: fixed, or a fraction of the trace (--warmup-frac)."""
    if args.warmup_frac is None:
        return args.warmup, args.sim
    n = records(trace)
    frac = 0.5 if Path(trace).name.startswith(HALF_WARMUP) else args.warmup_frac
    warm = int(n * frac)
    return warm, n - warm - 1  # stay inside the trace so ChampSim never replays it


def simulate(args, trace, log, **env):
    e = {k: v for k, v in os.environ.items() if k not in DUEL_ENV}
    e.update({k: str(v) for k, v in env.items()})
    if args.epoch:
        e["DUEL_EPOCH"] = str(args.epoch)
    warm, sim = lengths(args, trace)
    p = subprocess.run([args.binary, "--warmup-instructions", str(warm),
                        "--simulation-instructions", str(sim), str(trace)],
                       env=e, capture_output=True, text=True)
    log.write_text(p.stdout + p.stderr)
    m = CYCLES.search(p.stdout)
    if p.returncode or not m:
        raise RuntimeError(f"{trace}: simulation failed, see {log}")
    return int(m.group(1))


def top_config(path):
    for line in Path(path).read_text().splitlines():
        line = line.split("#")[0].strip()
        if line:
            return dict(kv.split("=", 1) for kv in line.split())
    raise RuntimeError(f"{path} has no configs")


def one(args, trace):
    name = Path(trace).name.split(".champsim")[0]
    d = Path(args.out) / name
    d.mkdir(parents=True, exist_ok=True)
    prefix = d / "list"
    r = {"trace": str(trace)}
    with ThreadPoolExecutor(3) as ex:
        learn = ex.submit(simulate, args, trace, d / "learn.log", DUEL_SCREEN_OUT=prefix,
                          DUEL_PC_STATS=args.pc_stats)
        default = ex.submit(simulate, args, trace, d / "default.log")
        off = ex.submit(simulate, args, trace, d / "off.log", NNL_DEGREE=0, EDP_ENABLED=0)
        r["learn"], r["default"], r["off"] = learn.result(), default.result(), off.result()
    i, dd = top_config(f"{prefix}.cpu0_L1I"), top_config(f"{prefix}.cpu0_L1D")
    r["best_l1i"], r["best_l1d"] = i, dd
    with ThreadPoolExecutor(2) as ex:
        best = ex.submit(simulate, args, trace, d / "best.log",
                         NNL_DEGREE=i["degree"], NNL_DISTANCE=i["distance"],
                         EDP_ENABLED=dd["enabled"], EDP_MAX_REQUESTS_PER_TARGET=dd["max_requests"],
                         EDP_L1_FILL_THRESHOLD_PERCENT=dd["l1_fill"])
        duel = ex.submit(simulate, args, trace, d / "duel.log", DUEL_CONFIGS=prefix, DUEL_N=args.n)
        r["best"], r["duel"] = best.result(), duel.result()
    (d / "result.json").write_text(json.dumps(r, indent=1))
    print(f"{name:28s} speedup over off: default {r['off'] / r['default']:.3f}  "
          f"best {r['off'] / r['best']:.3f}  duel {r['off'] / r['duel']:.3f}  "
          f"(learning run {r['off'] / r['learn']:.3f})", flush=True)
    return r


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("traces", nargs="+")
    ap.add_argument("--binary", default=os.path.expanduser("~/champsim-duel/bin/champsim_duel"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--warmup", type=int, default=2_000_000)
    ap.add_argument("--sim", type=int, default=10_000_000)
    ap.add_argument("--warmup-frac", type=float, default=None,
                    help="warm up on this fraction of each trace and simulate the rest "
                         "(0.5 for pfbench chase/jump/mixload/spmv); overrides --warmup/--sim")
    ap.add_argument("--epoch", type=int, default=0,
                    help="DUEL_EPOCH: demand accesses per epoch (default: the module's 8192)")
    ap.add_argument("--n", type=int, default=4, help="configs per cache in the duel (default 4)")
    ap.add_argument("--pc-stats", type=int, default=16, help="instructions with the most misses to record")
    ap.add_argument("--jobs", type=int, default=4, help="traces at once (each runs up to 3 simulations)")
    args = ap.parse_args()
    with ThreadPoolExecutor(args.jobs) as ex:
        results = list(ex.map(lambda t: one(args, t), args.traces))
    Path(args.out, "summary.json").write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    main()
