# Benchmarks

Every workload used in the prefetcher experiments (knob tuning, region and
per-instruction hints, set dueling, the WarmStart learner), in one place.
**SPEC CPU 2017 traces are kept outside the repository, in `~/spec-traces/`**
(23 SimPoint traces, `*.champsimtrace.xz`); pass their paths to the tools as before.

| folder | in git | what it is |
|---|---|---|
| [pfbench/](pfbench/README.md) | yes | prefetcher stress kernels and their suite (`run_all.py`): one access pattern per kernel, plus (on the branches that add them) the mixed-pattern `mixload`/`spmv`, the instruction-cache test `codewalk` and the long learner scenarios `marathon` |
| [flagbench/](flagbench/README.md) | yes | compiler-flag kernels and the CARBS / random / hill-climbing tuners (`flagbench/tuners.py`, imported by `champsim/knob_carbs.py` and others) |
| `custom/` | yes | one-off kernels: `k_mix2s.c` (`k_mix2` scaled to ~12 M instructions) and `k_mixload.c` (stream + pointer chase in one loop) |
| `tools/` | yes | `make_elf_manifest.py` (region manifest from an ELF and a trace) and `fakem5/gem5/m5ops.h` (ROI markers for tracing flagbench) |
| `traces/` | **no** | traces, the binaries they were made from and region manifests (several GB; see below) |

Python tools import the tuners as `from flagbench import tuners`, so `benchmarks/` must be
on the import path. The `champsim/` scripts add it themselves; for your own scripts use
`PYTHONPATH=$PWD/benchmarks:$PWD` from the repo root.

## Traces (`traces/`, not in git)

All traces cover only the program's measured region (ROI), made with
`champsim/dr_trace/trace_dr.sh -S <roi begin> -E <roi end>`, xz-compressed ChampSim
input (`*.champsim.xz`, which ChampSim reads directly). Addresses are virtual. None
contain software-prefetch addresses: the project models hardware prefetchers only.

| path | traces | what it is | warm-up / simulation used |
|---|---|---|---|
| `pfbench/traces/` (inside pfbench, also not in git) | one per suite entry | the pfbench suite, one pattern per kernel (software-prefetch variants are not in the suite); `*.json` holds each trace's command (`pfbench/run_champsim.py --trace-only` remakes them) | first 20% / rest; half for `chase*`, `jump*` |
| `traces/multi/` | 3 | `mixload`, `mixload_e4`, `spmv`: loads that want different prefetchers | half / rest |
| `traces/codewalk/` | 16 | `c_<order>_<KiB>` = `pfbench codewalk --order=<order> --code-kib=<KiB>`, orders seq/jump/mixed/random, 16/64/256/1024 KiB | first 25% / rest |
| `traces/marathon/` | 15 | `pfbench marathon --scenario=<name>`; `steady_<phase>` = `--scenario=steady --phase=<phase>` (28-94 M instructions; `steady_pollute` stops at the 100 M trace cap) | 1 M / rest |
| `traces/phase/` | 1 | `pfbench phase`, with its binary and region manifest | 500 K / 1.5 M |
| `traces/flagbench/` | 13 | every flagbench kernel (`m5_work_begin` to `m5_work_end`), with its binary and region manifest | first 20% / rest |
| `traces/custom/k_mix2s/`, `traces/custom/k_mixload/` | 1 each | the custom kernels, with binary and region manifest | 2.4 M / 9.6 M; 460 K / 1.83 M |
| `traces/bin/` | | the `pfbench` binaries the codewalk and marathon traces were made from | |

Region manifests describe one exact binary (PC ranges), so a manifest is kept next to
the binary it was made from. flagbench kernels have tiny code (0.5-5 KB) and never miss
in the L1I; use `codewalk` to test instruction prefetchers. pfbench traces are meant for
the L1-only config (`champsim/champsim_config_knobbed_l1only.json`) except `fill_*` and
`stream_holes_l2gap_*`; `codewalk`, `marathon`, `multi` and the flagbench traces were run
on the full hierarchy.

## Making traces

From the repo root:

```bash
export DR=~/pin-dl/dr/DynamoRIO-Linux-11.3.0-1 PY=~/pin-dl/venv/bin/python \
       LD_LIBRARY_PATH=~/pin-dl/libs/usr/lib/x86_64-linux-gnu
make -C benchmarks/pfbench
# a pfbench trace (non-PIE build), e.g. a marathon scenario
champsim/dr_trace/trace_dr.sh -o benchmarks/traces/marathon/regime.champsim -S pfb_roi_begin \
    -E pfb_roi_end -t 100000000 -W 500000000 -- benchmarks/pfbench/pfbench marathon --scenario=regime --quiet=1
# a flagbench (or custom) kernel: build with the ROI markers, trace, make its manifest
gcc -O3 -g -no-pie -fno-pie -I benchmarks/tools/fakem5 -I benchmarks/flagbench/kernels \
    -o k_reduce benchmarks/flagbench/kernels/k_reduce.c -lm
champsim/dr_trace/trace_dr.sh -o k_reduce.trace -S m5_work_begin -E m5_work_end -t 5000000 -- ./k_reduce
python benchmarks/tools/make_elf_manifest.py champsim k_reduce k_reduce.trace k_reduce.regions.json
xz -T0 k_reduce.trace
```

The custom kernels build the same way, with `-I benchmarks/flagbench/kernels` for
`k_mix2s.c` (it includes `common.h`) and just `-I benchmarks/tools/fakem5` for
`k_mixload.c`.
