#!/usr/bin/env python3
"""Run the flagbench tuners (CARBS, random search, hill climbing) and a staged tuner over the
knobbed prefetcher's knobs instead of compiler flags.   (v3 knob space; earlier versions
are kept as knob_carbs_v1.py and knob_carbs_v2.py because their results are still on disk.)

The tuners in benchmarks/flagbench/tuners.py search a space of N on/off "flags" and only need an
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
import hashlib
import json
import lzma
import math
import os
import random
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "benchmarks"))  # for flagbench.tuners
from region_hints import (  # noqa: E402
    AdaptiveHoistProbability,
    load_manifest,
    nearest_selected_parent,
    parents_first,
    region_file_text,
    select_by_misses,
    select_regions,
)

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
    return dict(
        source=source_of(f(0, 3)),
        trigger=f(3, 1),
        level=ungray(f(4, 3)),
        fill=ungray(f(7, 2)),
        throttle=f(9, 1),
        confirm=f(10, 1),
        fallback=f(11, 1),
        insert=f(12, 1),
    )


def pack(d):
    """Field values -> the canonical id (one-hot source bits)."""
    src = (0, 1, 2, 4)[d["source"]]
    return (
        src
        | (d["trigger"] << 3)
        | (gray(d["level"]) << 4)
        | (gray(d["fill"]) << 7)
        | (d["throttle"] << 9)
        | (d["confirm"] << 10)
        | (d["fallback"] << 11)
        | (d["insert"] << 12)
    )


def canonical(cid):
    """One id per group of configs that simulate identically."""
    d = fields(int(cid))
    if d["source"] == 0:  # prefetching off: nothing else matters
        return 0
    if (
        d["source"] == 1
    ):  # next-line has no stride/link to confirm and never falls back
        d["confirm"] = 0
        d["fallback"] = 0
    return pack(d)


def decode(cid):
    """config id -> (KNOBBED_HINT string, KNOBBED_INSERT value)."""
    d = fields(cid)
    hint = ",".join(
        [
            "source=" + SOURCE[d["source"]],
            "trigger=" + TRIGGER[d["trigger"]],
            f"level={d['level']}",
            "fill=" + FILL[d["fill"]],
            f"throttle={d['throttle']}",
            f"confirm={1 + d['confirm']}",
            f"fallback={d['fallback']}",
        ]
    )
    return hint, ("lru" if d["insert"] else "mru")


def all_canonical():
    """Every distinct config in the space (the exhaustive sweep set)."""
    return sorted({canonical(i) for i in range(1 << N_BITS)})


# The module's built-in default hint (what KNOBBED_HINT="" gives), as a config id.
DEFAULT_ID = pack(
    dict(
        source=2,
        trigger=0,
        level=1,
        fill=1,
        throttle=1,
        confirm=1,
        fallback=0,
        insert=0,
    )
)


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


_PC_STATS = re.compile(
    r"^\[knobbed \S*_L1D\] pc (0x[0-9a-f]+) accesses=\d+ misses=(\d+)", re.M
)


class Simulator:
    """Runs champsim_knobbed on one trace with a given hint; caches results on disk.

    Safe to call from several threads: results are cached under a lock, and a config
    that is already being simulated is waited for rather than simulated twice.
    """

    def __init__(self, binary, trace, warmup, sim, cache_path):
        self.binary, self.trace, self.warmup, self.sim = (
            binary,
            trace,
            warmup,
            sim,
        )
        self.cache_path = Path(cache_path)
        self.cache = {}
        # key -> {instruction pc: L1D demand misses}, for runs made with pc_stats
        self.pc_misses = {}
        # What the cached cycles depend on. A cache is reused only if all of it matches:
        # config ids only mean something within one encoding, and cycles change with the
        # trace (re-made traces keep their name), the simulator and the instruction counts.
        tp, bp = Path(trace), Path(binary)
        self.identity = {
            "encoding": ENCODING,
            "trace": str(tp.resolve()),
            "trace_bytes": tp.stat().st_size,
            "trace_mtime": int(tp.stat().st_mtime),
            "binary": str(bp.resolve()),
            "binary_mtime": int(bp.stat().st_mtime),
            "warmup": warmup,
            "sim": sim,
        }
        if self.cache_path.exists():
            old = json.loads(self.cache_path.read_text())
            if old.get("identity") == self.identity:
                self.cache = {
                    key: value
                    for key, value in old.get("cache", {}).items()
                    if value is not None
                }
                self.pc_misses = {
                    key: {int(pc): n for pc, n in value.items()}
                    for key, value in old.get("pc_misses", {}).items()
                }
            elif old.get("cache"):
                print(
                    f"{self.cache_path.name}: trace, simulator, encoding or length changed; "
                    f"not reusing its {len(old['cache'])} cached results",
                    flush=True,
                )
        self.runs = 0
        self.started = 0
        self.lock = threading.Lock()
        self.inflight = {}  # key -> Event set when that simulation finishes
        self.invalid = set()

    def run(
        self,
        hint,
        key,
        insert="mru",
        pc_regions_text=None,
        clear_data_regions=False,
        pc_hints_text=None,
        pc_stats=0,
    ):
        """Return measured cycles for a hint or fixed PC-region map.

        pc_hints_text is a KNOBBED_PC_HINTS file (one instruction per line). With
        pc_stats=N the N instructions with the most L1D misses are also recorded in
        self.pc_misses[key]."""
        with self.lock:
            if key in self.invalid:
                return None
            if key in self.cache and not (pc_stats and key not in self.pc_misses):
                cached = self.cache[key]
                if cached is not None:
                    return cached
                del self.cache[key]
            ev = self.inflight.get(key)
            owner = ev is None
            if owner:
                ev = self.inflight[key] = threading.Event()
        if not owner:
            ev.wait()
            with self.lock:
                if key in self.invalid:
                    return None
                cycles = self.cache.get(key)
                if cycles is None:
                    raise RuntimeError(
                        f"Concurrent ChampSim simulation failed for key {key}"
                    )
                return cycles
        with self.lock:
            self.started += 1
            run_number = self.started
        started_at = time.perf_counter()
        print(
            f"{Path(self.trace).name}: starting simulation {run_number} "
            f"({key}; warmup={self.warmup:,}, sim={self.sim:,})",
            flush=True,
        )
        region_path = None
        hints_path = None
        try:
            env = dict(os.environ, KNOBBED_HINT=hint, KNOBBED_INSERT=insert)
            env.pop("KNOBBED_PC_REGIONS", None)
            env.pop("KNOBBED_PC_HINTS", None)
            env.pop("KNOBBED_PC_STATS", None)
            if pc_hints_text is not None:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", suffix=".hints", delete=False
                ) as hints_file:
                    hints_file.write(pc_hints_text)
                    hints_path = hints_file.name
                env["KNOBBED_PC_HINTS"] = hints_path
            if pc_stats:
                env["KNOBBED_PC_STATS"] = str(pc_stats)
            if pc_regions_text is not None or clear_data_regions:
                env.pop("KNOBBED_REGIONS", None)
            if pc_regions_text is not None:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", suffix=".regions", delete=False
                ) as region_file:
                    region_file.write(pc_regions_text)
                    region_path = region_file.name
                env["KNOBBED_PC_REGIONS"] = region_path
            result = subprocess.run(
                [
                    self.binary,
                    "--warmup-instructions",
                    str(self.warmup),
                    "--simulation-instructions",
                    str(self.sim),
                    self.trace,
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            if result.returncode:
                status = result.returncode
                detail = "\n".join(
                    part for part in (result.stdout, result.stderr) if part
                ).strip()
                deadlock_dump = "DRAM Channel" in detail and "_MSHR" in detail
                if (
                    key not in ("off", "default")
                    and (status & 0xFFFFFFFF) == 0xC0000409
                    and deadlock_dump
                ):
                    with self.lock:
                        self.invalid.add(key)
                    print(
                        f"{Path(self.trace).name}: simulation {run_number} "
                        f"aborted by ChampSim's deadlock detector "
                        f"(status 0x{status & 0xFFFFFFFF:08x}); "
                        f"candidate {key} marked invalid",
                        flush=True,
                    )
                    return None
                message = (
                    f"ChampSim exited with status {status} "
                    f"(0x{status & 0xFFFFFFFF:08x}) for {self.trace}"
                )
                if detail:
                    message += f":\n{detail[-2000:]}"
                raise RuntimeError(message)
            out = result.stdout
            m = re.search(
                r"^CPU 0 cumulative IPC: [0-9.]+ instructions: \d+ cycles: (\d+)",
                out,
                re.M,
            )
            if m is None:
                detail = (result.stderr or out).strip()
                message = f"ChampSim produced no cycle count for {self.trace}"
                if detail:
                    message += f":\n{detail[-2000:]}"
                raise RuntimeError(message)
            cycles = float(m.group(1))
            misses = None
            if pc_stats:
                misses = {
                    int(pc, 16): int(n) for pc, n in _PC_STATS.findall(out)
                }
            with self.lock:
                self.runs += 1
                completed = self.runs
                self.cache[key] = cycles
                if misses is not None:
                    self.pc_misses[key] = misses
            elapsed = time.perf_counter() - started_at
            print(
                f"{Path(self.trace).name}: simulation {run_number} complete "
                f"({completed} completed; {cycles:.0f} cycles; {elapsed:.1f}s)",
                flush=True,
            )
            return cycles
        finally:
            if region_path is not None:
                Path(region_path).unlink(missing_ok=True)
            if hints_path is not None:
                Path(hints_path).unlink(missing_ok=True)
            with self.lock:
                del self.inflight[key]
            ev.set()


class KnobLUT:
    """The interface flagbench.tuners expects, backed by live simulation."""

    def __init__(
        self,
        sim,
        selected_regions=None,
        base_hints=None,
        target_region=None,
        removed=(),
    ):
        self.region_mode = selected_regions is not None
        self.n = N_BITS - 1 if self.region_mode else N_BITS
        self.o3 = DEFAULT_ID & ((1 << self.n) - 1)
        self.sim = sim
        self.evals = 0
        self.selected_regions = tuple(selected_regions or ())
        self.base_hints = dict(base_hints or {})
        self.target_region = target_region
        self.removed = frozenset(removed)
        self.best_cycles = math.inf
        self.best_hint = None

    def evaluate(self, cid):
        self.evals += 1
        cid = canonical(int(cid))
        hint, insert = decode(cid)
        if self.region_mode:
            hints = dict(self.base_hints)
            hints[self.target_region] = hint
            pc_regions = region_file_text(
                self.selected_regions, hints, self.removed
            )
            digest = hashlib.sha256(pc_regions.encode("utf-8")).hexdigest()
            cycles = self.sim.run(
                decode(DEFAULT_ID)[0], "regions:" + digest, "mru", pc_regions
            )
        else:
            cycles = self.sim.run(hint, str(cid), insert)
        if cycles is not None and cycles < self.best_cycles:
            self.best_cycles = cycles
            self.best_hint = hint
        return cycles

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
_PROBES_SR = (
    dict(level=3, confirm=0, fallback=0),
    dict(level=6, confirm=0, fallback=1),
    dict(level=1, confirm=1, fallback=0),
)
STAGED_PROBES = {
    0: ({},),
    1: (dict(level=1), dict(level=5)),
    2: _PROBES_SR,
    3: _PROBES_SR,
}
# Tiers 2 and 3 as (field, n_bits, gray coded); trigger/insert are not tuned.
TIER2_ALL = (("level", 3, True),)
TIER2_CONFIRMING = (
    ("level", 3, True),
    ("confirm", 1, False),
    ("fallback", 1, False),
)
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
        """Bit CARBS (flagbench) over `knobs`; every other field comes from `base`."""
        n = sum(nb for _, nb, _ in knobs)
        outer = self

        class Tier:
            def __init__(s):
                s.n, s.o3 = n, 0

            def bits(s, cid):
                return np.array(
                    [(cid >> j) & 1 for j in range(n)], dtype=np.int8
                )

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
                    if t is not None and (
                        eng not in engine_best or t < engine_best[eng][0]
                    ):
                        engine_best[eng] = (t, d)
            live = {
                e: v for e, v in engine_best.items() if e
            }  # never lock "off"
            eng = (
                min(live, key=lambda e: live[e][0])
                if live
                else default["source"]
            )
            base = dict(live[eng][1]) if live else dict(default)
            left = self.budget - len(self.trace)
            tier2 = TIER2_CONFIRMING if eng >= 2 else TIER2_ALL
            self.tune_tier(
                base, tier2, round(left * 7 / 11), self.rng.randrange(1 << 30)
            )
            if self.best_d is not None and self.best_d["source"] == eng:
                base = dict(self.best_d)
            self.tune_tier(
                base,
                TIER3,
                self.budget - len(self.trace),
                self.rng.randrange(1 << 30),
            )
        except _BudgetSpent:
            pass
        self.trace += [self.best] * (self.budget - len(self.trace))
        return self.trace


def staged(lut, budget, seed, **_):
    """Staged tuner: engine first (9 tries), then 7/11 of the rest on the engine's own
    knobs, then the rest on fill and throttle (7 and 4 tries at budget 20)."""
    return Staged(lut, budget, seed).run()


def simulate_region_map(sim, regions, hints, removed):
    pc_regions = region_file_text(regions, hints, removed)
    digest = hashlib.sha256(pc_regions.encode("utf-8")).hexdigest()
    return sim.run(
        decode(DEFAULT_ID)[0], "regions:" + digest, "mru", pc_regions
    )


_REGION_STATS = re.compile(
    r"^\[knobbed \S*_L1D\] region (\d+) \(pc\) \S+ accesses=(\d+) misses=(\d+)", re.M
)


def profile_region_misses(sim, regions):
    """One untuned simulation with every region on the default hint; returns
    {region id: L1D demand misses} (each region's own misses, see select_by_misses)."""
    ordered = parents_first(regions, regions)
    default_hint = decode(DEFAULT_ID)[0]
    text = region_file_text(ordered, {r.id: default_hint for r in ordered})
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".regions", delete=False
    ) as region_file:
        region_file.write(text)
        region_path = region_file.name
    try:
        env = dict(os.environ, KNOBBED_HINT=default_hint, KNOBBED_INSERT="mru",
                   KNOBBED_PC_REGIONS=region_path)
        env.pop("KNOBBED_REGIONS", None)
        result = subprocess.run(
            [sim.binary, "--warmup-instructions", str(sim.warmup),
             "--simulation-instructions", str(sim.sim), sim.trace],
            env=env, capture_output=True, text=True,
        )
    finally:
        Path(region_path).unlink(missing_ok=True)
    if result.returncode:
        raise RuntimeError(f"region profiling run failed (status {result.returncode}):\n"
                           f"{(result.stderr or result.stdout)[-2000:]}")
    found = {int(i): int(m) for i, _, m in _REGION_STATS.findall(result.stdout)}
    if not found:
        raise RuntimeError("the simulator printed no per-region miss counts; rebuild it "
                           "with the current knobbed module (it prints misses=)")
    # region 0 is the default; file line i is region i
    return {r.id: found.get(i, 0) for i, r in enumerate(ordered, start=1)}


def run_kernel_regions(args, sim, ref, records, out):
    try:
        _, all_regions = load_manifest(args.region_manifest)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"Invalid region manifest {args.region_manifest}: {exc}"
        ) from exc
    max_regions = min(args.max_regions, (args.budget + 1) // 2)
    if args.exhaustive:
        raise SystemExit(
            "--exhaustive cannot be combined with --region-manifest"
        )
    eligible = [region for region in all_regions if region.memory_ops > 0]
    profile_misses = None
    if args.region_select == "misses":
        # First pass: no tuning. Measure where the misses are, hint the k worst regions.
        # Later passes only tune those hints and remove (merge) regions; none are added.
        profile_misses = profile_region_misses(sim, eligible)
        k = args.regions_k if args.regions_k else len(select_regions(all_regions, max_regions))
        selected = select_by_misses(eligible, profile_misses, min(k, (args.budget + 1) // 2))
        how = f"the {len(selected)} with the most L1D misses in an untuned profiling run (k={k})"
    else:
        selected = select_regions(all_regions, max_regions)
        how = f"by static priority (sqrt budget, cap {args.max_regions})"
    if not selected:
        raise SystemExit(
            "No region to tune: the manifest has no memory-accessing regions"
            + (" with L1D misses" if profile_misses is not None else "")
        )

    print(
        f"{args.kernel}: frozen {len(selected)} of {len(eligible)} eligible code regions, {how}",
        flush=True,
    )
    if profile_misses is not None:
        for region in sorted(eligible, key=lambda r: -profile_misses[r.id]):
            mark = "*" if region in selected else " "
            print(f"   {mark} {profile_misses[region.id]:>9,} misses  {region.id}", flush=True)
    all_by_id = {region.id: region for region in all_regions}
    default_hint = decode(DEFAULT_ID)[0]
    tuner_fns = (
        ("carbs", tuners.carbs, {"bootstrap": False}),
        ("random", tuners.random_search, {}),
        ("hillclimb", tuners.hill_climb, {}),
        ("staged", staged, {}),
    )
    results = {name: [None] * args.seeds for name, _, _ in tuner_fns}
    final_runs = []
    merge_records = []
    merge_slots = min(len(selected), max(0, args.budget - len(selected)))
    region_budget = args.budget - merge_slots
    base, extra = divmod(region_budget, len(selected))
    per_region_budgets = [base + (i < extra) for i in range(len(selected))]

    def tune_one(
        name,
        fn,
        kw,
        seed,
        hoist_policies,
        starting_hints,
        starting_removed,
        starting_cycles=None,
    ):
        hints = dict(starting_hints)
        removed = set(starting_removed)
        trace = []
        # Cycles of the current region map. A region's new hint is kept only if it
        # beats this; otherwise a later seed (which starts from the previous seed's
        # map) or a later region could replace a good hint with a worse one.
        current_cycles = starting_cycles
        if current_cycles is None:
            current_cycles = simulate_region_map(sim, selected, hints, removed)
        for index, region in enumerate(selected):
            if region.id in removed:
                continue
            lut = KnobLUT(
                sim,
                selected_regions=selected,
                base_hints=hints,
                target_region=region.id,
                removed=removed,
            )
            portion = fn(
                lut,
                per_region_budgets[index],
                seed * max(1, len(selected)) + index,
                **kw,
            )
            trace.extend(portion)
            if lut.best_hint is not None and lut.best_cycles < current_cycles:
                hints[region.id] = lut.best_hint
                current_cycles = lut.best_cycles
        if current_cycles is None or not math.isfinite(current_cycles):
            raise RuntimeError(
                f"{name} seed {seed}: no valid region configuration was simulated"
            )
        rng = random.Random((seed + 1) * 1000003 + sum(ord(c) for c in name))
        merge_history = []
        merge_trials_used = 0
        merge_candidates = sorted(
            selected, key=lambda r: (-r.loop_depth, r.start, r.id)
        )
        for child in merge_candidates:
            if child.id in removed:
                merge_history.append(
                    {
                        "region": child.id,
                        "attempted": False,
                        "accepted": False,
                        "already_removed": True,
                    }
                )
                continue
            parent_id = nearest_selected_parent(child, selected, all_regions)
            policy = hoist_policies[child.id]
            probability_before = policy.probability
            if merge_trials_used >= merge_slots or not policy.propose(rng):
                merge_history.append(
                    {
                        "region": child.id,
                        "parent": parent_id,
                        "probability": probability_before,
                        "attempted": False,
                        "accepted": False,
                    }
                )
                continue
            trial_removed = set(removed)
            trial_removed.add(child.id)
            trial_cycles = simulate_region_map(
                sim, selected, hints, trial_removed
            )
            merge_trials_used += 1
            accepted = (
                trial_cycles is not None and trial_cycles < current_cycles
            )
            policy.observe(accepted)
            if accepted:
                removed = trial_removed
                current_cycles = trial_cycles
            merge_history.append(
                {
                    "region": child.id,
                    "parent": parent_id,
                    "probability": probability_before,
                    "probability_after": policy.probability,
                    "attempted": True,
                    "accepted": accepted,
                    "cycles": trial_cycles,
                }
            )
        trace = trace[: args.budget]
        if len(trace) < args.budget:
            trace.extend([current_cycles] * (args.budget - len(trace)))
        trace[-1] = current_cycles
        return {
            "trace": trace,
            "cycles": current_cycles,
            "hints": hints,
            "removed": sorted(removed),
            "merge_history": merge_history,
        }

    save_lock = threading.Lock()

    def save():
        with save_lock, sim.lock:
            data = {
                "kernel": args.kernel,
                "reference": ref,
                "traces": {
                    key: [item for item in value if item is not None]
                    for key, value in results.items()
                },
                "cache": dict(sim.cache),
                "budget": args.budget,
                "seeds": args.seeds,
                "warmup": sim.warmup,
                "sim": sim.sim,
                "trace_records": records,
                "identity": sim.identity,
                "n_bits": N_BITS - 1,
                "encoding": ENCODING + "-regions",
                "region_manifest": str(Path(args.region_manifest).resolve()),
                "region_tuning": {
                    "selection": args.region_select,
                    "regions_k": args.regions_k,
                    "profile_misses": profile_misses,
                    "count_formula": (
                        "top-k L1D misses (k from --regions-k; 0 means the sqrt rule)"
                        if args.region_select == "misses"
                        else "min(max_regions, eligible_regions, ceil(sqrt(eligible_regions)))"
                    ),
                    "selected": [region.id for region in selected],
                    "static_priority": {
                        region.id: region.static_priority
                        for region in selected
                    },
                    "runs": final_runs,
                    "merge_trials": merge_records,
                },
            }
            valid_final = [
                entry for entry in final_runs if entry["cycles"] is not None
            ]
            if valid_final:
                best_final = min(
                    valid_final, key=lambda entry: entry["cycles"]
                )
                data["best"] = {
                    "config_id": None,
                    "cycles": best_final["cycles"],
                    "hint": f"{len(selected) - len(best_final['removed'])} active region hints",
                    "regions": best_final["hints"],
                    "removed_regions": best_final["removed"],
                }
            out.write_text(json.dumps(data), encoding="utf-8")

    def tune_group(name, fn, kw):
        policies = {}
        group_hints = {region.id: default_hint for region in selected}
        group_removed = set()
        group_cycles = None  # simulated at the start of the first seed
        for child in selected:
            parent_id = nearest_selected_parent(child, selected, all_regions)
            parent = (
                all_by_id.get(parent_id) if parent_id is not None else None
            )
            nested_loop = child.kind == "loop" and (
                child.loop_depth > 1
                or (parent is not None and parent.kind == "loop")
            )
            policies[child.id] = AdaptiveHoistProbability(
                nested_loop=nested_loop
            )
        for seed in range(args.seeds):
            state = tune_one(
                name,
                fn,
                kw,
                seed,
                policies,
                group_hints,
                group_removed,
                group_cycles,
            )
            group_hints = dict(state["hints"])
            group_removed = set(state["removed"])
            group_cycles = state["cycles"]
            results[name][seed] = state["trace"]
            final_runs.append(
                {
                    "tuner": name,
                    "seed": seed,
                    "cycles": state["cycles"],
                    "hints": state["hints"],
                    "removed": state["removed"],
                }
            )
            merge_records.append(
                {
                    "tuner": name,
                    "seed": seed,
                    "trials": state["merge_history"],
                    "hoist_probability_after_seed": {
                        region_id: policy.probability
                        for region_id, policy in policies.items()
                    },
                }
            )
            save()

    # Each tuner keeps an adaptive hoist prior across its ordered seeds. The
    # tuner groups are independent and share deterministic simulator-cache entries.
    with ThreadPoolExecutor(
        max_workers=max(1, min(args.jobs, len(tuner_fns)))
    ) as executor:
        futures = [
            executor.submit(tune_group, name, fn, kw)
            for name, fn, kw in tuner_fns
        ]
        for future in futures:
            future.result()
    save()
    print(
        f"{args.kernel}: {sim.runs} simulations, region-aware best {min(x['cycles'] for x in final_runs):.0f} cycles"
    )


def run_kernel(args):
    if args.region_manifest:
        try:
            _, manifest_regions = load_manifest(args.region_manifest)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise SystemExit(
                f"Invalid region manifest {args.region_manifest}: {exc}"
            ) from exc
        if not select_regions(
            manifest_regions, min(args.max_regions, (args.budget + 1) // 2)
        ):
            raise SystemExit(
                "Region manifest contains no memory-accessing regions"
            )
        if args.exhaustive:
            raise SystemExit(
                "--exhaustive cannot be combined with --region-manifest"
            )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    warmup, simn = args.warmup, args.sim
    records = trace_records(args.trace)
    if warmup + simn > records:
        warmup, simn = fit_to_trace(warmup, simn, records)
        print(
            f"{args.kernel}: trace has {records} instructions; using warmup {warmup} + sim {simn} "
            f"instead of {args.warmup} + {args.sim} so ChampSim does not replay it",
            flush=True,
        )
    sim = Simulator(args.binary, args.trace, warmup, simn, out)
    with ThreadPoolExecutor(2) as ex:
        clear_data_regions = bool(args.region_manifest)
        f_off = ex.submit(
            sim.run, "source=off", "off", clear_data_regions=clear_data_regions
        )
        f_def = ex.submit(
            sim.run, "", "default", clear_data_regions=clear_data_regions
        )
        ref = {"prefetch_off": f_off.result(), "default_hint": f_def.result()}
    if args.region_manifest:
        return run_kernel_regions(args, sim, ref, records, out)
    tuner_fns = (
        ("carbs", tuners.carbs, {"bootstrap": False}),
        ("random", tuners.random_search, {}),
        ("hillclimb", tuners.hill_climb, {}),
        ("staged", staged, {}),
    )
    # one slot per (tuner, seed), filled as runs finish; seed order is kept
    results = {name: [None] * args.seeds for name, _, _ in tuner_fns}
    save_lock = threading.Lock()

    def save():
        with save_lock, sim.lock:
            data = json.dumps(
                {
                    "kernel": args.kernel,
                    "reference": ref,
                    "traces": {
                        k: [t for t in v if t is not None]
                        for k, v in results.items()
                    },
                    "cache": dict(sim.cache),
                    "budget": args.budget,
                    "seeds": args.seeds,
                    "warmup": warmup,
                    "sim": simn,
                    "trace_records": records,
                    "identity": sim.identity,
                    "n_bits": N_BITS,
                    "encoding": ENCODING,
                }
            )
        with save_lock:
            out.write_text(data)

    if args.exhaustive:  # ground truth: simulate every distinct config once
        todo = [c for c in all_canonical() if str(c) not in sim.cache]
        print(
            f"{args.kernel}: exhaustive sweep, {len(todo)} configs left of {len(all_canonical())}",
            flush=True,
        )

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
        futs = [
            ex.submit(tune, name, fn, kw, seed)
            for name, fn, kw in tuner_fns
            for seed in range(args.seeds)
        ]
        for f in futs:
            f.result()  # re-raise any error
    # also record which config was best, for reading the result. The two reference
    # runs count too, so "best" is never worse than the module default or prefetch off.
    valid = {
        k: v
        for k, v in sim.cache.items()
        if (k.isdigit() or k in ("off", "default")) and v is not None
    }
    best = {"config_id": None, "cycles": None}
    if valid:
        key = min(
            valid, key=lambda k: (valid[k], not k.isdigit())
        )  # ties: prefer a searched id
        best["cycles"] = valid[key]
        if key == "default":
            best["hint"], best["insert"] = (
                "(module default hint),insert=mru",
                "mru",
            )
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
        off, dflt = (
            d["reference"]["prefetch_off"],
            d["reference"]["default_hint"],
        )
        if off is None or "best" not in d:
            continue
        sp = {}
        for name, traces in d["traces"].items():
            finals = [t[-1] for t in traces if t and math.isfinite(t[-1])]
            sp[name] = (
                off / statistics.median(finals) if finals else float("nan")
            )
        best = d["best"]["cycles"]
        rows.append((d["kernel"], off, dflt, best, sp, d["best"]["hint"]))
        print(
            f"{d['kernel']:20s} {off:9.0f} {dflt:9.0f} {best:9.0f} |                    "
            f"{sp['carbs']:7.3f} {sp['random']:7.3f} {sp['hillclimb']:7.3f} {sp.get('staged', float('nan')):7.3f} | {dflt / best:14.3f}x  {d['best']['hint']}"
        )
    return rows


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--kernel")
    ap.add_argument("--trace")
    ap.add_argument("--out")
    ap.add_argument(
        "--binary",
        default=os.path.expanduser(
            "~/champsim-knobbed-linux/bin/champsim_knobbed"
        ),
    )
    ap.add_argument(
        "--budget", type=int, default=40, help="evaluations per tuner run"
    )
    ap.add_argument("--seeds", type=int, default=2)
    ap.add_argument("--warmup", type=int, default=100_000)
    ap.add_argument(
        "--sim",
        type=int,
        default=2_000_000,
        help="simulated instructions (must fit in the trace after warmup)",
    )
    ap.add_argument(
        "--exhaustive",
        action="store_true",
        help="first simulate every distinct config (ground truth)",
    )
    ap.add_argument(
        "--region-manifest",
        help="JSON manifest of static code-PC regions",
    )
    ap.add_argument(
        "--max-regions",
        type=int,
        default=8,
        help="hard cap on initial static regions (default: 8)",
    )
    ap.add_argument(
        "--region-select",
        choices=("misses", "static"),
        default="misses",
        help="how regions are picked: misses = the k with the most L1D misses in one "
        "untuned profiling run (default); static = compiler priority only, no trace",
    )
    ap.add_argument(
        "--regions-k",
        type=int,
        default=3,
        help="with --region-select misses: how many regions to hint "
        "(default 3; 0 = the sqrt rule, capped by --max-regions)",
    )
    ap.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 4,
        help="simulations at once: the exhaustive sweep, and tuner runs side by side "
        "(default: all CPUs)",
    )
    ap.add_argument("--summarize", metavar="DIR")
    args = ap.parse_args()
    if args.summarize:
        summarize(args.summarize)
        return
    if not (args.kernel and args.trace and args.out):
        ap.error("--kernel, --trace and --out are required")
    if args.max_regions < 1:
        ap.error("--max-regions must be at least one")
    if args.regions_k < 0:
        ap.error("--regions-k must be at least zero")
    if args.budget < 1:
        ap.error("--budget must be at least one")
    run_kernel(args)


if __name__ == "__main__":
    main()
