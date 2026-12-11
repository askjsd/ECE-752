# Prefetcher learning module

`next_n_line` is the **instruction prefetcher** (L1I). `edp` is the **data
prefetcher** (L1D).

## Knobs

| Prefetcher | Knob | What it means | Environment variable | Default |
|---|---|---|---|---:|
| Next-N-Line (instruction) | Degree | How many instruction cache lines to request. Zero turns it off. | `NNL_DEGREE` | 1 |
| Next-N-Line (instruction) | Distance | How many cache lines ahead of the current line to start prefetching. | `NNL_DISTANCE` | 1 |
| EDP (data) | On/off | Whether EDP issues data prefetches. | `EDP_ENABLED` | 1 (on) |
| EDP (data) | Request cap | The maximum number of prefetch requests EDP allows per prediction target. | `EDP_MAX_REQUESTS_PER_TARGET` | 16 |
| EDP (data) | L1 fill threshold | How busy L1D can get before EDP sends prefetches to L2. A higher percentage lets EDP keep filling L1D under more pressure. | `EDP_L1_FILL_THRESHOLD_PERCENT` | 50% |

## Build

Use [champsim_config_duel.json](../champsim_config_duel.json) to build
`champsim_duel`. From the repo root on Linux, with the ChampSim dependencies
already installed:

```sh
KNOBBED_CONFIG="$PWD/champsim/champsim_config_duel.json" \
  KNOBBED_BUILD="$HOME/champsim-duel" bash champsim/build_knobbed.sh linux
```

## Run modes

Choose a row and apply its environment variables to the simulator command.
Leave `DUEL_SCREEN_OUT` and `DUEL_CONFIGS` unset for these tests.

| Mode | Environment variables |
|---|---|
| Fixed baseline | `DUEL_LEARN=0 EDP_LEARN_FILL=0 EDP_LEARN_CAP_AND_FILL=0` |
| EDP cap + fill (tune both knobs in one run, one at a time) | `DUEL_LEARN=L1D EDP_LEARN_FILL=0` with `EDP_LEARN_CAP_AND_FILL` unset or `1` |
| EDP cap only | `DUEL_LEARN=L1D EDP_LEARN_FILL=0 EDP_LEARN_CAP_AND_FILL=0` |
| EDP fill only | `DUEL_LEARN=0 EDP_LEARN_FILL=1 EDP_LEARN_CAP_AND_FILL=0` |
| Next-N-Line only | `DUEL_LEARN=L1I EDP_LEARN_FILL=0 EDP_LEARN_CAP_AND_FILL=0` |
| Both prefetchers | `DUEL_LEARN=1 EDP_LEARN_FILL=0` with `EDP_LEARN_CAP_AND_FILL` unset or `1` |

EDP on/off is a fixed setting for the hardware learner. EDP fill tuning
requires EDP enabled. `DUEL_VERBOSE=1` logs individual set-duel decisions.

Example hardware-only run (set `TRACE` to the trace file first):

```sh
env -u DUEL_SCREEN_OUT -u DUEL_CONFIGS -u EDP_LEARN_CAP_AND_FILL \
  DUEL_LEARN=L1D DUEL_KNOBS_L1D=1 DUEL_SCORE=misses DUEL_VERBOSE=1 \
  EDP_LEARN_FILL=0 EDP_ENABLED=1 EDP_MAX_REQUESTS_PER_TARGET=16 \
  EDP_L1_FILL_THRESHOLD_PERCENT=50 NNL_DEGREE=1 NNL_DISTANCE=1 \
  "$HOME/champsim-duel/bin/champsim_duel" --warmup-instructions 92828 \
  --simulation-instructions 784000 "$TRACE"
```

## Software handoff

The decoder needs to supply a stable region ID and EDP settings
`{enabled, max_requests_per_target, l1_fill_threshold_percent}` at region
entry. Resolve the EDP instance with `edp::find("cpu0_L1D")` for the
single-core config, and check for a null pointer before calling it.

- **Software only:** disable learning and apply the decoded settings with
  `edp::set_knobs(settings)`.
- **Software + hardware:** enable EDP learning and call
  `edp::enter_duel_region(region_id, settings)`. The first visit starts
  from the hint. Returning to a region restores its last confirmed settings.
  A region change discards an unfinished trial.

The EDP region entry point has no production decoder caller yet. The
save/restore path passed a unit test with synthetic region IDs. The existing
`KNOBBED_PC_REGIONS` and `KNOBBED_PC_HINTS` inputs target the separate
`knobbed` prefetcher. The older headers in this directory implement the
Entangling + EDP IPC-window prototype. The duel build uses
[set_duel.h](../modules/prefetcher/set_duel.h) and
[edp.cc](../modules/prefetcher/edp/edp.cc).

## Evaluation notes

EDP alternates a cap duel scored by leader-set demand misses with a fill trial
scored by whole-cache time per retired instruction. Fill holds the confirmed cap
fixed and compares two 50,000-instruction windows. A prefetch that crosses
set groups is governed by the destination set's configuration. See
[SET_DUELING.md](../SET_DUELING.md) for the other duel controls.

Reference run: `stream_fwd` followed by four copies of `stride_alt_4_8`,
joined with [concat_traces.py](../hardware_experiments/concat_traces.py).
The phase boundary is at 464,141 trace instructions before subtracting warm-up.

| Run | IPC |
|---|---:|
| Both prefetchers off | 1.420 |
| EDP off, Next-N-Line on | 1.421 |
| Fixed defaults, cap 16 / fill 50% | 2.627 |
| EDP cap only, fill 50% | 2.726 |
| EDP fill only, cap 16 | 2.650 |
| EDP cap + fill, starting at 16 / 50% | 2.673 |
| Best fixed pair from the sweep, cap 8 / fill 100% | 2.740 |

This trace has very few instruction-cache misses after warm-up, so
Next-N-Line barely changes IPC. Use a trace with more instruction-cache
misses to test Next-N-Line.

For final tests, use the same trace, warm-up, and measured window for fixed
defaults, software only, hardware only, and software + hardware. Use the
**same hints** in both software-enabled runs. The reference results above
used no compiler hints.
