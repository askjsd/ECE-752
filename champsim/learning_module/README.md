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
| NNL degree + distance (one knob per trial) | `DUEL_LEARN=L1I DUEL_KNOBS_L1I=0,1 EDP_LEARN_FILL=0 EDP_LEARN_CAP_AND_FILL=0` |
| NNL degree only | `DUEL_LEARN=L1I DUEL_KNOBS_L1I=0 EDP_LEARN_FILL=0 EDP_LEARN_CAP_AND_FILL=0` |
| NNL distance only | `DUEL_LEARN=L1I DUEL_KNOBS_L1I=1 EDP_LEARN_FILL=0 EDP_LEARN_CAP_AND_FILL=0` |
| Both prefetchers | `DUEL_LEARN=1 EDP_LEARN_FILL=0` with `EDP_LEARN_CAP_AND_FILL` unset or `1` |

For NNL, knob 0 is degree and knob 1 is distance. A knob excluded from
learning stays at its starting setting. Set `NNL_DEGREE` and
`NNL_DISTANCE` to choose those starting values.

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

## Prefetcher evaluation

| Prefetcher | Traces to use | What they stress |
|---|---|---|
| **Instruction cache (L1I): Next-N-Line (NNL)** | `icachemisstraces/c_{seq,mixed,jump,random}_{16,64,256,1024}.champsim.xz` | Code walks with different footprints and call orders. Use the 64, 256, and 1024 traces to see how NNL handles instruction-cache misses. The size-16 traces are small-footprint controls. |
| **Data cache (L1D): Entangling Data Prefetcher (EDP)** | Pfbench traces such as `stream_fwd`, `stride_alt_4_8`, `gather_hw`, `phase`, and `fill_*`. The `k_ptrchase`, `k_reduce`, and `k_stencil` kernel traces give additional data access patterns. | Streaming, changing strides, indirect accesses, phase changes, and where prefetched data should fill. The data-heavy `marathon` scenarios in [Pfbench](../../benchmarks/pfbench/README.md#long-scenarios-for-online-learners) also exercise the learner over longer runs. |

The [full hardware-only sweep CSV](hardware-only-prefetcher-tuning-results/results.csv)
contains 4,235 completed runs across 16 instruction-cache traces, 58 Pfbench
traces, and 3 kernel traces. It includes run modes, instruction and cycle
counts, and IPC. The mixed-trace CSVs below come from separate runs.

Geometric-mean IPC change versus fixed defaults in the full sweep:

| Trace pack | NNL degree + distance | EDP cap | EDP fill | EDP cap + fill | Both learners |
|---|---:|---:|---:|---:|---:|
| Instruction cache (16) | +8.51% | -0.03% | +0.01% | +0.01% | +8.55% |
| Pfbench (58) | -0.01% | -0.05% | -0.07% | -0.11% | -0.17% |
| Kernels (3) | -0.03% | -0.19% | -0.02% | -0.07% | -0.03% |

### Instruction-cache results

The focused NNL comparison covers 352 configurations with [the dual-prefetcher config](../champsim_config_duel.json)
and EDP held at its defaults. Each of the 16 traces ran with 100,000 warmup
instructions and a target of 1 million measured instructions. We tested NNL
off, online learning, and all 20 combinations of degrees 1, 2, 4, 8, and 16
and distances 1, 2, 4, and 8. Degree is how many lines to prefetch. Distance
is how far ahead the first line is.

- **Online learning gained 8.2% IPC** over default NNL (degree 1, distance 1)
  across all 16 traces, using a geometric mean. Picking the best fixed setting
  independently for each trace gained **13.2%**.
- The learner improved IPC on all **12 larger traces**, by **2.9% to 32.6%**.
  The two biggest gains came from `c_seq_1024` and `c_mixed_1024`.
- On the four **size-16** traces, learning left IPC essentially unchanged.
  Turning NNL off improved IPC by **0.8% to 1.6%**.

IPC changes below are relative to default NNL.

| Trace | Best fixed degree / distance | Best fixed | Online learner | NNL off |
|---|---:|---:|---:|---:|
| `c_seq_16` | 1 / 1 | 0.0% | 0.0% | +1.6% |
| `c_seq_64` | 1 / 4 | +17.9% | +14.1% | -2.7% |
| `c_seq_256` | 1 / 8 | +18.5% | +15.5% | -2.7% |
| `c_seq_1024` | 4 / 8 | +60.0% | +32.6% | -22.6% |
| `c_mixed_16` | 1 / 1 | 0.0% | 0.0% | +1.0% |
| `c_mixed_64` | 8 / 2 | +11.1% | +9.2% | -1.9% |
| `c_mixed_256` | 8 / 2 | +12.3% | +9.1% | -2.7% |
| `c_mixed_1024` | 8 / 4 | +52.2% | +28.8% | -20.6% |
| `c_jump_16` | 1 / 1 | 0.0% | 0.0% | +1.1% |
| `c_jump_64` | 8 / 2 | +5.3% | +4.0% | -1.1% |
| `c_jump_256` | 8 / 1 | +5.9% | +5.2% | -0.1% |
| `c_jump_1024` | 8 / 2 | +19.1% | +9.5% | -12.4% |
| `c_random_16` | 1 / 1 | 0.0% | 0.0% | +0.8% |
| `c_random_64` | 8 / 2 | +3.4% | +2.9% | -0.4% |
| `c_random_256` | 8 / 2 | +4.3% | +3.0% | -0.1% |
| `c_random_1024` | 8 / 2 | +19.1% | +4.4% | -12.2% |

For commands and the EDP cap and fill learning modes, see the
[set-dueling guide](../SET_DUELING.md).

#### NNL phase change

Concatenate `c_seq_1024.champsim.xz` and `c_random_1024.champsim.xz` using
[concat_traces.py](../hardware_experiments/concat_traces.py). The random phase
starts at trace instruction 2,566,935 (zero-based). Both runs used a 100,000
instruction warmup and measured 7.1 million instructions.

| NNL mode | IPC | L1I load misses |
|---|---:|---:|
| Fixed degree 1 / distance 1 | 0.942 | 554,395 |
| Online degree + distance | 1.088 | 280,003 |

Online tuning gained **15.56% IPC** and cut L1I load misses by **49.49%**.
The learner confirmed degree 8 / distance 4 during the sequential phase,
then confirmed degree 8 / distance 2 after the switch to random accesses.
[Run CSV](hardware-only-prefetcher-tuning-results/nnl-phase-change-results.csv)

### Data-cache results

EDP alternates a cap duel scored by leader-set demand misses with a fill trial
scored by whole-cache time per retired instruction. Fill holds the confirmed cap
fixed and compares two 50,000-instruction windows. A prefetch that crosses
set groups is governed by the destination set's configuration. See
[SET_DUELING.md](../SET_DUELING.md) for the other duel controls.

Across the 58 Pfbench traces, turning EDP off lowered geometric-mean IPC by
**13.2%** with NNL fixed at its default. Online EDP tuning was within **0.11%**
of default IPC in the geometric mean for all three learning modes. Individual
traces varied:

| Pfbench trace | EDP off | Cap learning | Fill learning | Cap + fill learning |
|---|---:|---:|---:|---:|
| `stream_fwd` | -69.23% | -1.06% | +0.70% | -2.05% |
| `stream_rev` | -73.62% | +1.82% | -2.63% | -1.74% |
| `stride_alt_4_8` | +19.35% | +3.87% | -0.17% | +2.16% |
| `stride_zigzag_4_2` | -51.23% | -3.05% | +0.39% | -2.94% |
| `fill_no_oneshot` | -27.79% | +0.81% | +0.08% | +0.68% |

Percentages are IPC changes versus fixed defaults with both prefetchers on.
On the three kernel traces, each EDP learning mode was within 0.2% of fixed
defaults in the geometric mean.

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

### Mixed instruction and data traces

Each phase uses 2 million records, starting at the beginning of its source
trace and looping short inputs within the phase. Both runs warm up for one
full round and measure the remaining rounds, stopping 10,000 instructions
before the end of the trace. Defaults are NNL degree 1 / distance
1 and EDP cap 16 / fill 50%. In single-learner runs, the other prefetcher stays
on at its defaults.

| Trace | Phase mix per round | Warmup | Measurement target | Data |
|---|---|---:|---:|---|
| Balanced | 2 instruction, 2 data | 8M | 23.99M | [IPC CSV](hardware-only-prefetcher-tuning-results/mixed-balanced-results.csv), [phase CSV](hardware-only-prefetcher-tuning-results/mixed-balanced-phases.csv) |
| Data-heavy | 2 instruction, 6 data | 16M | 31.99M | [IPC CSV](hardware-only-prefetcher-tuning-results/mixed-data-heavy-results.csv), [phase CSV](hardware-only-prefetcher-tuning-results/mixed-data-heavy-phases.csv) |

| Mode | Balanced IPC | vs. defaults | Data-heavy IPC | vs. defaults |
|---|---:|---:|---:|---:|
| Both prefetchers off | | | 1.121 | -27.05% |
| Fixed NNL only | | | 1.237 | -19.54% |
| Fixed EDP only | | | 1.365 | -11.19% |
| Both fixed at defaults | 1.250 | 0.00% | 1.537 | 0.00% |
| NNL learning | 1.632 | +30.54% | 1.811 | +17.80% |
| EDP cap learning | | | 1.568 | +2.00% |
| EDP fill learning | | | 1.550 | +0.87% |
| EDP cap + fill learning | 1.256 | +0.44% | 1.561 | +1.59% |
| Both learning | 1.600 | +27.96% | 1.816 | +18.12% |

NNL learning gave the largest single-prefetcher gain on both mixes. NNL
learning alone had the highest IPC on the balanced trace. Learning both had
the highest IPC on the data-heavy trace, about 0.28% ahead of NNL learning
alone and 61.92% ahead of disabling both prefetchers.

To regenerate either mixed trace, run the builder from the repo root with the original
`icachemisstraces` and `Pfbench_traces` folders under `TRACE_ROOT`. The phase
CSV gives the input filename and instruction boundaries for every phase.
Allow 3.07 GB for the raw data-heavy trace or 2.05 GB for the balanced trace.
Set `MIX=balanced` to build the balanced trace.

```sh
TRACE_ROOT="$HOME/Downloads"
MIX=data-heavy
RESULTS=champsim/learning_module/hardware-only-prefetcher-tuning-results
python3 champsim/hardware_experiments/build_mixed_trace.py \
  "$RESULTS/mixed-${MIX}-phases.csv" "$TRACE_ROOT" "/tmp/mixed-${MIX}.champsimtrace"
```

Use the run modes above with `DUEL_SCORE=misses`, `DUEL_KNOBS_L1I=0,1` and
`DUEL_KNOBS_L1D=1` for the data-heavy run. Pass
`--warmup-instructions 16000000 --simulation-instructions 31990000`.
For a baseline with a prefetcher off, use `NNL_DEGREE=0` or `EDP_ENABLED=0`
with learning disabled.

### Final comparisons

For final tests, use the same trace, warm-up, and measured window for fixed
defaults, software only, hardware only, and software + hardware. Use the
**same hints** in both software-enabled runs. The reference results above
used no compiler hints.
