#!/usr/bin/env python3
"""Run the flagbench tuners (CARBS, random search, hill climbing) and a staged tuner over the
knobbed prefetcher's knobs instead of compiler flags.   (v3 knob space; earlier versions
are kept as knob_carbs_v1.py and knob_carbs_v2.py because their results are still on disk.)

The tuners in flagbench/tuners.py search a space of N on/off "flags" and only need an
object with .n, .o3, .evaluate(config_id), .bits(config_id) and .to_id(bits). Here a
config id is a 13-bit pattern that is decoded into a KNOBBED_HINT string plus the
KNOBBED_INSERT setting, and evaluate() runs champsim_knobbed on one trace and returns
cycles (lower is better).

Bit layout (least significant bit first). Ordered fields use Gray code so that
neighbouring values differ by one bit.

  bits 0-2   source    one bit per engine: bit 0 nextline, bit 1 stride, bit 2 markov.
                       The highest set bit wins (markov > stride > nextline); none set
                       is off. Every engine is one bit flip away from any setting. (v2
                       packed source into 2 bits, so markov needed BOTH bits on: CARBS,
                       which learns each bit separately, never found it.)
  bit  3     trigger   0 tagged, 1 access
  bits 4-6   level     aggressiveness ladder 0-7 (Gray coded); see knobbed.cc for rungs
  bits 7-8   fill      0 always L1D, 1 gated low, 2 gated high, 3 always L2 (Gray coded)
  bit  9     throttle  0 off, 1 on (can only step the level down, never above `level`)
  bit  10    confirm   0 -> 1, 1 -> 2   (stride and markov only)
  bit  11    fallback  0 off, 1 next-line fallback when the engine has nothing to issue
  bit  12    insert    0 prefetch fills MRU, 1 prefetch fills LRU (lru_pf replacement)

canonical(cid) maps every config to one representative of the configs that simulate
identically: the source bits become one-hot, and fields that cannot affect the result
are zeroed (everything when the source is off; confirm and fallback for next-line).
Equivalent configs share one simulation, and the distinct-config count (2,305, as in
v2) is exact.

Parallelism: --jobs simulations run at once. The exhaustive sweep uses all of them,
and the tuner runs (4 tuners x --seeds) run side by side, each one still sequential
inside. Results do not depend on --jobs: every tuner has its own seeded RNG and
every simulation is deterministic. Two runs that ask for the same config at the same
time share one simulation.

Trace length: if --warmup + --sim is longer than the trace, both are scaled down
to fit (same ratio), because ChampSim would otherwise replay the trace from its
start. Uncompressed traces are sized from the file (64 bytes per instruction);
.xz traces are decompressed once to count.

Usage (one trace; run_knob_tuning_windows.py runs several traces at once):
  knob_carbs.py --kernel k_mix --trace k_mix.trace --out results/knob-carbs/k_mix.json
  knob_carbs.py --kernel k_mix --trace k_mix.trace --out ... --exhaustive --jobs 8
  knob_carbs.py --summarize results/knob-carbs        # table over every *.json there
"""
import argparse
import json
import math
import os
import random
import re
import statistics
import lzma
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # repo root, for flagbench.tuners
from flagbench import tuners  # noqa: E402

N_BITS = 13
ENCODING = "v3"

# How much each v3 bit matters, measured, not guessed (bit order as in the layout above).
# For each of the 58 pfbench traces, every bit was flipped one at a time from 5 starting
# configs (module default, best found, 3 random): 3,770 flips. The value is the mean
# |ln(cycles_after / cycles_before)| of a flip, scaled so the largest is 1.0.
# Bits near 0 are dead moves: trigger and insert change cycles by less than 0.5% in
# about 80% of flips. The source bits are low partly because of the encoding:
# under stride or markov, flipping a lower source bit changes nothing.
# Not used by any tuner. Tested in CARBS (2026-11-28, 58 traces x 5 seeds, budget 20,
# cross-validated weights): weighting the credit or the sampling made CARBS worse
# (speedup over off 1.350x plain vs 1.329x / 1.311x), mainly on chase/jump. See
# KNOB_TUNING_README.md section D. Re-measure after changing the knob space or simulator.
KNOB_WEIGHTS = (
    0.113,  # 0  source: nextline bit
    0.388,  # 1  source: stride bit
    1.000,  # 2  source: markov bit
    0.030,  # 3  trigger
    0.168,  # 4  level, Gray bit 0
    0.379,  # 5  level, Gray bit 1
    0.368,  # 6  level, Gray bit 2
    0.424,  # 7  fill, Gray bit 0
    0.218,  # 8  fill, Gray bit 1
    0.385,  # 9  throttle
    0.868,  # 10 confirm
    0.584,  # 11 fallback
    0.036,  # 12 insert
)
SOURCE = ["off", "nextline", "stride", "markov"]
TRIGGER = ["tagged", "access"]
FILL = ["l1d", "low", "high", "l2"]


def gray(n):
    return n ^ (n >> 1)


def ungray(g):
    n = 0
    while g:
        n ^= g
        g >>= 1
    return n


def source_of(bits3):
    """3 source bits -> source index (0 off, 1 nextline, 2 stride, 3 markov): highest set bit wins."""
    return 3 if bits3 & 4 else 2 if bits3 & 2 else 1 if bits3 & 1 else 0


def fields(cid):
    """config id -> dict of decoded field values."""
    f = lambda lo, n: (cid >> lo) & ((1 << n) - 1)  # noqa: E731
    return dict(source=source_of(f(0, 3)), trigger=f(3, 1), level=ungray(f(4, 3)), fill=ungray(f(7, 2)),
                throttle=f(9, 1), confirm=f(10, 1), fallback=f(11, 1), insert=f(12, 1))


def pack(d):
    """Field values -> the canonical id (one-hot source bits)."""
    src = (0, 1, 2, 4)[d["source"]]
    return (src | (d["trigger"] << 3) | (gray(d["level"]) << 4) | (gray(d["fill"]) << 7)
            | (d["throttle"] << 9) | (d["confirm"] << 10) | (d["fallback"] << 11) | (d["insert"] << 12))


def canonical(cid):
    """One id per group of configs that simulate identically."""
    d = fields(int(cid))
    if d["source"] == 0:  # prefetching off: nothing else matters
        return 0
    if d["source"] == 1:  # next-line has no stride/link to confirm and never falls back
        d["confirm"] = 0
        d["fallback"] = 0
    return pack(d)


def decode(cid):
    """config id -> (KNOBBED_HINT string, KNOBBED_INSERT value)."""
    d = fields(cid)
    hint = ",".join([
        "source=" + SOURCE[d["source"]],
        "trigger=" + TRIGGER[d["trigger"]],
        f"level={d['level']}",
        "fill=" + FILL[d["fill"]],
        f"throttle={d['throttle']}",
        f"confirm={1 + d['confirm']}",
        f"fallback={d['fallback']}",
    ])
    return hint, ("lru" if d["insert"] else "mru")


def all_canonical():
    """Every distinct config in the space (the exhaustive sweep set)."""
    return sorted({canonical(i) for i in range(1 << N_BITS)})


# The module's built-in default hint (what KNOBBED_HINT="" gives), as a config id.
DEFAULT_ID = pack(dict(source=2, trigger=0, level=1, fill=1, throttle=1, confirm=1, fallback=0, insert=0))


# The knobs as the multi-value tuner sees them: (field, number of options, ordered).
# Values are the field values of fields()/pack(), so a sampled dict packs straight to an id.
KNOBS = (("source", 4, False), ("trigger", 2, False), ("level", 8, True), ("fill", 4, True),
         ("throttle", 2, False), ("confirm", 2, False), ("fallback", 2, False), ("insert", 2, False))


def carbs_multi(lut, budget, seed, knobs=KNOBS, base=None, neighbours=0.0,
                eta=0.9, h=5, gamma=0.9, eps=0.005, k=None):
    """CARBS with multi-value knobs (Li, Gao and Wong, the multi-value extension).

    Each knob j with M options keeps a probability vector P_j (sums to 1, starts
    uniform) instead of one probability per bit. A try draws one option per knob from
    P_j; the k knobs whose largest probability is highest take that option instead
    (the multi-value form of CARBS forcing its top-k flags on). Updates follow
    flagbench's binary CARBS (Case 1 / Case 2, history h, decay gamma, threshold eps)
    with the paper's rule: the selected option m* is "enabled" and gets step*R, every
    other option gets -step*R/(M-1), so P_j still sums to 1. For M = 2 this is exactly
    the binary update.

    neighbours > 0 (ordered knobs only, i.e. level and fill): the options next to m*
    get `neighbours` times m*'s share, so level 5 and 6 learn from each other the way
    their shared Gray-code bits did. 0 is the paper's rule.

    knobs/base let a caller tune a subset (e.g. one tier of a staged search): fields not
    in `knobs` are taken from `base`. Every evaluation counts, repeats included.
    Returns the best-so-far trace, like flagbench's tuners."""
    rng = np.random.default_rng(seed)
    k = max(1, round(0.1 * len(knobs))) if k is None else k
    P = [np.full(m, 1.0 / m) for _, m, _ in knobs]

    def target(j, opt):
        """Share of an update that each option of knob j gets when opt is selected."""
        _, m, ordered = knobs[j]
        t = np.zeros(m)
        t[opt] = 1.0
        if ordered and neighbours:
            for o in (opt - 1, opt + 1):
                if 0 <= o < m:
                    t[o] = neighbours
        return t / t.sum()

    def nudge(j, opt, delta):
        t = target(j, opt)
        m = len(t)
        P[j] += delta * (t - (1.0 - t) / (m - 1))  # sums to 0; paper's rule when t is one-hot
        np.clip(P[j], 0.0, 1.0, out=P[j])
        P[j] /= P[j].sum()

    best, best_t, trace, hist = math.inf, math.inf, [], []
    while len(trace) < budget:
        top = set(np.argsort([-p.max() for p in P], kind="stable")[:k].tolist())
        opts = [int(np.argmax(P[j])) if j in top else int(rng.choice(len(P[j]), p=P[j]))
                for j in range(len(knobs))]
        d = dict(base or {})
        d.update({name: o for (name, _, _), o in zip(knobs, opts)})
        t = lut.evaluate(pack(d))
        if t is not None and t < best:
            best = t
        trace.append(best)
        if t is None:
            continue
        for i, (po, pt) in enumerate(reversed(hist[-h:]), start=1):
            lr = eta * gamma ** (i - 1)
            if abs(t - pt) / pt > eps:  # Case 1: move toward the faster of the two
                R = pt / t if t < pt else -t / pt
                sel = [j for j in range(len(knobs)) if opts[j] != po[j]]
            else:  # Case 2: no real difference; push the shared settings away
                R = -t / (best_t if math.isfinite(best_t) else t)
                sel = [j for j in range(len(knobs)) if opts[j] == po[j]]
            for j in sel:
                nudge(j, opts[j], lr / len(sel) * R)
        hist.append((opts, t))
        best_t = min(best_t, t)
    return trace


RECORD_BYTES = 64  # one ChampSim input_instr


def trace_records(path):
    """Number of instructions in a ChampSim trace (.xz is decompressed once to count)."""
    path = str(path)
    if path.endswith(".xz"):
        n = 0
        with lzma.open(path, "rb") as f:
            while True:
                chunk = f.read(1 << 24)
                if not chunk:
                    break
                n += len(chunk)
        return n // RECORD_BYTES
    return os.path.getsize(path) // RECORD_BYTES


def fit_to_trace(warmup, sim, records):
    """Scale warmup and sim down (same ratio) so that they fit in the trace."""
    if records <= 0 or warmup + sim <= records:
        return warmup, sim
    w = int(records * warmup / (warmup + sim))
    return w, max(1, records - w)


class Simulator:
    """Runs champsim_knobbed on one trace with a given hint; caches results on disk.

    Safe to call from several threads: results are cached under a lock, and a config
    that is already being simulated is waited for rather than simulated twice."""

    def __init__(self, binary, trace, warmup, sim, cache_path):
        self.binary, self.trace, self.warmup, self.sim = binary, trace, warmup, sim
        self.cache_path = Path(cache_path)
        self.cache = {}
        # What the cached cycles depend on. A cache is reused only if all of it matches:
        # config ids only mean something within one encoding, and cycles change with the
        # trace (re-made traces keep their name), the simulator and the instruction counts.
        tp, bp = Path(trace), Path(binary)
        self.identity = {"encoding": ENCODING, "trace": str(tp.resolve()),
                         "trace_bytes": tp.stat().st_size, "trace_mtime": int(tp.stat().st_mtime),
                         "binary": str(bp.resolve()), "binary_mtime": int(bp.stat().st_mtime),
                         "warmup": warmup, "sim": sim}
        if self.cache_path.exists():
            old = json.loads(self.cache_path.read_text())
            if old.get("identity") == self.identity:
                self.cache = old.get("cache", {})
            elif old.get("cache"):
                print(f"{self.cache_path.name}: trace, simulator, encoding or length changed; "
                      f"not reusing its {len(old['cache'])} cached results", flush=True)
        self.runs = 0
        self.lock = threading.Lock()
        self.inflight = {}  # key -> Event set when that simulation finishes

    def run(self, hint, key, insert="mru"):
        """Return cycles for `hint` (a KNOBBED_HINT string) or None on failure."""
        with self.lock:
            if key in self.cache:
                return self.cache[key]
            ev = self.inflight.get(key)
            owner = ev is None
            if owner:
                ev = self.inflight[key] = threading.Event()
        if not owner:
            ev.wait()
            with self.lock:
                return self.cache.get(key)
        try:
            env = dict(os.environ, KNOBBED_HINT=hint, KNOBBED_INSERT=insert)
            out = subprocess.run(
                [self.binary, "--warmup-instructions", str(self.warmup),
                 "--simulation-instructions", str(self.sim), self.trace],
                env=env, capture_output=True, text=True,
            ).stdout
            m = re.search(r"^CPU 0 cumulative IPC: [0-9.]+ instructions: \d+ cycles: (\d+)", out, re.M)
            cycles = float(m.group(1)) if m else None
            with self.lock:
                self.runs += 1
                self.cache[key] = cycles
            return cycles
        finally:
            with self.lock:
                del self.inflight[key]
            ev.set()


class KnobLUT:
    """The interface flagbench.tuners expects, backed by live simulation."""

    def __init__(self, sim):
        self.n = N_BITS
        self.o3 = DEFAULT_ID  # only used if a tuner bootstraps from it; we pass bootstrap=False
        self.sim = sim
        self.evals = 0

    def evaluate(self, cid):
        self.evals += 1
        cid = canonical(int(cid))  # equivalent configs share one simulation
        hint, insert = decode(cid)
        return self.sim.run(hint, str(cid), insert)

    def bits(self, cid):
        return np.array([(cid >> j) & 1 for j in range(self.n)], dtype=np.int8)

    @staticmethod
    def to_id(bits):
        return int(sum(int(b) << j for j, b in enumerate(bits)))


# ---- staged tuner -------------------------------------------------------------------
# Tier 1 tries every engine at a few fixed, spread-out settings and locks the best engine.
# Tier 2 runs CARBS on that engine's own knobs (level, plus confirm and fallback for
# stride/markov). Tier 3 runs CARBS on fill and throttle. Trigger and insert stay at the
# module default (they barely matter, see KNOB_WEIGHTS). Plain CARBS learns all 13 bits at
# once and cannot tell which bit made a config faster; staging keeps each update to a few
# related knobs, and fixes the engine before tuning knobs whose meaning depends on it.

# Tier 1 probes per engine (field values as in fields()). Most use confirm=1 (field 0):
# on chase/jump markov does nothing with confirm=2, so probing only the module default
# would lock in the wrong engine. 1 + 2 + 3 + 3 = 9 tries.
_PROBES_SR = (dict(level=3, confirm=0, fallback=0), dict(level=6, confirm=0, fallback=1),
              dict(level=1, confirm=1, fallback=0))
STAGED_PROBES = {0: ({},), 1: (dict(level=1), dict(level=5)), 2: _PROBES_SR, 3: _PROBES_SR}
# Tiers 2 and 3 as (field, n_bits, gray coded); trigger/insert are not tuned.
TIER2_ALL = (("level", 3, True),)
TIER2_CONFIRMING = (("level", 3, True), ("confirm", 1, False), ("fallback", 1, False))
TIER3 = (("fill", 2, True), ("throttle", 1, False))


class _BudgetSpent(Exception):
    pass


class Staged:
    """One staged tuning run. Every evaluation counts against the budget, repeats
    included, the same as for flagbench's tuners, so traces are comparable."""

    def __init__(self, lut, budget, seed):
        self.lut, self.budget, self.rng = lut, budget, random.Random(seed)
        self.trace, self.best, self.best_d = [], math.inf, None

    def eval(self, d):
        if len(self.trace) >= self.budget:
            raise _BudgetSpent
        t = self.lut.evaluate(pack(d))
        if t is not None and t < self.best:
            self.best, self.best_d = t, dict(d)
        self.trace.append(self.best)
        return t

    def tune_tier(self, base, knobs, tries, seed):
        """Multi-value CARBS over `knobs`: level (8 options) and fill (4) each keep one
        probability per option; every other field comes from `base`."""
        outer = self

        class Tier:
            def evaluate(s, cid):
                return outer.eval(fields(cid))

        carbs_multi(Tier(), tries, seed, knobs=[(f, 1 << nb, g) for f, nb, g in knobs], base=base)

    def tune_tier_bits(self, base, knobs, tries, seed):
        """Bit CARBS (flagbench) over `knobs`, as on main; kept for comparison."""
        n = sum(nb for _, nb, _ in knobs)
        outer = self

        class Tier:
            def __init__(s):
                s.n, s.o3 = n, 0

            def bits(s, cid):
                return np.array([(cid >> j) & 1 for j in range(n)], dtype=np.int8)

            @staticmethod
            def to_id(bits):
                return int(sum(int(b) << j for j, b in enumerate(bits)))

            def evaluate(s, cid):
                d, lo = dict(base), 0
                for f, nb, g in knobs:
                    v = (int(cid) >> lo) & ((1 << nb) - 1)
                    d[f] = ungray(v) if g else v
                    lo += nb
                return outer.eval(d)

        tuners.carbs(Tier(), tries, seed, bootstrap=False)

    def run(self):
        default = fields(DEFAULT_ID)
        engine_best = {}
        try:
            for eng, probes in STAGED_PROBES.items():  # tier 1
                for pr in probes:
                    d = dict(default, source=eng, **pr)
                    t = self.eval(d)
                    if t is not None and (eng not in engine_best or t < engine_best[eng][0]):
                        engine_best[eng] = (t, d)
            live = {e: v for e, v in engine_best.items() if e}  # never lock "off"
            eng = min(live, key=lambda e: live[e][0]) if live else default["source"]
            base = dict(live[eng][1]) if live else dict(default)
            left = self.budget - len(self.trace)
            tier2 = TIER2_CONFIRMING if eng >= 2 else TIER2_ALL
            self.tune_tier(base, tier2, round(left * 7 / 11), self.rng.randrange(1 << 30))
            if self.best_d is not None and self.best_d["source"] == eng:
                base = dict(self.best_d)
            self.tune_tier(base, TIER3, self.budget - len(self.trace), self.rng.randrange(1 << 30))
        except _BudgetSpent:
            pass
        self.trace += [self.best] * (self.budget - len(self.trace))
        return self.trace


def staged(lut, budget, seed, **_):
    """Staged tuner: engine first (9 tries), then 7/11 of the rest on the engine's own
    knobs, then the rest on fill and throttle (7 and 4 tries at budget 20). On this
    branch tiers 2 and 3 use multi-value CARBS (carbs_multi) instead of bit CARBS."""
    return Staged(lut, budget, seed).run()


def run_kernel(args):
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    warmup, simn = args.warmup, args.sim
    records = trace_records(args.trace)
    if warmup + simn > records:
        warmup, simn = fit_to_trace(warmup, simn, records)
        print(f"{args.kernel}: trace has {records} instructions; using warmup {warmup} + sim {simn} "
              f"instead of {args.warmup} + {args.sim} so ChampSim does not replay it", flush=True)
    sim = Simulator(args.binary, args.trace, warmup, simn, out)
    with ThreadPoolExecutor(2) as ex:
        f_off = ex.submit(sim.run, "source=off", "off")
        f_def = ex.submit(sim.run, "", "default")
        ref = {"prefetch_off": f_off.result(), "default_hint": f_def.result()}
    tuner_fns = (("carbs", tuners.carbs, {"bootstrap": False}),
                 ("random", tuners.random_search, {}),
                 ("hillclimb", tuners.hill_climb, {}),
                 ("staged", staged, {}))
    # one slot per (tuner, seed), filled as runs finish; seed order is kept
    results = {name: [None] * args.seeds for name, _, _ in tuner_fns}
    save_lock = threading.Lock()

    def save():
        with save_lock, sim.lock:
            data = json.dumps({"kernel": args.kernel, "reference": ref,
                               "traces": {k: [t for t in v if t is not None] for k, v in results.items()},
                               "cache": dict(sim.cache), "budget": args.budget, "seeds": args.seeds,
                               "warmup": warmup, "sim": simn, "trace_records": records,
                               "identity": sim.identity,
                               "n_bits": N_BITS, "encoding": ENCODING})
        with save_lock:
            out.write_text(data)

    if args.exhaustive:  # ground truth: simulate every distinct config once
        todo = [c for c in all_canonical() if str(c) not in sim.cache]
        print(f"{args.kernel}: exhaustive sweep, {len(todo)} configs left of {len(all_canonical())}", flush=True)
        def one(cid):
            hint, insert = decode(cid)
            sim.run(hint, str(cid), insert)
        with ThreadPoolExecutor(args.jobs) as ex:
            for i, _ in enumerate(ex.map(one, todo), 1):
                if i % 50 == 0:
                    save()

    def tune(name, fn, kw, seed):
        results[name][seed] = fn(KnobLUT(sim), args.budget, seed, **kw)
        save()

    # Each tuner run is sequential (every step depends on the last), but the 4 x seeds
    # runs are independent, so they run side by side, up to --jobs at once.
    with ThreadPoolExecutor(max(1, args.jobs)) as ex:
        futs = [ex.submit(tune, name, fn, kw, seed)
                for name, fn, kw in tuner_fns for seed in range(args.seeds)]
        for f in futs:
            f.result()  # re-raise any error
    # also record which config was best, for reading the result. The two reference
    # runs count too, so "best" is never worse than the module default or prefetch off.
    valid = {k: v for k, v in sim.cache.items()
             if (k.isdigit() or k in ("off", "default")) and v is not None}
    best = {"config_id": None, "cycles": None}
    if valid:
        key = min(valid, key=lambda k: (valid[k], not k.isdigit()))  # ties: prefer a searched id
        best["cycles"] = valid[key]
        if key == "default":
            best["hint"], best["insert"] = "(module default hint),insert=mru", "mru"
        else:
            best["config_id"] = 0 if key == "off" else int(key)
            best["hint"], best["insert"] = decode(best["config_id"])
            best["hint"] += ",insert=" + best["insert"]
    data = json.loads(out.read_text())
    data["best"] = best
    data["exhaustive"] = bool(args.exhaustive)
    out.write_text(json.dumps(data))
    print(f"{args.kernel}: {sim.runs} simulations, best {data['best']}")


def summarize(directory):
    files = sorted(Path(directory).glob("*.json"))
    hdr = f"{'kernel':20s} {'off':>9s} {'default':>9s} {'best':>9s} | speedup over off:  {'CARBS':>7s} {'random':>7s} {'hillcl':>7s} {'staged':>7s} | {'best vs default':>15s}  best hint"
    print(hdr)
    rows = []
    for f in files:
        d = json.loads(f.read_text())
        if not isinstance(d, dict) or "reference" not in d:
            continue  # not a tuning result (e.g. a timing file in the same folder)
        off, dflt = d["reference"]["prefetch_off"], d["reference"]["default_hint"]
        if off is None or "best" not in d:
            continue
        sp = {}
        for name, traces in d["traces"].items():
            finals = [t[-1] for t in traces if t and math.isfinite(t[-1])]
            sp[name] = off / statistics.median(finals) if finals else float("nan")
        best = d["best"]["cycles"]
        rows.append((d["kernel"], off, dflt, best, sp, d["best"]["hint"]))
        print(f"{d['kernel']:20s} {off:9.0f} {dflt:9.0f} {best:9.0f} |                    "
              f"{sp['carbs']:7.3f} {sp['random']:7.3f} {sp['hillclimb']:7.3f} {sp.get('staged', float('nan')):7.3f} | {dflt / best:14.3f}x  {d['best']['hint']}")
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kernel")
    ap.add_argument("--trace")
    ap.add_argument("--out")
    ap.add_argument("--binary", default=os.path.expanduser("~/champsim-knobbed-linux/bin/champsim_knobbed"))
    ap.add_argument("--budget", type=int, default=40, help="evaluations per tuner run")
    ap.add_argument("--seeds", type=int, default=2)
    ap.add_argument("--warmup", type=int, default=100_000)
    ap.add_argument("--sim", type=int, default=2_000_000, help="simulated instructions (must fit in the trace after warmup)")
    ap.add_argument("--exhaustive", action="store_true", help="first simulate every distinct config (ground truth)")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4,
                    help="simulations at once: the exhaustive sweep, and tuner runs side by side "
                         "(default: all CPUs)")
    ap.add_argument("--summarize", metavar="DIR")
    args = ap.parse_args()
    if args.summarize:
        summarize(args.summarize)
        return
    if not (args.kernel and args.trace and args.out):
        ap.error("--kernel, --trace and --out are required")
    run_kernel(args)


if __name__ == "__main__":
    main()
