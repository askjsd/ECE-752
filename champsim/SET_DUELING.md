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
coarse level (next-N-line degree 0/1/2/4/8/16, distance 1/2/4/8; data prefetcher on/off,
requests 1/2/4/8/16, fill 0/25/50/75/100). A knob keeps its direction while it wins and
reverses after a loss. A win is confirmed by swapping roles for one more decision and
undone if the old setting wins back (`DUEL_CONFIRM=0` turns that off). It never stops,
since a trial only costs its leader sets.

| option | default | meaning |
|---|---|---|
| `DUEL_SCORE` | `misses` | `misses`: leader-set demand misses (fewer wins); `blocks`: the per-block prefetch score |
| `DUEL_EPOCH` | 8192 | epoch length in demand accesses |
| `DUEL_EPOCH_MISSES` | off | end an epoch after this many leader-set misses instead |
| `DUEL_MIN_EVIDENCE` | 64 | leader-set misses needed before deciding (quiet epochs are pooled) |
| `DUEL_MARGIN` | 0.02 | how much better a candidate must score |
| `DUEL_KNOBS_L1D`, `DUEL_KNOBS_L1I`, `DUEL_KNOBS` | all | knob indices to learn; the rest stay at the start |
| `DUEL_VERBOSE` | 0 | print every decision |

On 6 `marathon` scenarios (10 M instructions) and 4 `codewalk` traces, the best fixed
setting averages +14.7% over the defaults. The learner reaches +10.7% with
`DUEL_SCORE=blocks DUEL_EPOCH=2048` and +7.7% with misses every 8192 accesses. It
captures 74-107% of the best setting for next-N-line on `codewalk`, 58-61% on
`steady_stridealt` and `seesaw`, and adapts to phases on `pareto` (+5.5% where the best
fixed setting gives +0.6%). It loses on `drift` (-7%) and `bandwidth` (-0.7%): see the
limits below.

## Limits

- The L1I sees few accesses in ChampSim: its decoded-instruction buffer serves
  recently fetched code without going to L1I. Unless the code footprint is
  large, the L1I duel has little to score, and its leader sets may record
  almost no misses.
- Misses only measure the cache itself. A config that sends prefetches to L2
  (`l1_fill=0`) avoids no L1D miss, so the score never credits it, even when
  the L2 hits make it faster. Leader sets also share L2, LLC and DRAM bandwidth
  with the followers.
- Data-prefetcher knobs are hard to duel. A few candidate sets can score better
  just for being a minority (confirmation catches much of this), the data prefetcher
  counts its requests per prediction across all sets (so candidate sets receive
  prefetches their setting would not issue alone), and the fill cutoff's cost (MSHRs
  and bandwidth) is shared by the whole cache rather than paid by the leader sets.
