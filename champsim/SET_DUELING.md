# Set dueling for prefetcher knobs

Set dueling lets one simulation compare several prefetcher settings at the same
time instead of trying them one after another. It is built into two prefetchers:

| Cache | Prefetcher | Config = | Built-in screening pool (16) |
|---|---|---|---|
| L1I | `next_n_line` | `degree`, `distance` | off, degree 1/2/4/8/16 at distance 1, 1/2/4/8 at 2, 2/4/8/16 at 4, 4/8 at 8 |
| L1D | `edp` (Entangling data prefetcher) | `enabled`, `max_requests` (per target), `l1_fill` (MSHR-occupancy cutoff, %) | off, every cap in {1, 2, 4, 8, 16} with `l1_fill` 0, 50 or 100 |

The simulator config is [champsim_config_duel.json](champsim_config_duel.json).
The engine is [set_duel.h](modules/prefetcher/set_duel.h). Each cache duels on
its own, so L1I and L1D can pick different winners.

## How it works

Every cache set is a **leader** of one config or a **follower**.

- **Prefetches.** A prefetcher builds the union of every config's candidates.
  Each candidate is kept or dropped by the config of the set its *target* line
  maps to. For EDP that config also caps the requests per target and chooses
  the fill level. So a leader set only ever receives its own config's
  prefetches.
- **Score.** Demand misses are counted per leader group.
- **Followers.** At the end of each epoch (8192 demand accesses to the cache,
  `DUEL_EPOCH`), each config's score is halved and that epoch's misses are
  added. Followers then use the config with the lowest score.

## Two steps: learn the list, then duel

1. **Learning run** (`DUEL_SCREEN_OUT=<prefix>`). Every set is a leader: the 16
   pool configs get 4 sets each in a 64-set cache. The assignment is reshuffled
   every epoch, so no config keeps an unlucky set. At the end, each cache's
   configs are written to `<prefix>.<cache name>`, fewest misses first. With
   `DUEL_PC_STATS=K`, the run also prints the K instructions with the most
   misses. This run is for learning and is slower than normal, because half its
   sets run poor configs.
2. **Duel** (`DUEL_CONFIGS=<prefix>`). The first `DUEL_N` (default 4) configs
   of each list duel. Each gets `num_sets/16` leader sets (4 of 64), and the
   other 48 sets follow the current winner.

Without either variable, both prefetchers behave exactly as before (same
cycles; checked on gcc, mcf and xalancbmk), and the Entangling tests pass.
`DUEL_POOL=<prefix>` replaces the built-in pool with `<prefix>.<cache name>`.
List files hold one config per line, such as `degree=4 distance=1` or
`enabled=1 max_requests=2 l1_fill=100`. `#` starts a comment, and extra keys
such as `misses=` are ignored.

```bash
KNOBBED_CONFIG="$PWD/champsim/champsim_config_duel.json" KNOBBED_BUILD=$HOME/champsim-duel \
  bash champsim/build_knobbed.sh linux
B=~/champsim-duel/bin/champsim_duel
DUEL_SCREEN_OUT=/tmp/gcc DUEL_PC_STATS=16 $B --warmup-instructions 2000000 \
  --simulation-instructions 10000000 gcc.champsimtrace.xz      # writes /tmp/gcc.cpu0_L1I, /tmp/gcc.cpu0_L1D
DUEL_CONFIGS=/tmp/gcc $B --warmup-instructions 2000000 --simulation-instructions 10000000 gcc.champsimtrace.xz

# or both steps plus default / off / best-single-config comparisons, for many traces:
python champsim/run_set_duel.py --out results/duel trace1.xz trace2.xz ...
```

Test the engine on its own with `bash champsim/tests/run_set_duel_test.sh ~/champsim-duel`.

## Online learner (`DUEL_LEARN`)

Instead of a list learned beforehand, `DUEL_LEARN=1` (or `L1D`/`L1I` for one cache)
learns while the program runs. It starts from the prefetcher's own settings (the
defaults, or their environment variables) as the incumbent and duels it against one
candidate at a time: `DUEL_LEADERS` sets each (default 1/8 of the sets), re-drawn every
epoch, while all other sets run the incumbent. A candidate changes one knob by one
coarse level (next-N-line degree 0/1/2/4/8/16, distance 1/2/4/8; data prefetcher
requests per prediction 1/2/4/8/16). A knob keeps its direction while it wins and
reverses after a loss. A win is confirmed by swapping roles for one more decision and
undone if the old setting wins back, since a minority of leader sets can look better
just for being the minority (`DUEL_CONFIRM=0` turns that off). It never stops: a trial
only costs its leader sets.

The data prefetcher counts its requests per prediction separately for each duelling
setting, so a candidate's leader sets receive exactly the prefetches that setting would
issue on its own. Its on/off switch and L1 fill cutoff cost MSHRs and bandwidth for the
whole cache. EDP keeps its on/off setting fixed. With EDP learning enabled, the
cap duel alternates with whole-cache fill trials by default. After a completed cap
trial (or a 200,000-instruction cap turn with insufficient evidence), all sets
use the last confirmed cap. The fill learner compares two 50,000-retired-instruction
windows and accepts the candidate if it reduces simulated time per instruction
by more than 2%. The next cap turn starts with fresh counters.

Set `EDP_LEARN_CAP_AND_FILL=0` with `DUEL_LEARN=L1D` for cap-only tuning.
Use `EDP_LEARN_FILL=1 DUEL_LEARN=0` for fill-only tuning.

| option | default | meaning |
|---|---|---|
| `DUEL_SCORE` | `misses` | `misses`: leader-set demand misses (fewer wins); `blocks`: the per-block prefetch score |
| `DUEL_EPOCH` | 8192 | epoch length in demand accesses |
| `DUEL_EPOCH_MISSES` | off | end an epoch after this many leader-set misses instead |
| `DUEL_MIN_EVIDENCE` | 64 | leader-set misses needed before deciding (quiet epochs are pooled) |
| `DUEL_MARGIN` | 0.02 | how much better a candidate must score |
| `DUEL_CANDIDATES` | 1 | one-knob candidates duelled at once, `DUEL_LEADERS` sets each |
| `DUEL_KNOBS_L1D`, `DUEL_KNOBS_L1I`, `DUEL_KNOBS` | all set-local | knob indices to learn; the rest stay at the start |
| `DUEL_VERBOSE` | 0 | print every decision |

**Set-dueling results before adding fill trials.** 6 `marathon` scenarios (first 10 M instructions) and 4 `codewalk` traces,
speedup over the defaults, with the share of the best fixed setting's gain:

| | best fixed | learner (defaults) |
|---|---|---|
| `steady_stridealt` | +43.6% | +39.8% (91%) |
| `seesaw` | +29.5% | +30.0% (102%) |
| `drift` | +2.2% | +1.5% |
| `pareto` | +0.6% | +1.0% |
| `bandwidth` | +3.5% | -0.4% |
| `steady_bursts` | +3.0% | +1.4% |
| `codewalk` seq / mixed / jump / random (next-N-line) | +39 / +25 / +6 / +5% | +42 / +25 / +6 / +4% |
| geometric mean | +14.7% | **+13.8%**, worst -0.4% |

What made the difference: confirming wins with swapped roles, counting the data
prefetcher's requests per setting (learning only the request cap went from -7% to
+12% on average with it), and leaving the global knobs alone. More candidates at once
did not help with 64 sets: 2 candidates gave +5.0%, 4 (6 leader sets each) +10.3%,
against +12.1% for one, all with the per-block score. With one candidate, misses every
8192 accesses (+13.8%) beat every 512 misses (+13.0%) and the per-block score every
2048 accesses (+12.1%). The original WarmStart learner got -2.3% on the full
`marathon` scenarios.

## Limits

- The L1I sees few accesses in ChampSim: its decoded-instruction buffer serves
  recently fetched code without going to L1I. Unless the code footprint is
  large, the L1I duel has little to score, and its leader sets may record
  almost no misses.
- Misses only measure the cache itself. A config that sends prefetches to L2
  (`l1_fill=0`) avoids no L1D miss, so the score never credits it, even when
  the L2 hits make it faster. Leader sets also share L2, LLC and DRAM bandwidth
  with the followers.
- Knobs whose cost is shared by the whole cache (the data prefetcher's on/off and fill
  cutoff) cannot be judged by a few leader sets; the learner leaves them at their start.
