#!/usr/bin/env python3
"""Per-instruction prefetcher hints, chosen from measured misses.

Region hints give one setting to a whole loop or function. A loop often holds loads
that want different prefetchers (a stream next to a pointer chase), so this tunes the
k load instructions with the most L1D misses one by one instead.

The search costs the same whatever k is (budget B, every simulation counts):

1. Global (9 + G sims): the staged tuner on one global hint. Its 9 tier-1 probes
   (off, nextline x2, stride x3, markov x3) run first, then G tries of its tiers 2
   and 3 on the best engine (--global-tries, default 16). Every global run records
   each instruction's L1D misses. The best global hint becomes the default for all
   instructions without their own hint.
2. Pick: the k instructions with the most misses with prefetching off (the untuned
   run). Nothing is added later; refining may only change or drop their hints.
3. Assign (1 sim): give each picked instruction the global hint (probe or the tuned
   default) under which it missed least; no hint if that is the default.
4. Refine (the rest): greedy moves, instructions in miss order, kept only if the whole
   program gets faster: next-best probe, level +-2, fill=l2, or drop the hint.

Misses only guide the search; cycles decide. Needs a simulator built with the current
knobbed module (KNOBBED_PC_HINTS and KNOBBED_PC_STATS).

  insn_tuning.py --kernel k --trace t --binary b --out o.json --k 16 --budget 40
"""
import argparse
import hashlib
import json
import random
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import knob_carbs as kc  # noqa: E402

PROBE_STATS = 4096  # instructions reported per probe run (enough to cover any k used)


def probe_ids():
    """The 9 staged tier-1 probes as config ids, in a fixed order."""
    base = kc.fields(kc.DEFAULT_ID)
    ids = []
    for source, settings in kc.STAGED_PROBES.items():
        for extra in settings:
            ids.append(kc.canonical(kc.pack(dict(base, source=source, **extra))))
    return ids


def hints_text(hints):
    return "".join(
        f"{pc:#x} {kc.decode(cid)[0]}\n" for pc, cid in sorted(hints.items())
    )


def variants(cid):
    """Small changes to one instruction's hint: level +-2 and fill=l2."""
    f = kc.fields(cid)
    if f["source"] == 0:
        return []
    out = [
        kc.canonical(kc.pack(dict(f, level=f["level"] + d)))
        for d in (-2, 2)
        if 0 <= f["level"] + d < 8
    ]
    if f["fill"] != 3:  # 3 = l2
        out.append(kc.canonical(kc.pack(dict(f, fill=3))))
    return out


class Tuner:
    def __init__(self, sim, k, budget, seed, global_tries=16):
        self.sim, self.k, self.budget, self.global_tries = sim, k, budget, global_tries
        self.rng = random.Random(seed)
        self.trace, self.best = [], float("inf")
        self.globals = {}  # cid -> (cycles, {pc: misses}) for every global hint run

    def eval(self, default_cid, hints, stats=0):
        if len(self.trace) >= self.budget:
            return None
        hint, insert = kc.decode(default_cid)
        if hints:
            text = hints_text(hints)
            key = f"insn:{default_cid}:" + hashlib.sha256(text.encode()).hexdigest()
        else:
            text, key = None, str(default_cid)
        cycles = self.sim.run(hint, key, insert, pc_hints_text=text, pc_stats=stats)
        if cycles is not None and cycles < self.best:
            self.best = cycles
        self.trace.append(self.best)
        if not hints:
            self.globals[default_cid] = (cycles, self.sim.pc_misses.get(key, {}))
        return cycles, key

    def tune_global(self, probes):
        """Staged tiers 2 and 3 on the best probe's engine, global_tries evaluations."""
        outer = self

        class LUT:
            def evaluate(self, cid):
                r = outer.eval(kc.canonical(int(cid)), {}, stats=PROBE_STATS)
                return None if r is None else r[0]

        st = kc.Staged(LUT(), self.global_tries, self.rng.randrange(1 << 30))
        live = {c: v for c, v in self.globals.items() if v[0] is not None and c != 0}
        if not live or self.global_tries <= 0:
            return
        base = kc.fields(min(live, key=lambda c: live[c][0]))
        st.best_d = None
        try:
            tier2 = kc.TIER2_CONFIRMING if base["source"] >= 2 else kc.TIER2_ALL
            st.tune_tier(base, tier2, round(self.global_tries * 7 / 11), self.rng.randrange(1 << 30))
            if st.best_d is not None and st.best_d["source"] == base["source"] and st.best < live[kc.canonical(kc.pack(base))][0]:
                base = st.best_d
            st.tune_tier(base, kc.TIER3, self.global_tries - len(st.trace), self.rng.randrange(1 << 30))
        except kc._BudgetSpent:
            pass

    def run(self):
        probes = probe_ids()
        for cid in probes:
            self.eval(cid, {}, stats=PROBE_STATS)
        probe = {c: self.globals[c] for c in probes}
        off_misses = probe[probes[0]][1]
        self.tune_global(probes)
        valid = {c: v for c, v in self.globals.items() if v[0] is not None}
        default = min(valid, key=lambda c: valid[c][0])
        candidates = [c for c in probes if c in valid] + ([default] if default not in probes else [])
        picked = sorted(off_misses, key=lambda pc: (-off_misses[pc], pc))[: self.k]
        picked = [pc for pc in picked if off_misses[pc] > 0]
        # per instruction: probes ranked by that instruction's own misses
        ranked = {
            pc: sorted(candidates, key=lambda c: (valid[c][1].get(pc, 0), c != default, candidates.index(c)))
            for pc in picked
        }
        hints = {pc: ranked[pc][0] for pc in picked if ranked[pc][0] != default}
        current = valid[default][0]
        state = {"default": default, "hints": {}}
        if hints and len(self.trace) < self.budget:
            r = self.eval(default, hints)
            if r and r[0] is not None and r[0] < current:
                current, state["hints"] = r[0], dict(hints)
        hints = dict(state["hints"])
        assigned = dict(hints)
        # refine: round-robin over the picked instructions, most misses first. Each
        # instruction tries its next-best probes first, then small variants of its
        # current hint and dropping it, in seed-dependent order.
        tried = set()  # (pc, current hint, move)
        progress = True
        while len(self.trace) < self.budget and progress:
            progress = False
            for pc in picked:
                if len(self.trace) >= self.budget:
                    break
                cur = hints.get(pc, default)
                other = variants(cur) + ([None] if pc in hints else [])
                self.rng.shuffle(other)
                moves = [c for c in ranked[pc][1:3] if c != cur] + other
                moves = [m for m in moves if (pc, cur, m) not in tried]
                if not moves:
                    continue
                mv = moves[0]
                tried.add((pc, cur, mv))
                trial = dict(hints)
                if mv is None or mv == default:
                    trial.pop(pc, None)
                else:
                    trial[pc] = mv
                progress = True
                if trial == hints:
                    continue
                r = self.eval(default, trial)
                if r and r[0] is not None and r[0] < current:
                    current, hints = r[0], trial
        while len(self.trace) < self.budget:
            self.trace.append(self.best)
        return {
            "trace": self.trace,
            "cycles": current,
            "default": kc.decode(default)[0],
            "picked": [hex(pc) for pc in picked],
            "assigned": {hex(pc): kc.decode(c)[0] for pc, c in assigned.items()},
            "hints": {hex(pc): kc.decode(c)[0] for pc, c in hints.items()},
            "probe_cycles": {kc.decode(c)[0]: v[0] for c, v in probe.items()},
            "global_cycles": valid[default][0],
            "off_misses": {hex(pc): off_misses[pc] for pc in picked},
        }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kernel", required=True)
    ap.add_argument("--trace", required=True)
    ap.add_argument("--binary", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--k", type=int, default=16, help="instructions to hint (default 16)")
    ap.add_argument("--budget", type=int, default=40)
    ap.add_argument("--seeds", type=int, default=2)
    ap.add_argument("--global-tries", type=int, default=16,
                    help="tries tuning the global default after the 9 probes (default 16)")
    ap.add_argument("--warmup", type=int, required=True)
    ap.add_argument("--sim", type=int, required=True)
    args = ap.parse_args()
    if args.k < 1 or args.global_tries < 0 or args.budget < len(probe_ids()) + args.global_tries + 1:
        ap.error(f"--k must be >= 1 and --budget >= 9 + --global-tries + 1")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    sim = kc.Simulator(args.binary, args.trace, args.warmup, args.sim, out)
    ref = {
        "prefetch_off": sim.run("source=off", "off"),
        "default_hint": sim.run("", "default"),
    }
    results = [None] * args.seeds
    lock = threading.Lock()

    def save():
        with lock, sim.lock:
            done = [r for r in results if r is not None]
            data = {
                "kernel": args.kernel,
                "k": args.k,
                "budget": args.budget,
                "seeds": args.seeds,
                "warmup": args.warmup,
                "sim": args.sim,
                "identity": sim.identity,
                "reference": ref,
                "runs": done,
                "cache": dict(sim.cache),
                "pc_misses": {k: {str(pc): n for pc, n in v.items()} for k, v in sim.pc_misses.items()},
            }
            if done:
                data["best"] = min(done, key=lambda r: r["cycles"])
            out.write_text(json.dumps(data))

    def one(seed):
        results[seed] = Tuner(sim, args.k, args.budget, seed, args.global_tries).run()
        save()

    # seeds share the probes (cached), so run seed 0 first, then the rest side by side
    one(0)
    with ThreadPoolExecutor(max(1, args.seeds - 1)) as ex:
        list(ex.map(one, range(1, args.seeds)))
    save()
    best = min(r["cycles"] for r in results)
    print(f"{args.kernel}: k={args.k} best {best:.0f} cycles, "
          f"{ref['prefetch_off'] / best:.3f}x over prefetch off ({sim.runs} simulations)")


if __name__ == "__main__":
    main()
