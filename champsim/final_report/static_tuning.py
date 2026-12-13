#!/usr/bin/env python3
"""Static (offline) tuning of EDP (L1D) or next-N-line (L1I) for one trace, per instruction.

Three steps, all scored on simulated cycles (lower is better), every simulation counted:

1. Global, CARBS (--global-budget sims): CARBS searches the cache's global knobs, starting from
   the default setting. EDP: enabled, max_requests (1..16), l1_fill (0..100), 6 bits.
   next-N-line: degree (0..16), distance (1..8), 5 bits. "Off" is always one of the samples:
   it is the run that says which instructions miss. Every run records each instruction's
   (EDP: load PC) or code chunk's (next-N-line: NNL_PC_GRAIN bytes, default 4 KiB) misses.
2. Pick + assign (1 sim): the k instructions/chunks with the most misses with prefetching off
   each get the setting, among those CARBS sampled, under which they missed least. No hint if
   that is the global best.
3. Refine (--refine-budget sims): greedy, in miss order. Try dropping a hint, or the
   instruction's next-best setting; keep a change only if the whole program gets faster.

A cache with almost no misses (under 0.5 per kilo-instruction with prefetching off) is not
tuned: its static setting is the faster of off and default.

The other cache keeps its default settings while one cache is tuned.

  static_tuning.py --trace t.champsim.xz --warmup W --sim S --cache l1d --out dir
"""
import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent / "benchmarks"))
import common  # noqa: E402
from flagbench import tuners  # noqa: E402

GRAY = lambda i: i ^ (i >> 1)  # noqa: E731


def ungray(g):
    i = 0
    while g:
        i ^= g
        g >>= 1
    return i


class Space:
    """A Gray-coded bit space over a cache's global knobs."""

    def __init__(self, cache):
        self.cache = cache
        if cache == "l1d":
            self.fields = [("enabled", [0, 1]), ("max_requests", [1, 2, 3, 4, 6, 8, 12, 16]), ("l1_fill", [0, 25, 50, 100])]
            self.default = {"enabled": 1, "max_requests": 16, "l1_fill": 50}
            self.off = {"enabled": 0, "max_requests": 16, "l1_fill": 50}
        else:
            self.fields = [("degree", [0, 1, 2, 3, 4, 6, 8, 16]), ("distance", [1, 2, 4, 8])]
            self.default = {"degree": 1, "distance": 1}
            self.off = {"degree": 0, "distance": 1}
        self.widths = [int(math.log2(len(v))) for _, v in self.fields]
        self.n = sum(self.widths)
        self.o3 = self.encode(self.default)

    def decode(self, cid):
        cfg, pos = {}, 0
        for (name, vals), w in zip(self.fields, self.widths):
            cfg[name] = vals[ungray((cid >> pos) & ((1 << w) - 1))]
            pos += w
        return self.canonical(cfg)

    def encode(self, cfg):
        cid, pos = 0, 0
        for (name, vals), w in zip(self.fields, self.widths):
            cid |= GRAY(vals.index(cfg[name])) << pos
            pos += w
        return cid

    def canonical(self, cfg):
        """Settings that simulate identically map to one representative."""
        if self.cache == "l1d" and not cfg["enabled"]:
            return dict(self.off)
        if self.cache == "l1i" and cfg["degree"] == 0:
            return dict(self.off)
        return cfg

    def env(self, cfg):
        if self.cache == "l1d":
            return {"EDP_ENABLED": cfg["enabled"], "EDP_MAX_REQUESTS_PER_TARGET": cfg["max_requests"],
                    "EDP_L1_FILL_THRESHOLD_PERCENT": cfg["l1_fill"]}
        return {"NNL_DEGREE": cfg["degree"], "NNL_DISTANCE": cfg["distance"]}

    def hint_line(self, key, cfg):
        return key + " " + " ".join(f"{k}={v}" for k, v in cfg.items())


def name(cfg):
    return ",".join(f"{k}={v}" for k, v in cfg.items())


class Tuner:
    def __init__(self, a):
        self.a = a
        self.space = Space(a.cache)
        self.CACHE = a.cache.upper()
        self.prefix = "EDP" if a.cache == "l1d" else "NNL"
        self.out = Path(a.out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.sims = 0
        self.history = []  # (label, cycles)
        self.global_runs = {}  # name(cfg) -> (cfg, result)

    def base_env(self):
        e = {f"{self.prefix}_PC_STATS": 4096}
        if self.a.cache == "l1i":
            e["NNL_PC_GRAIN"] = self.a.grain
        return e

    def run(self, cfg, hints=None, label=""):
        env = self.base_env()
        env.update(self.space.env(cfg))
        if hints:
            f = self.out / f"hints_{self.a.cache}_{len(self.history)}.txt"
            f.write_text("".join(self.space.hint_line(k, c) + "\n" for k, c in sorted(hints.items())))
            env[f"{self.prefix}_PC_HINTS"] = str(f)
        r = common.simulate(self.a.trace, self.a.warmup, self.a.sim, env, tag=f"static-{self.a.cache}")
        self.sims += 1
        cyc = r["cycles"] if r else math.inf
        self.history.append((label or name(cfg) + (f" +{len(hints)} hints" if hints else ""), cyc))
        print(f"  [{self.sims:3d}] {self.history[-1][0]:60s} {cyc}", flush=True)
        return r

    # CARBS evaluates bit patterns; this adapter turns one into a simulation. The space is
    # small, so CARBS often re-samples a setting it has seen: that costs no simulation, and the
    # search stops once it has spent its budget of distinct settings.
    def evaluate(self, cid):
        cfg = self.space.decode(cid)
        key = name(cfg)
        if key not in self.global_runs:
            if len(self.global_runs) >= self.a.global_budget:
                raise _BudgetSpent
            self.global_runs[key] = (cfg, self.run(cfg))
        r = self.global_runs[key][1]
        return r["cycles"] if r else None

    def tune(self):
        a, sp = self.a, self.space
        # off first: it says which instructions miss, and gates the whole search
        off = self.run(sp.off, label="off")
        self.global_runs[name(sp.off)] = (sp.off, off)
        miss_key = f"{a.cache}_miss"
        mpki = 1000.0 * off[miss_key] / max(1, off["instructions"])
        result = {"cache": a.cache, "trace": str(a.trace), "warmup": a.warmup, "sim": a.sim, "off_mpki": mpki,
                  "grain": a.grain if a.cache == "l1i" else 1}
        if mpki < a.min_mpki:
            # nothing to tune: keep whichever of off and default is faster
            d = self.run(sp.default, label="default")
            pick, cyc = (sp.off, off["cycles"]) if off["cycles"] < d["cycles"] else (sp.default, d["cycles"])
            result.update(tuned=False, reason=f"{mpki:.2f} misses per kilo-instruction with prefetching off",
                          global_cfg=pick, hints={}, cycles=cyc, default_cycles=d["cycles"])
            return self.finish(result)

        # 1. CARBS on the global knobs (bootstraps from the default)
        lut = _Adapter(self, sp)
        try:
            tuners.carbs(lut, 8 * a.global_budget, a.seed, bootstrap=True)
        except _BudgetSpent:
            pass
        ranked = sorted(((r["cycles"], k) for k, (c, r) in self.global_runs.items() if r), key=lambda t: t[0])
        best_cyc, best_key = ranked[0]
        gbest = self.global_runs[best_key][0]
        default_cyc = self.global_runs[name(sp.default)][1]["cycles"]

        # 2. pick the k keys that miss most with prefetching off; give each its best setting
        cache_tag = self.CACHE
        off_pc = off["pc"][cache_tag]
        # only keys with at least --min-share of all misses: a hint on a rare instruction cannot pay back
        # the simulation spent on it
        floor = a.min_share * max(1, off[miss_key])
        keys = [k for k, (acc, m) in sorted(off_pc.items(), key=lambda kv: -kv[1][1]) if m >= floor][: a.k]
        per_key = {}
        for k in keys:
            options = []
            for kk, (c, r) in self.global_runs.items():
                if not r:
                    continue
                m = r["pc"][cache_tag].get(k, [0, 0])[1]
                options.append((m, r["cycles"], kk))
            options.sort()
            per_key[k] = [self.global_runs[kk][0] for _, _, kk in options]
        hints = {k: opts[0] for k, opts in per_key.items() if opts and name(opts[0]) != name(gbest)}
        cur_hints, cur_cyc = {}, best_cyc
        if hints:
            r = self.run(gbest, hints, label=f"assign {len(hints)} hints on {name(gbest)}")
            if r and r["cycles"] < cur_cyc:
                cur_hints, cur_cyc = dict(hints), r["cycles"]

        # 3. refine: greedy, keys in miss order
        order = list(keys)
        budget = a.refine_budget
        while budget > 0 and order:
            k = order.pop(0)
            now = name(cur_hints.get(k, gbest))
            moves = [None] if k in cur_hints else []  # None = drop the hint
            moves += [c for c in per_key.get(k, []) if name(c) not in (now, name(gbest))][:1]
            for mv in moves:
                if budget <= 0:
                    break
                trial = dict(cur_hints)
                if mv is None:
                    trial.pop(k, None)
                else:
                    trial[k] = mv
                r = self.run(gbest, trial, label=f"refine {k} -> {'drop' if mv is None else name(mv)}")
                budget -= 1
                if r and r["cycles"] < cur_cyc:
                    cur_hints, cur_cyc = trial, r["cycles"]

        result.update(tuned=True, global_cfg=gbest, hints=cur_hints, cycles=cur_cyc, global_cycles=best_cyc,
                      default_cycles=default_cyc, picked=keys,
                      off_misses={k: off_pc[k][1] for k in keys})
        return self.finish(result)

    def finish(self, result):
        result["sims"] = self.sims
        result["history"] = self.history
        hints = result["hints"]
        hf = self.out / f"best_hints_{self.a.cache}.txt"
        hf.write_text("".join(self.space.hint_line(k, c) + "\n" for k, c in sorted(hints.items())))
        result["hint_file"] = str(hf) if hints else None
        result["env"] = self.space.env(result["global_cfg"])
        (self.out / f"static_{self.a.cache}.json").write_text(json.dumps(result, indent=1))
        print(f"  => {name(result['global_cfg'])} + {len(hints)} hints: {result['cycles']} cycles "
              f"(default {result.get('default_cycles')}), {self.sims} sims")
        return result


class _BudgetSpent(Exception):
    pass


class _Adapter:
    """What flagbench.tuners expects of a LUT."""

    def __init__(self, tuner, space):
        self.t, self.n, self.o3 = tuner, space.n, space.o3

    def evaluate(self, cid):
        return self.t.evaluate(cid)

    def bits(self, cid):
        return np.array([(cid >> j) & 1 for j in range(self.n)], dtype=np.int8)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trace", required=True)
    ap.add_argument("--warmup", type=int, required=True)
    ap.add_argument("--sim", type=int, required=True)
    ap.add_argument("--cache", choices=["l1d", "l1i"], required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--global-budget", type=int, default=16, help="sims for CARBS, including the off run")
    ap.add_argument("--refine-budget", type=int, default=8)
    ap.add_argument("--k", type=int, default=16)
    ap.add_argument("--grain", type=int, default=4096, help="next-N-line hint chunk in bytes")
    ap.add_argument("--min-mpki", type=float, default=0.5)
    ap.add_argument("--min-share", type=float, default=None,
                    help="smallest share of all misses a hinted key needs (default 1%% L1D, 0.25%% L1I)")
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    if a.min_share is None:
        a.min_share = 0.01 if a.cache == "l1d" else 0.0025
    Tuner(a).tune()


if __name__ == "__main__":
    main()
