# ECE 752 • Does a regional EDP starting value help?
Three Pfbench microbenchmarks on the Linux duel simulator. The prototype runs as a build-time patch against the exact tested source. The default simulator on this branch stays unchanged.

**Start here** &nbsp; [Controlled DVFS results](#controlled-clock-transitions) | &nbsp; [Matched timings](results/matched.csv) | [Run grid](grid.csv) | [Learning events](results/events.csv) | [Reproduce](#reproduce)

**The measured runs do not establish an early advantage from compiler hints.** Gather was the only input whose training selected different settings. The combined run initially took longer than runtime alone. By the last checkpoint it saved 0.20% against runtime, while holding the seed fixed saved 4.22% against fixed defaults. Combined took 4.65% longer than static there. Stream and phase both received the default settings, so neither demonstrates a gain from better setting selection.

## Fixed-clock results

Times below are cumulative simulated microseconds. Each row ends on the same retired instruction count across all four arms. Percent change is 100 × (combined time / runtime time − 1). Negative means less elapsed time. Within each workload the four arms replay the identical 635,000-record trace from one compiler-marked binary, with the same simulator binary and warm-up request. The rows across workloads are separate experiments.

| Pfbench | Seed cap / fill | Exact ROI retired | Fixed | Static | Runtime | Combined | Combined vs runtime |
|---|---|---:|---:|---:|---:|---:|---:|
| Sequential stream | 16 / 50% | 49,998 | 37.875 | 37.875 | 37.8245 | 37.8245 | 0.00% |
| | | 599,861 | 170.558 | 170.558 | 173.846 | 172.6295 | −0.70% |
| Indirect gather | 4 / 100% | 50,000 | 42.2635 | 42.4985 | 42.2635 | 42.4985 | +0.56% |
| | | 599,989 | 156.818 | 150.1985 | 157.502 | 157.1865 | −0.20% |
| Alternating phase | 16 / 50% | 49,997 | 31.2855 | 31.2855 | 31.2855 | 31.2855 | 0.00% |
| | | 599,999 | 270.946 | 270.946 | 271.247 | 271.247 | 0.00% |

**Read results/matched.csv first.** The eight cumulative targets are 25k, 50k, 100k, 200k, 300k, 400k, 500k and 600k. ChampSim retires up to four instructions per cycle. We logged end-of-cycle counts during the last 512 instructions up to each target and used the largest shared count at or below it, chosen without consulting times. The first probe pass had only coarse crossings. Both passes gave identical endpoint rows, including unadjusted actual counts in matrix.csv. The dense pass supplies the exact comparisons. The instrumentation only reads counters. No clock, retirement or stopping rules changed.

* **Gather** began 0.77% slower near 25k. The first measured checkpoint ahead of runtime was 499,975 instructions (0.05% less time). The two learners accepted their first fill change after 102,688 and 102,700 ROI instructions respectively, switching to 0%, then both accepted 75% near 511k. Their final reported caps remained 16 and 4. The runtime learner did not preserve the static seed's advantage. Results cover one profile split and offer no evidence of stable convergence.
* **Stream** was tied through the 300k checkpoint. The combined learner returned to cap 16 after 485,694 instructions while runtime ended at 8. The seed was identical to default. Entry restarts the trial and changes alignment with subsequent traffic, so the later difference cannot be credited to a better seed. Gather also includes this entry effect.
* **Phase** alternates randomly placed two-line runs with sequential accesses. Both learners accepted cap 8 at 281,985 and fill 25% at 381,985. Their elapsed times matched at all eight checkpoints. There is one compiled function region for this workload. The individual phases are internal to it.

See learning.csv for confirmed cap moves and accepted fill updates. events.csv retains the event text and subtracts actual warm-up from absolute retirement counts. A provisional switch can be undone. The last accepted move does not establish convergence.

## What ran and what remains open

| Source | Fixed defaults | Static | Runtime only | Combined |
|---|---|---|---|---|
| Unmodified main, each of three traces | Ran | No EDP decoder | Ran | No EDP decoder |
| Private prototype, each of three traces | Ran | Ran | Ran | Ran |

The six upstream controls matched their prototype counterparts exactly in instructions, cycles and elapsed ps. The 12 prototype cells all used one simulator. Fixed starts EDP at cap 16 and fill 50%, learning disabled. Static applies the compiled seed once, learning disabled. Runtime starts learning from defaults. Combined enters the region with that same static seed and continues cap and fill learning. The enable bit stays on for every run. Cap limits requests per prediction target. Fill is the L1D pressure threshold for routing requests to L2. Next-N-Line instruction prefetching stays fixed at degree 1 and distance 1. No compiler-seeded NNL, mixed dual-policy, production decoder, multi-region return or compiler-selected DVFS policy is claimed.

The [clock check](../clock_roi_check) is a separate experiment. The original runs in results/ used a 500 ps clock with zero transitions. The paired frequency experiment is in dvfs-results/. IPC is retired instructions divided by cycles. Time is ChampSim ROI time_ps, independent of host runtime.

## Same-entry restart control

The fixed-clock tests below recover the six pairs from the earlier testing patch fc0bed0. The [scheduled version](#same-entry-restarts-with-dvfs) repeats them after the clock fix.

Both arms now call the same learner restart on the same region-entry load.
The default-restart arm receives 16 / 50%, and the hinted-restart arm receives
the settings emitted from the existing training profile. Both start the
process at 16 / 50%. The runner verifies the same trace, actual warm-up count,
entry PC, region ID and retired instruction count at entry, and identical
commands and environment settings apart from the region map. The two maps
share the same address interval and differ only in cap and fill where the
profile picked a nondefault pair. Each checkpoint uses the greatest shared
retirement count at or below the target.

| Input | Hint cap / fill | Time change near 25k | Matched retirement near 600k | Default / hinted time at final checkpoint |
|---|---:|---:|---:|---:|
| Gather, seed 37 | 4 / 100% | +0.77% | 599,999 | 157.5035 / 157.1880 µs |
| Gather, seed 53 | 4 / 100% | +1.42% | 600,000 | 156.6880 / 157.5155 µs |
| Gather, seed 101 | 4 / 100% | −0.28% | 599,998 | 157.8790 / 157.5535 µs |
| Gather, seed 211, 16,384 data lines | 4 / 100% | +0.37% | 599,936 | 170.1580 / 170.2775 µs |
| Stream, seed 37 | 16 / 50% | 0.00% | 599,999 | 172.6550 / 172.6550 µs |
| Phase, seed 37 | 16 / 50% | 0.00% | 599,999 | 271.2470 / 271.2470 µs |

The hint lowered final time on two of the four gather inputs by about 0.20%
each. The other two finished 0.53% and 0.07% slower. Stream and phase tied
at all checkpoints with identical seeds. The three additional held-out
inputs use the same seed-11 gather profile, so the comparison covers transfer
of one trained hint across seeds and one larger data footprint.

[Matched times for all 48 checkpoints](restart-results/matched.csv) ·
[Entry checks and trace hashes](restart-results/entries.csv) ·
[Simulation logs, region maps and extra traces](restart-results/evidence.zip)

With the built duel simulator, replay the archived inputs with
`bash run.sh restart "$work/bin" "$work/restart"`. To include the three
additional inputs, unpack the evidence ZIP and add
`--extra --traces /path/to/unpacked/extra-traces`. Omit `--traces` to
regenerate them with the same DynamoRIO and Capstone setup described below.

### Same-entry restarts with DVFS

The [scheduled restart experiment](restart-dvfs/matched.csv) repeats the same six fixed-clock controls with the two clock changes described [below](#controlled-clock-transitions). Each pair has an identical trace, load PC, entry retirement and warm-up. The default arm explicitly restarts with 16 / 50%. The other arm restarts with the training profile. This isolates the value of the starting settings from restarting the learner.

| Input | Matched ROI retired near 600k | Default time (ps) | Hinted time (ps) | Time change |
|---|---:|---:|---:|---:|
| Gather 37 | 599,999 | 137,397,250 | 137,091,750 | -0.222% |
| Gather 53 | 599,998 | 137,524,250 | 138,070,250 | +0.397% |
| Gather 101 | 599,998 | 138,100,250 | 138,189,250 | +0.064% |
| Gather 211, wider data | 599,990 | 150,783,500 | 151,041,750 | +0.171% |
| Stream | 599,997 | 154,908,500 | 154,908,500 | 0.000% |
| Phase | 599,999 | 247,861,250 | 247,861,250 | 0.000% |

Under this schedule the hint reduced final time on one of four gather inputs. At the first checkpoint only seed 101 benefited. Stream and phase had identical settings across arms and tied at every checkpoint. This small set gives no consistent gain. [Entry data](restart-dvfs/entries.csv) and [scheduled logs and maps](restart-dvfs/evidence.zip) accompany the results.

To reproduce both restart comparisons with the previously built simulators, use the archived traces and their original symbol addresses.

    python3 -m zipfile -e restart-results/evidence.zip "$work/extra"
    bash run.sh restart "$work/bin" "$work/restart-fixed" --extra --traces "$work/extra/extra-traces"
    bash run.sh restart "$work/bin" "$work/restart-dvfs" --extra --traces "$work/extra/extra-traces" --dvfs

## Source audit and EDP bridge

The measured baseline is [69fa9105c9f6dc3967b77556628adedb98a683ba](https://github.com/askjsd/ECE-752/tree/69fa9105c9f6dc3967b77556628adedb98a683ba). The Kewei branch predates parts of that baseline. The build extracts only the 322 inputs in [source-blobs.txt](evidence/source-blobs.txt) from local Git objects. It verifies their IDs and applies the clock fix to both builds and the EDP and timing patches only to the prototype in a new build directory. See the [software handoff contract](https://github.com/askjsd/ECE-752/blob/69fa9105c9f6dc3967b77556628adedb98a683ba/champsim/learning_module/README.md#software-handoff).

1. The first missing contract is the producer and decoder for EDP settings. The existing region_hints.py emits KNOBBED_PC_REGIONS for a different prefetcher. The duel config uses next_n_line and edp. The normal DynamoRIO converter packs a 64-byte little-endian record with IP, branch fields, register IDs and memory addresses. It recognizes a DVFS marker in destination register slot zero (254). No EDP tuple is encoded or decoded. See dr_trace/to_champsim.py lines 23–27 and 171 and source-linux/inc/instruction.h lines 135–141.
2. Linux src/ooo_cpu.cc lines 505 and 614 carry the load IP into the request. src/cache.cc line 265 passes it into EDP. [edp.cc](https://github.com/askjsd/ECE-752/blob/69fa9105c9f6dc3967b77556628adedb98a683ba/champsim/modules/prefetcher/edp/edp.cc#L875) provides enter_duel_region but its normal cache callback has no caller for that API. set_duel.h lines 285–336 implement the region lookup and restart. The earlier synthetic-ID unit test alone cannot verify the handoff.
3. **Local profile-guided compiler prototype.** suite.py builds a reduced Pfbench dispatcher, retaining the project kernel bodies and pfb_roi_begin. Six fixed candidate pairs taken from EDP's screening pool run per training input on upstream, targeting 200k instructions after 2,048 warm-up. Minimum measured ps per retired instruction wins with list order breaking ties in favor of defaults. Training uses seed 11, test seed 37. Stream uses 8,192 vs 16,384 lines because its access sequence ignores the seed. Gather uses 8,192 index entries and 8,192 data lines. Phase changes every 2,048 accesses. Actual trace commands are in evidence/train.log and prepare.log. The training objective is used only to choose settings. No held-out timing selects a seed.
4. GCC compiles the generated hints.c with function references and settings into an ELF .edp_hint section linked into the held-out workload. The settings originate in offline profiling. GCC emits the records and the linker resolves addresses. No existing team compiler pass is credited with generating EDP settings. objcopy extracts the section and nm supplies function sizes for a sorted, half-open PC map in decimal. The normal ChampSim trace has no inserted records. The [region patch](region.patch) reads this sidecar only when requested. It applies set_knobs or enter_duel_region in the live L1D callback on the first matching post-warm-up load. The function start is the ID. Unmapped loads retain the prior setting. This single-core prototype omits modeled metadata lookup overhead and uses cache arrival order.
5. The 25k gather gate checks the real load PC 0x404620, the k_gather interval beginning at 0x4041c0, the extracted 4 / 100 pair, and the effective configuration from both static and learning paths. The combined log independently records the learner's region entry. See [gate.csv](results/gate.csv) and logs/prototype-gather-combined-25000-16-50.log in [logs.zip](results/logs.zip). The filename suffix denotes process defaults. seed_cap and seed_fill show the delivered values. Trace record 2,054 is the first measured occurrence of that load PC. The simulator log reports 2,056 total retired at callback time. These counters have different meanings.

These are bounded trace-driven microbenchmarks. They do not estimate application performance, energy, significance across seeds or the value of a production compiler. The tests do not charge calibration or sidecar parsing to the simulated CPU.

## Reproduce

Run from benchmarks/edp_matched with Python 3.11 or later. Verification checks the saved simulator outputs and does not launch new simulations.

    python -B bench.py verify
    python -B verify_restart.py

On Linux or WSL, the following also checks file hashes.

    bash run.sh verify

For a simulator replay, make sure the pinned commit is present in the local clone. A shallow or single-branch clone may need to fetch main first. Use Bash, git, patch, GNU make, binutils and an existing ChampSim vcpkg_installed directory with x64-linux headers and libraries for CLI11, fmt 10, nlohmann-json, zlib, bzip2 and liblzma. The recorded build used GCC 14.2.0 on Debian 13. Use a new Linux build path without spaces.

    export DEPS=/absolute/path/to/vcpkg_installed
    work=$(mktemp -d)
    bash run.sh build "$work/bin"
    bash run.sh gate "$work/bin" "$work/gate"
    bash run.sh replay "$work/bin" "$work/replay"

The gate checks static and combined delivery of a nondefault setting on gather. Replay uses the six archived input traces, reruns the six baseline controls, two short gates and twelve prototype cells, then compares the timings and learning events to the saved CSVs. The three training traces are verified by hash. Calibration is repeated only by fresh.

For new profiles and traces, also install static C libraries, Capstone 5.0.9 and DynamoRIO 11.92.20798 on a host permitting setarch -R.

    export DR=/absolute/path/to/DynamoRIO-Linux-11.92.20798
    bash run.sh fresh "$work/bin" "$work/regenerated"

Each output directory must be new. Toolchain or input changes may change function addresses, profile winners or event timing. The gate fails if a new training split selects the default for gather. Investigate changed inputs before comparing results.

## Evidence

- [Configuration](champsim_config_duel.json), [measured executable hashes](evidence/observed.sha256) and [replay hashes](evidence/replay-binaries.sha256). The dense probe is exact/prototype. The earlier prototype had only coarse crossings.
- [Training measurements](results/train.csv), [generated C](results/hints.c), [ELF dump](results/elf.txt), selected symbols in results/test.nm, and [the region map](results/test.map).
- [Raw logs and per-run JSON commands](results/logs.zip). Paths in CSV rows refer to files inside the ZIP. The verifier extracts them automatically. [Unmodified controls](results/upstream.csv) and [all four prototype modes](results/matrix.csv) retain the original retirement overshoot. Use [matched.csv](results/matched.csv) for comparisons.
- [Region decoder](region.patch) and [passive retirement probe](prefix.patch). The initial runs used the train, prepare and matrix entry points in suite.py. The branch wrapper sources the same input files from Git and shares the parser in clock_roi_check.

## Controlled clock transitions

Run these commands after the build and fixed replay above.

    bash run.sh dvfs "$work/bin" "$work/dvfs"
    python3 -B compare_clocks.py "$work/replay" "$work/dvfs" "$work/clock_pairs.csv"


The simulator uses the [clock stall fix](https://github.com/askjsd/ECE-752/blob/e222c2514b8cc5bb1c51376fe4b5770b4f738f61/champsim/source-linux/src/ooo_cpu.cc) in both builds. The build checks that the patched CPU file has the expected Git blob ID. The recorded run used GCC 15.2 on Ubuntu under WSL. The upstream label in dvfs-results denotes the control build with the clock fix and without the EDP bridge or retirement probe.

DVFS mode uses the simulator's existing retired-instruction test hook on unmodified traces. Each of the 12 prototype runs and six controls starts at 500 ps, switches to 250 ps at 102,050 total retired instructions and returns to 500 ps at 402,050. Counts include warm-up. The transition penalty is 2,000 ns with zero dwell. The short handoff checks finish before the first switch. This schedule tests time accounting under changing frequency. It does not measure a compiler's clock policy.

The verifier requires two ROI transitions, positive time at both periods and exact agreement between their sum and the simulator's time_ps. Timings in matched.csv come from the simulated clock at common retirement counts. Compare modes within the same schedule. The variable-clock run writes into a new output directory so it cannot replace the archived baseline.

### What changed under the schedule

[Clock pairs](dvfs-results/clock_pairs.csv) compares the same prefetch policy with and without the clock schedule. Each row ends on the last common retirement boundary at or below its target. The 96 comparisons cover eight checkpoints, three workloads and four policies. Negative elapsed change means the scheduled run took less simulated time. The period columns sum to the full ROI time, not the shorter prefix.

| Runtime-only EDP | Matched instructions | Fixed clock (ps) | Scheduled (ps) | Change |
|---|---:|---:|---:|---:|
| Stream | 599,981 | 173,867,000 | 154,906,500 | −10.91% |
| Gather | 599,999 | 157,503,500 | 137,397,250 | −12.77% |
| Phase | 599,999 | 271,247,000 | 247,861,250 | −8.62% |

[Four-way comparison under DVFS](dvfs-results/matched.csv) uses a common retirement boundary across policies within one schedule. At the last checkpoint the combined policy tied runtime-only on stream and phase. On gather it took 0.22% less time than runtime-only and 2.44% more than static. Only gather received a nondefault EDP seed. These are single-input timing measurements. They do not establish energy savings or show that a compiler chose the best switching points.

The [scheduled logs](dvfs-results/logs.zip) and [fixed replay logs](dvfs-results/fixed-logs.zip) include the command and policy environment for each run. Both use the same executable hashes. The fixed replay reproduced the archived comparison and event CSVs. Run `bash run.sh verify` to recalculate both comparisons from the saved evidence.
