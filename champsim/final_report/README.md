# Final report: static vs dynamic prefetcher tuning

Scripts that produce every number and plot in the final report. The L1I uses next-N-line (NLN) and
the L1D uses the Entangling data prefetcher (EDP), both from `champsim_config_duel.json`.

| Script | What it does |
| --- | --- |
| `run_report.py` | Static tuning per trace and cache, then every configuration on every trace |
| `static_tuning.py` | Static tuning of one cache on one trace: CARBS on the global knobs, then per-instruction hints |
| `run_clock.py` | Clock analysis: CARBS tunes the DVFS compiler pass per flagbench kernel, then combines it with prefetching (Linux only) |
| `summarize.py` | Tables (`results/summary.json`, `results/per_trace.csv`) and plots (`plots/*.png`) |
| `run_report_windows.py` | Windows: builds the simulator natively, then runs `run_report.py` and `summarize.py` |
| `common.py` | Trace list, warm-up rules, one cached simulation, output parsing |

## Configurations

| Name | L1D (EDP) | L1I (NLN) |
| --- | --- | --- |
| `off` | off | off |
| `default` | on, 16 requests per target, L1 fill below 50% MSHR use | degree 1, distance 1 |
| `static_l1d` / `static_l1i` / `static` | CARBS global setting + per-load hints | CARBS global setting + per-4 KiB-chunk hints |
| `dyn_l1d` / `dyn_l1i` / `dyn` | online set-dueling learner (`DUEL_LEARN`) | same |
| `static_dyn` | static settings and hints, learner on the unhinted rest | same |

The `_l1d` and `_l1i` variants tune that cache only and leave the other at its default.

Since the merge of `main` (EDP cap + fill learning), `DUEL_LEARN` on EDP learns the request cap
and then the L1 fill threshold (`EDP_LEARN_CAP_AND_FILL`, on by default in learn mode). The
committed `results/` and `plots/` were produced before that merge, when the learner tuned the
request cap only; rerun `run_report.py` to refresh the dynamic numbers.

## Per-instruction hints (simulator side)

`modules/prefetcher/pc_hints.h` adds two environment variables per prefetcher:

- `EDP_PC_HINTS=<file>` / `NNL_PC_HINTS=<file>`: one line per instruction, `<pc> key=value ...`.
  EDP keys are `enabled`, `max_requests` and `l1_fill`, matched on the load whose deltas are
  prefetched. NLN keys are `degree` and `distance`, matched on the code chunk of the fetch
  (`NNL_PC_GRAIN` bytes, default 64; the tuner uses 4096).
- `EDP_PC_STATS=N` / `NNL_PC_STATS=N`: print the N instructions or chunks with the most misses.

With no hint file, the simulator behaves exactly as before (checked cycle for cycle).

## Linux

```bash
cd champsim
KNOBBED_BUILD=$HOME/champsim-final KNOBBED_CONFIG="$PWD/champsim_config_duel.json" ./build_knobbed.sh linux
export LD_LIBRARY_PATH=~/pin-dl/libs/usr/lib/x86_64-linux-gnu
python3 final_report/run_report.py --jobs 20            # several hours; resumable
DR=~/pin-dl/dr/DynamoRIO-Linux-11.3.0-1 PY=~/pin-dl/venv/bin/python python3 final_report/run_clock.py --jobs 4
python3 final_report/summarize.py
```

## Windows

Prerequisites are the same as for `champsim\run_knob_tuning_windows.py`: Python 3 with `numpy` and
`matplotlib`, LLVM clang/clang++, GNU Make, and ChampSim's vcpkg dependencies built in
`champsim\source-windows\vcpkg_installed\x64-windows`. No `xz` tool is needed.

```powershell
python -m pip install numpy matplotlib
python champsim\final_report\run_report_windows.py                    # build + run + summarize
python champsim\final_report\run_report_windows.py --jobs 8 --only codewalk
python champsim\final_report\run_report_windows.py --summarize-only
```

The simulator is built in `C:\champsim-final` by default (`--build-dir`; no spaces allowed).
`--binary <exe>` skips the build.

The clock analysis does not run on Windows. It needs gcc and DynamoRIO, and the clock-scaling
changes exist only in `champsim/source-linux`. To include it in a Windows summary, copy
`results/clock` from a Linux run.

## Traces

Traces are not in git (see `benchmarks/README.md`). The report uses 88: `benchmarks/pfbench/traces`
(39), `benchmarks/traces/multi` (3), `flagbench` (13), `custom` (2), `codewalk` (16) and
`marathon` (15). Warm-up and measured lengths follow the README's table; `common.traces()` has
the rules.

## Results layout

- `results/runs/<hash>.json`: one parsed simulation each. This is a cache keyed by trace, lengths,
  binary and environment, so reruns skip finished work.
- `results/static/<suite>/<trace>/`: tuning logs, `static_<cache>.json` and the chosen hint files.
- `results/eval/<suite>/<trace>/<config>.json`: the evaluation runs that `summarize.py` reads.
- `results/clock/<kernel>/`: DVFS tuning (`carbs.json`) and the combined runs (`report.json`).
