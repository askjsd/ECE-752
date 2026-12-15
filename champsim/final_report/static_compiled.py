#!/usr/bin/env python3
"""Static tuning with the hints compiled into the program: every setting CARBS tries is a new
binary and a new trace.

For one benchmark (built from source by compiled.py):

0. Prepare (once per benchmark, shared by both caches; `--cache prep`):
   build it with no hints, trace it, and simulate with prefetching off while counting misses per
   load PC (L1D) and per 4 KiB code chunk (L1I). The k loads and k chunks with the most misses
   (at least 1% / 0.25% of all misses) become hint slots: a load slot is one instruction, a chunk
   slot is every function that starts in that chunk. The base build has every slot, with no
   setting in it; off, default and the learner run on its trace, and every tuned build keeps the
   same slots, so all of them share one code layout.
1. Global, CARBS (--global-budget builds): the program-wide setting is compiled in at the trace's
   first instruction. EDP: enabled, max_requests, l1_fill (6 bits); next-N-line: degree,
   distance (5 bits). "Off" comes first.
2. Assign: each slot gets the sampled setting under which its own misses were lowest (if that is
   not the global best).
3. Refine (--refine-budget builds): greedy in miss order, a change is kept only if the program
   gets faster.

A cache with under 0.5 misses per kilo-instruction with prefetching off is not tuned: its global
setting is the faster of off and default, compiled in the same way.

    static_compiled.py --suite pfbench --name stream_fwd --cache prep --out DIR
    static_compiled.py --suite pfbench --name stream_fwd --cache l1d --out DIR
"""
import argparse
import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import compiled  # noqa: E402
import hint_pass  # noqa: E402
from static_tuning import Space, _Adapter, _BudgetSpent, name, tuners  # noqa: E402

CHUNK = 4096


def code(cache, cfg):
    """Marker payload for a setting of the Space."""
    if cache == "l1d":
        return hint_pass.edp_cfg(cfg["enabled"], cfg["max_requests"], cfg["l1_fill"])
    return hint_pass.nln_cfg(cfg["degree"], cfg["distance"])


def rule_for(suite, nm):
    for s, n, _, rule in common.traces():
        if (s, n) == (suite, nm):
            return rule
    raise SystemExit(f"{suite}/{nm} is not in the report")


def stats_env():
    return {"EDP_PC_STATS": 4096, "NNL_PC_STATS": 65536, "NNL_PC_GRAIN": 64}


def prepare(a, out):
    r = compiled.recipe(a.suite, a.name)
    if r is None:
        raise SystemExit(f"{a.suite}/{a.name}: no source recipe")
    rule = rule_for(a.suite, a.name)
    plain = compiled.build(r, None)
    tp = compiled.trace(r, plain)
    warm, sim = rule(compiled.instructions(tp))
    off = common.simulate(tp, warm, sim, dict(stats_env(), EDP_ENABLED=0, NNL_DEGREE=0), tag="prep")
    idx = compiled.index(plain)
    where = {pc: (f, i) for f, pcs in idx.items() for i, pc in enumerate(pcs)}
    starts = sorted((pcs[0], f) for f, pcs in idx.items() if pcs and not f.endswith("@plt") and f != ".plt")
    slots = {"l1d": [], "l1i": []}
    mpki = {}
    for cache, tag in (("l1d", "L1D"), ("l1i", "L1I")):
        total = off[f"{cache}_miss"]
        mpki[cache] = 1000.0 * total / max(1, off["instructions"])
        if mpki[cache] < a.min_mpki:
            continue
        floor = (0.01 if cache == "l1d" else 0.0025) * max(1, total)
        if cache == "l1d":
            ranked = sorted(((m, int(k, 16)) for k, (_, m) in off["pc"][tag].items()), reverse=True)
            for m, pc in ranked:
                if m < floor or len(slots[cache]) >= a.k:
                    break
                if pc in where:
                    f, i = where[pc]
                    slots[cache].append({"id": f"{f}+{i}", "func": f, "idx": i, "misses": m})
        else:
            chunks = {}
            for k, (_, m) in off["pc"][tag].items():
                chunks[int(k, 16) // CHUNK] = chunks.get(int(k, 16) // CHUNK, 0) + m
            for c, m in sorted(chunks.items(), key=lambda kv: -kv[1]):
                if m < floor or len(slots[cache]) >= a.k:
                    break
                funcs = [f for pc, f in starts if pc // CHUNK == c]
                if funcs:
                    slots[cache].append({"id": hex(c * CHUNK), "funcs": funcs, "misses": m})
    prep = {"suite": a.suite, "name": a.name, "recipe": r, "plain_trace": str(tp), "off_mpki": mpki,
            "slots": slots}
    base_spec = make_spec(prep, {}, {})
    base = compiled.build(r, base_spec)
    prep["base_trace"] = str(compiled.trace(r, base))
    prep["base_binary"] = str(base)
    prep["warmup"], prep["sim"] = rule(compiled.instructions(prep["base_trace"]))
    (out / "prep.json").write_text(json.dumps(prep, indent=1))
    print(f"  {a.suite}/{a.name}: {len(slots['l1d'])} load slots, {len(slots['l1i'])} code slots, "
          f"off MPKI L1D {mpki['l1d']:.2f} L1I {mpki['l1i']:.2f}")
    return prep


def make_spec(prep, glob, hints):
    """glob: {"edp": payload, "nln": payload}; hints: {slot id: payload}."""
    loads = [{"func": s["func"], "idx": s["idx"], "cfg": hints.get(s["id"], 0)} for s in prep["slots"]["l1d"]]
    funcs = [{"func": f, "cfg": hints.get(s["id"], 0)} for s in prep["slots"]["l1i"] for f in s["funcs"]]
    return {"start_symbol": prep["recipe"]["start"], "global": dict(glob), "loads": loads, "funcs": funcs}


class Tuner:
    def __init__(self, a, prep, out):
        self.a, self.prep, self.out = a, prep, out
        self.cache = a.cache
        self.space = Space(a.cache)
        self.gkey = "edp" if a.cache == "l1d" else "nln"
        self.slots = prep["slots"][a.cache]
        self.r = prep["recipe"]
        self.sims = 0
        self.history = []
        self.global_runs = {}
        # slot -> PCs it covers in every build (all builds share the base layout)
        idx = compiled.index(prep["base_binary"])
        self.slot_pcs = {}
        for s in self.slots:
            if a.cache == "l1d":
                self.slot_pcs[s["id"]] = {idx[s["func"]][s["idx"]]}
            else:
                lines = set()
                for f in s["funcs"]:
                    pcs = idx.get(f, [])
                    if pcs:
                        lines.update(range(pcs[0] >> 6, (pcs[-1] >> 6) + 1))
                self.slot_pcs[s["id"]] = lines

    def run(self, glob_cfg, hints=None, label=""):
        hints = hints or {}
        spec = make_spec(self.prep, {self.gkey: code(self.cache, glob_cfg)},
                         {k: code(self.cache, c) for k, c in hints.items()})
        t = compiled.build_and_trace(self.r, spec)
        res = common.simulate(t, self.prep["warmup"], self.prep["sim"], stats_env(), tag=f"compiled-{self.cache}")
        self.sims += 1
        cyc = res["cycles"] if res else math.inf
        self.history.append((label or name(glob_cfg) + (f" +{len(hints)} hints" if hints else ""), cyc, str(t)))
        print(f"  [{self.sims:3d}] {self.history[-1][0]:60s} {cyc}", flush=True)
        return res

    def slot_misses(self, res, sid):
        tag = self.cache.upper()
        keys = self.slot_pcs[sid]
        tot = 0
        for k, (_, m) in res["pc"][tag].items():
            v = int(k, 16)
            if (v if self.cache == "l1d" else v >> 6) in keys:
                tot += m
        return tot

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
        mpki = self.prep["off_mpki"][self.cache]
        off = self.run(sp.off, label="off")
        self.global_runs[name(sp.off)] = (sp.off, off)
        result = {"cache": self.cache, "off_mpki": mpki, "warmup": self.prep["warmup"], "sim": self.prep["sim"]}
        if mpki < a.min_mpki:
            d = self.run(sp.default, label="default")
            pick, cyc = (sp.off, off["cycles"]) if off["cycles"] < d["cycles"] else (sp.default, d["cycles"])
            result.update(tuned=False, reason=f"{mpki:.2f} misses per kilo-instruction with prefetching off",
                          global_cfg=pick, hints={}, cycles=cyc, default_cycles=d["cycles"])
            return self.finish(result)

        try:
            tuners.carbs(_Adapter(self, sp), 8 * a.global_budget, a.seed, bootstrap=True)
        except _BudgetSpent:
            pass
        ranked = sorted(((r["cycles"], k) for k, (c, r) in self.global_runs.items() if r), key=lambda t: t[0])
        best_cyc, best_key = ranked[0]
        gbest = self.global_runs[best_key][0]
        default_run = self.global_runs.get(name(sp.default))
        default_cyc = default_run[1]["cycles"] if default_run and default_run[1] else None

        per_slot = {}
        for s in self.slots:
            options = sorted((self.slot_misses(r, s["id"]), r["cycles"], kk)
                             for kk, (c, r) in self.global_runs.items() if r)
            per_slot[s["id"]] = [self.global_runs[kk][0] for _, _, kk in options]
        hints = {k: o[0] for k, o in per_slot.items() if o and name(o[0]) != name(gbest)}
        cur, cur_cyc = {}, best_cyc
        if hints:
            r = self.run(gbest, hints, label=f"assign {len(hints)} hints on {name(gbest)}")
            if r and r["cycles"] < cur_cyc:
                cur, cur_cyc = dict(hints), r["cycles"]
        order = [s["id"] for s in self.slots]
        budget = a.refine_budget
        while budget > 0 and order:
            k = order.pop(0)
            now = name(cur.get(k, gbest))
            moves = [None] if k in cur else []
            moves += [c for c in per_slot.get(k, []) if name(c) not in (now, name(gbest))][:1]
            for mv in moves:
                if budget <= 0:
                    break
                trial = dict(cur)
                if mv is None:
                    trial.pop(k, None)
                else:
                    trial[k] = mv
                r = self.run(gbest, trial, label=f"refine {k} -> {'drop' if mv is None else name(mv)}")
                budget -= 1
                if r and r["cycles"] < cur_cyc:
                    cur, cur_cyc = trial, r["cycles"]
        result.update(tuned=True, global_cfg=gbest, hints=cur, cycles=cur_cyc, global_cycles=best_cyc,
                      default_cycles=default_cyc)
        return self.finish(result)

    def finish(self, result):
        result["sims"] = self.sims
        result["history"] = self.history
        result["global_code"] = code(self.cache, result["global_cfg"])
        result["hint_codes"] = {k: code(self.cache, c) for k, c in result["hints"].items()}
        (self.out / f"static_{self.cache}.json").write_text(json.dumps(result, indent=1))
        print(f"  => {name(result['global_cfg'])} + {len(result['hints'])} hints: {result['cycles']} cycles "
              f"(default {result.get('default_cycles')}), {self.sims} builds")
        return result


def static_spec(prep, parts):
    """Spec with the tuned settings of the given caches ({"l1d": static_l1d.json, ...})."""
    glob, hints = {}, {}
    for cache, res in parts.items():
        glob["edp" if cache == "l1d" else "nln"] = res["global_code"]
        hints.update(res["hint_codes"])
    return make_spec(prep, glob, hints)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--suite", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--cache", choices=["prep", "l1d", "l1i"], required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--global-budget", type=int, default=16)
    ap.add_argument("--refine-budget", type=int, default=8)
    ap.add_argument("--k", type=int, default=16)
    ap.add_argument("--min-mpki", type=float, default=0.5)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    if a.cache == "prep":
        prepare(a, out)
        return
    prep = json.loads((out / "prep.json").read_text())
    Tuner(a, prep, out).tune()


if __name__ == "__main__":
    main()
