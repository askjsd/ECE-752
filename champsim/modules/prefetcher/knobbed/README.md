# knobbed: a tunable baseline prefetcher for ChampSim

A stride / next-line prefetcher whose behaviour is controlled by the knobs in
[benchmarks/flagbench/prefetcher_knobs.md](../../../../benchmarks/flagbench/prefetcher_knobs.md). It
lives here, outside the ChampSim source trees, and is loaded as an external
ChampSim module. It compiles against both trees in this repo:
`champsim/source-linux` and `champsim/source-windows`.

## Build and run

```bash
champsim/build_knobbed.sh            # Linux tree -> ~/champsim-knobbed-linux/bin/champsim_knobbed
champsim/build_knobbed.sh windows    # Windows tree, built on Linux (compile check only)
KNOBBED_HINT="source=stride,level=5,throttle=0" \
  ~/champsim-knobbed-linux/bin/champsim_knobbed \
  --warmup-instructions 300000 --simulation-instructions 2500000 trace.trace
```

The script copies the chosen source tree to a path without spaces (ChampSim's
Makefile breaks on spaces), adds this module, and builds there. It never modifies
the source trees. Neither tree contains the compiled vcpkg libraries, so it
copies them from `champsim/.upstream` (see
[QUICKSTART_LINUX.md](../../../QUICKSTART_LINUX.md) step 1). For
`source-windows` it also changes the Windows-only `-llibz` link flag to `-lz` in
the copy's Makefile.

The build uses [champsim_config_knobbed.json](../../../champsim_config_knobbed.json),
the normal config with `L1D.prefetcher = "knobbed"`. To attach the module
elsewhere (for example L1I or L2C), change `prefetcher` in that file.

**On Windows** (not tested): from inside `champsim\source-windows`, run
`python config.sh --module-dir <repo>\champsim\modules ..\champsim_config_knobbed.json`
and then your usual `make`. The module sticks to standard C++ and 64-bit
integer types, so the Windows 32-bit `long` should not matter. The Windows
runners (`run_windows.py`) do not build this configuration yet.

Both trees produce identical cycle counts for the same trace and settings
(checked on the streaming trace below).

## Knobs

Set the default hint with `KNOBBED_HINT="key=value,key=value"` (the keys are the
knob names below). Every knob uses all of its codes, so no setting duplicates another.

| Key | Values | What it does |
|---|---|---|
| `source` | `off`, `nextline`, `stride` (learned per PC), `markov` (miss-to-miss correlation: follows a repeated irregular sequence such as a re-walked linked list) | The engine. `off` disables prefetching. |
| `trigger` | `miss`, `tagged` (miss + first use of a prefetched block), `access` | When to issue. The tuner searches `tagged` and `access` only: `miss` was never better in the sampled data. |
| `level` | 0-7 | Aggressiveness ladder: sets distance and degree together (table below). |
| `fill` | `l1d`, `low`, `high`, `l2` | Which level a prefetch fills: always this level, this level only when confidence is at least 0.34 (`low`) or 0.67 (`high`), or always the next level down. |
| `confirm` | 1, 2 | Matching strides (stride) or repeats of the first link (markov) needed before issuing. |
| `throttle` | `0` / `1` | Let the runtime controller step the level down when accuracy is low or prefetches pollute, and back up when healthy. It never goes above `level`. |
| `fallback` | `0` / `1` | When the engine has nothing to issue (stride not trained yet, no Markov link), send 2 next-line blocks to the next level down. |
| `word` | a packed 32-bit control word, e.g. `word=0x4a5` (layout in `knobbed.h`) | Sets every field at once. Words with an undefined field (trigger 3) are rejected. |

Ladder (distance, degree):

| level | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 |
|---|---|---|---|---|---|---|---|---|
| nextline / stride | 1,1 | 1,2 | 1,4 | 1,8 | 2,4 | 4,4 | 4,8 | 8,8 |
| markov | 1,1 | 1,2 | 1,4 | 1,8 | 2,2 | 2,4 | 2,8 | 4,4 |

Distances stop at 8 for stride and next-line. This cap dates from when prefetches
could not cross a 4 KB page (a larger distance would only have meant "prefetch less
often"). This project runs ChampSim in virtual-only mode, hard-wired in `ooo_cpu.cc`
(identity mapping, no TLBs or page walks), so prefetches cross pages freely. Keep it
that way: do not re-enable translation. For Markov, distance is how many chain
links are skipped, and long chains are rare.

**Insertion position** is a separate module, `modules/replacement/lru_pf`, used by
the L1D in `champsim_config_knobbed.json`. `KNOBBED_INSERT=mru` (default, identical to
plain LRU) or `lru` puts prefetched blocks at the least-recently-used position, so a
useless prefetch is evicted first. It applies to the whole cache, not per region.

Removed in this version: `enable` (now `source=off`), `drop` and the two fill
thresholds (now the four-value `fill` policy), `distance`/`degree` (now `level`),
`maxinflight` (it only capped prefetches that fill this level and overlaps with
degree and the prefetch queue), `pagecross` (prefetches always cross pages: this project
runs with translation off), the `DEAD_BLOCK` trigger (it behaved like `miss`) and `insert` in
the hint (now `KNOBBED_INSERT`).

Data-address regions remain available through `KNOBBED_REGIONS`: one
`<start> <end> <key=value,...>` per line. Program-location regions use
`KNOBBED_PC_REGIONS` with the same line format, but the half-open ranges match
the instruction PC of each data access. If both are configured, a matching PC
region takes precedence; otherwise a data-address region or the default applies.
Each region inherits the default hint and overrides what it lists. The last
matching region wins within each address domain. PC-region hints are evaluated
with four consecutive demand data accesses in a new region before the prefetcher
switches to it, preventing brief instruction-PC transitions from churning hints.

Single instructions can carry their own hint through `KNOBBED_PC_HINTS`: one
`<pc> <key=value,...>` per line (each PC at most once). An instruction hint wins
over every region and applies to that instruction's accesses immediately, with no
switch delay: the loads of one loop interleave, so they would never see four
accesses in a row. An instruction whose hint uses an engine other than `markov` is
left out of Markov training, so its misses (a stream, say) do not break the chain a
Markov-hinted pointer chase in the same loop follows. Without instruction hints,
every access trains the Markov table as before. `KNOBBED_PC_STATS=<N>` prints the N
instructions with the most L1D demand misses at the end of the run
(`pc 0x... accesses=... misses=...`).

## Instruction hints from measured misses

[insn_tuning.py](../../../insn_tuning.py) tunes the `--k` instructions with the most
L1D misses instead of regions. Its cost does not grow with k (budget B):

1. Global (9 + G simulations): the staged tuner on one global hint, its 9 tier-1
   probes (off, next-line x2, stride x3, Markov x3) and then G tries of tiers 2 and 3
   (`--global-tries`, default 16). Every run records each instruction's misses. The
   best global hint is the default for every instruction without its own hint.
2. Pick the k instructions that miss most with prefetching off. The set is frozen;
   later steps only change or drop their hints.
3. Assign (1 simulation): each picked instruction gets the global hint (a probe or
   the tuned default) under which it missed least.
4. Refine (the rest of the budget): greedy moves in miss order (next-best probe,
   level +-2, `fill=l2`, drop the hint), kept only if total cycles fall.

```bash
python champsim/insn_tuning.py --kernel k --trace k.trace --binary <champsim_knobbed> \
    --out k.insn.json --k 16 --budget 40 --seeds 2 --warmup W --sim N
```

## Program-region manifests

The tuner consumes a static JSON sidecar, so region discovery does not depend on
a ChampSim trace. A compiler/frontend can describe C functions,
loops, or distinguishable blocks using the final executable's half-open PC ranges,
static memory-operation counts, and lexical parent/nesting. Example:

```json
{
  "version": 1,
  "regions": [
    {"id": "function:main", "start_pc": "0x140001000", "end_pc": "0x140001300",
     "parent": null, "kind": "function", "memory_ops": 8, "loop_depth": 0},
    {"id": "loop:main:0", "start_pc": "0x140001080", "end_pc": "0x140001180",
     "parent": "function:main", "kind": "loop", "memory_ops": 3, "loop_depth": 1},
    {"id": "loop:main:1", "start_pc": "0x1400010a0", "end_pc": "0x140001120",
     "parent": "loop:main:0", "kind": "loop", "memory_ops": 2, "loop_depth": 2}
  ]
}
```

The sidecar is compiler-neutral; this repository consumes it but does not yet
ship a compiler plugin that emits it. The ranges must describe the same linked
program as the supplied trace. Parent ranges must contain child ranges. Regions
with no static memory operations are ignored.

Which regions get a hint (`--region-select`):

- `misses` (default): before any tuning, one profiling simulation runs with every
  eligible region present and all of them on the default hint. Each region's L1D
  demand misses are counted (the prefetcher prints `misses=` per region; a miss
  inside a nested loop counts for the innermost region only). The `--regions-k`
  regions with the most misses are hinted; regions with no misses never are.
- `static`: no trace is used. Candidates are ranked by
  `memory_ops * 2^min(loop_depth, 8)`.

With `misses` the count is `--regions-k` (default 3; a sweep of k = 1..8 on four
kernels found k = 1 too few and k > 4 only adding regions with a handful of
misses). `--regions-k 0`, and `static` selection, use
`min(max_regions, eligible_regions, ceil(sqrt(eligible_regions)))` with a default
hard cap of 8. The count is never more than half the budget. The chosen regions are then
frozen for the whole tuning run: tuning only changes their hints and may remove
(merge) them; no new regions are added later.

For native Windows FlagBench kernels, this repository includes a producer and
end-to-end workflow. [make_pe_region_manifest.py](../../../make_pe_region_manifest.py)
reads x64 PE function ranges from the executable's exception table and counts
static memory-access instructions from `llvm-objdump`. The PIN tracer records
the executable's runtime image base; the producer relocates the static ranges
into the low-32-bit PC address space stored in the ChampSim trace. It checks
that the trace contains PCs in the executable, but that check does not affect
region selection. The producer emits a range for every function with memory
operations (`--main-only` restores the old main-only manifest), plus nested
loop-like ranges inferred from static backward branches; crossing intervals are
omitted. Kernels often keep their hot loops in helper functions (`k_mix2` does),
which a main-only manifest cannot hint separately.
These are machine-code regions, not source-level loop annotations.

Run the [FlagBench region workflow](../../../../benchmarks/flagbench/run_region_tuning.ps1)
for the stencil test from the repository root in PowerShell:

```powershell
$env:PIN_ROOT = "C:\path\to\your\pin-installation"
.\benchmarks\flagbench\run_region_tuning.ps1 -Kernel k_stencil
```

The script writes the executable, trace, image map, manifest, and results under
`C:\flagbench-region-tuning\k_stencil`. It builds a separate region-aware PIN
tracer, compiles the kernel with native no-op ROI markers, emits PDB debug
symbols, and starts tracing at `main`, so trace regions cover the workload
rather than process startup. During tuning, each simulation's start, completion,
cycles, and elapsed time are printed and written to the per-kernel log. Change
`-Kernel` to
`k_ptrchase`, `k_reduce`, or
`k_multistage_gemm` to test another memory kernel. `k_mix2` adds a larger
working-set mix that includes a 2 MiB reduction array and a 1 MiB random
pointer chase.

Each selected region gets its own 12-bit prefetch hint search; insertion is
fixed to MRU because insertion is cache-wide, not region-local. A later hoist
stage may only remove an existing region, causing it to inherit the nearest
selected ancestor's hint (or the default); it never creates a new region.
Successful removals are permanent within that tuner group and its later seeds.
Merge trials are accepted only when measured cycles improve.
Their probability adapts from trial outcomes using a Beta-smoothed estimate:
nested-loop merges start at 0.75, other merges at 0.5, and each measured success
or failure updates the corresponding probability. Accepted removals and learned
probabilities persist across seeds within each tuner; removed regions are not
reintroduced. With `--region-select static`, region selection never uses trace
contents; the default `misses` selection uses one untuned profiling simulation.

## Fixed constants (never tuned; printed at the start of every run)

| Constant | Value |
|---|---|
| Throttle epoch | 4096 demand accesses per region |
| Minimum prefetches per epoch to act on | 16 |
| Suspend below accuracy | 0.10 (for 4 epochs, then re-probe) |
| Step down below accuracy / above pollution | 0.40 / 0.30 of issued |
| Step back up above accuracy | 0.75 |
| Initial smoothed accuracy | 1.0 (updated every epoch even with `throttle=0`) |
| Fill gates | 0.34 (`low`), 0.67 (`high`) |
| Stride table | 256 sets x 4 ways |
| Markov table | 65536 links, LRU by training use |
| Pending queue / tracking maps | 64 / 4096 entries |
| In-flight / lower-level expiry | 2000 / 100000 cycles |
| Fallback | 2 next-line blocks to the next level |

`acc_ewma` and the confidence-gated fill adapt even when `throttle=0`: only the
ladder stepping and suspension are switched by the throttle knob.

## Telemetry and throttling

Per region the module counts issued prefetches, timely and late useful ones,
useful ones that were sent to a lower level, unused-evicted blocks, and
early-and-hurtful misses. It prints accuracy, coverage and timeliness at the end
of the simulation (totals restart when ChampSim ends warmup; learned state does not).
Coverage is approximated as useful / (misses + timely useful). "Issued" matches
ChampSim's own L1D `prefetch issued` count; "late" counts any demand miss on a block
with a prefetch outstanding, which is broader than ChampSim's `useful prefetch`.

With `throttle=1`, the controller runs each epoch of 4096 demand accesses:

| Epoch result | Action |
|---|---|
| accuracy below 10% | suspend for 4 epochs, then re-probe from the configured level |
| accuracy below 40%, or unused + early-hurtful above 30% of issued | one rung down |
| accuracy above 75% | one rung up, never above the configured level |

## Limits and what is not done

- **Fill level:** ChampSim only lets a prefetcher choose "this level" or "the
  next level down", so the L1/L2/LLC thresholds of section 2.1 reduce to the
  four-value `fill` policy.
- **Insertion position (2.2):** global per cache (`KNOBBED_INSERT`), mru or lru only;
  "mid" was dropped as unlikely to add anything.
- **Markov table thrashes when the list is larger than the table.** Under LRU a cyclic
  walk over more nodes than the table holds evicts every link just before it is
  needed; with 8192 entries on a 16384-node list it issued nothing. The default of
  65536 links is fine for the 16384-node kernel but not for large SPEC working sets.
- **Not implemented:** prefetch-aware replacement (2.3), Markov, GHB, SMS,
  content-directed and indirect prefetchers (3.2-3.6), and an instruction
  (Entangling) prefetcher. The telemetry and hint plumbing are written so those
  engines can be added behind the same hint word.
- **Validation so far:** tested on one synthetic streaming trace (unit-stride,
  256 B stride and random-gather loops, 2.5M instructions). IPC went from 0.205
  with `enable=0` to about 0.53 with the default hint and throttling, and
  distance, degree, trigger, source and confirm all changed the result. The
  unused-evicted and early-hurtful paths never fired on that trace, so they are
  untested.
