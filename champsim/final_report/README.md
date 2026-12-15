# Final report: static vs dynamic prefetcher tuning

Scripts that produce every number and plot in the final report. The L1I uses next-N-line (NLN) and
the L1D uses the Entangling data prefetcher (EDP), both from `champsim_config_duel.json`.

| Script | What it does |
| --- | --- |
| `run_report.py` | Static tuning per benchmark and cache, then every configuration on every benchmark (`--mode compiled`, default; `--mode fixed` for the old trace-based tuning) |
| `static_compiled.py` | Static tuning with hints compiled into the program: every CARBS sample is a rebuilt binary and a new trace |
| `compiled.py` | Builds each benchmark from C source with a hint spec, traces it with DynamoRIO; cached by content hash |
| `hint_pass.py` | The assembly pass that writes hint markers into `gcc -S` output |
| `static_tuning.py` | Fixed-trace static tuning (hints from a file; used by `--mode fixed` and on Windows) |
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
and then the L1 fill threshold (`EDP_LEARN_CAP_AND_FILL`, on by default in learn mode).
`results/fixed_traces/` holds the earlier fixed-trace results, made before that merge, when the
learner tuned the request cap only.

## Hints compiled into the program (default)

Every benchmark is rebuilt from its C source (`compiled.recipe()`; pfbench, codewalk, marathon,
flagbench and custom kernels, flags as in `benchmarks/README.md`, pfbench with `PFB_NO_SWPF`).

1. **Prepare.** Build with no hints, trace, and simulate with prefetching off while counting
   misses per load PC and per 4 KiB code chunk. The top 16 loads (at least 1% of L1D misses) and
   top 16 chunks (at least 0.25% of L1I misses) become hint slots. The base build has every slot
   with an empty setting; `off`, `default` and the learner run on its trace.
2. **CARBS** samples the program-wide setting; each sample is compiled in (a marker at the trace's
   first instruction), rebuilt, retraced and simulated.
3. **Assign + refine** give slots their own settings, again one build and trace per try.

A hint is `nopl (0x50460000|kind<<12|cfg)(%rax)`, a no-op on real hardware, placed by
`hint_pass.py`: before a load (EDP setting for that load), at a function's entry and before its
returns (next-N-line setting for that function's code), and at the trace start (global settings).
`dr_trace/to_champsim.py` turns markers into marker records and does not count them as
instructions. ChampSim's trace reader drops them and records the hint
(`source-*/inc/pf_hint_registry.h`), so they cost no simulated instructions. Before the components
initialize, ChampSim reads the first records, so the compiled global settings are the prefetchers'
starting settings (and the learner's starting point). Every build of a benchmark keeps the same
slots, so they share one code layout.

`marathon` is traced for the first 20M instructions of its ROI only (each trace records 200M
instructions with DynamoRIO, about 15 minutes), with a CARBS budget of 8 + 4.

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
export DR=~/pin-dl/dr/DynamoRIO-Linux-11.3.0-1 PY=~/pin-dl/venv/bin/python
python3 final_report/run_report.py --jobs 20            # compiled hints; several hours; resumable
python3 final_report/run_clock.py --jobs 4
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

On Windows the report runs in `--mode fixed`: static hints come from a file on the existing
traces, because compiling them in needs gcc and DynamoRIO for every CARBS sample. The simulator
also reads compiled-hint traces, so traces made on Linux (`results/compiled/traces`) run there too.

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
- `results/compiled/`: per-source assembly, objects, binaries, traces and instruction indices, by
  content hash (not in git).
- `results/static/<suite>/<trace>/`: `prep.json` (slots, base trace), tuning logs and
  `static_<cache>.json` (settings, hints, every build tried).
- `results/eval/<suite>/<trace>/<config>.json`: the evaluation runs that `summarize.py` reads.
- `results/clock/<kernel>/`: DVFS tuning (`carbs.json`) and the combined runs (`report.json`).
