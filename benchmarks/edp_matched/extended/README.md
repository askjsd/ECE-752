# Does starting from a profile help EDP learn faster?

These experiments extend the matched-restart benchmark on Kewei at 6eab9a2.
They use its source pin 69fa9105, clock patch, region patch and prefix probes.
Only the exported simulator is instrumented. The main prefetcher is unchanged.

**Finding.** On recorded gather, starting from either new profile helped on the
original-size test at 600k instructions and hurt on the wider test. We also
found one reason that learning can lose to a fixed setting. The learner accepted
a change in L1 fill threshold that hurt every recorded test. Rejecting just that
decision recovered some of the loss. Saving settings across regions worked on
both modeled inputs, with no consistent speedup.

All percentages compare simulated elapsed time at the last shared retirement
boundary within 511 instructions of the target. Negative means faster. Each
comparison uses the same input, warmup retirement, entry point and instruction
count. Different comparison groups may have slightly different endpoints.
The two clock schedules replay the same four inputs. They are not eight
independent samples. These are deterministic comparisons with a small sample.

## P2 · Profile transfer

We ran the existing six cap/fill pairs at a fixed clock for 200k instructions
per training input. We selected the lowest ps per retired instruction, with
pool order breaking ties. The first number limits requests per target. The
second is the L1 fill threshold in percent. All transfer arms restart the same
cap-and-fill learner at the first mapped load. The default is 16/50.

### Recorded gather traces

We repurposed two existing gather inputs as separate training profiles.
They are disjoint from the two test inputs in this transfer experiment.
All four had been exercised in earlier studies, so this is a retrospective test.
We held the map range constant and changed the hint directly. The compiler
bridge was not rerun.

| Training seed | Winner | Test seed and data lines | Fixed 50k | Fixed 600k | Scheduled clock 600k |
|---|---|---|---:|---:|---:|
| 53 | 16/100 | 37 · 8,192 | −0.225% | −0.170% | −0.004% |
| 101 | 4/100 | 37 · 8,192 | +0.556% | −0.200% | −0.222% |
| 53 | 16/100 | 211 · 16,384 | +0.985% | +0.193% | +0.155% |
| 101 | 4/100 | 211 · 16,384 | +1.337% | +0.072% | +0.172% |

The two hints even disagree on the direction of the early result on seed 37.
A better endpoint does not establish faster initial learning. Seed and data
size both change on the wide input, so we cannot isolate which caused the loss.
The 53 training winner beat the runner-up by only about 0.10%.

### Two additional Pfbench workloads

Intel Pin could not run in the Windows session. For these workloads and P4,
access_trace.c executes the pinned Pfbench kernels and captures their actual
demand-load offsets. It normalizes array bases and emits a five-instruction
model per load with artificial PCs, registers, dependencies and branches.
The loop omits other compiled instructions, stores and setup. The timings
describe this controlled model. **Do not present them as native program results.**

| Workload | Training seed | Winner | Test 37 at 1.2M | Test 53 at 1.2M |
|---|---|---|---:|---:|
| bursts | 11 | 16/50 | 0% | 0% |
| bursts | 23 | 4/50 | −0.072% | +0.060% |
| pollute | 11 | 16/50 | 0% | 0% |
| pollute | 23 | 16/50 | 0% | 0% |

Bursts reads runs of eight cache lines with jumps. Pollute interleaves a hot
working set with cold runs. Three winners equal the default, so the identical
timings on those rows are a control. Only one profile changed the starting
point. It saved 0.81% at 50k on seed 37 but lost 0.39% at 100k.

## P3 · Why did combined tuning lose to static?

On the original four recorded gather inputs we fixed the starting pair at
4/100. We tested neither knob learning, cap only, fill only, and both learning.
The combined arm reproduced the archived hinted time at every one of the
64 original matched checkpoints across both clock schedules.

| Mode vs static near 600k | Fixed clock | Scheduled clock |
|---|---:|---:|
| Cap only | +0.11% to +3.51% | −0.07% to +1.75% |
| Fill only | +2.65% to +3.92% | +1.19% to +2.41% |
| Combined | +3.47% to +4.65% | +1.64% to +2.62% |

**Why a bad choice can look good.** The fill learner compares successive
50k-instruction windows and accepts a candidate if normalized elapsed time
falls by more than 2%. The work can get easier between windows. On fixed-clock
seed 37, the static run itself took 42.4985 µs for the first 50,000 instructions
and only 12.4355 µs for the next 49,960. Fill-only took 13.1450 µs for that
second interval, about 5.7% longer than static, yet it accepted 0% fill at
retired count 102,060 including warmup. These intervals approximate the
learner's windows. The combined run made its first decision at 104,749.

**Direct test.** The veto arm still runs the initial 0% trial. It rejects
only the first 100% → 0% decision, then resumes normal combined learning.
The verifier checks the single veto, the corresponding acceptance in the
control, and equal elapsed time through 100k. Later choices can also change.

| Near 600k | Fixed clock | Scheduled clock |
|---|---:|---:|
| Time saved vs ordinary combined | 1.72–2.79% | 0.35–1.20% |
| Remaining slowdown vs static | 1.68–1.76% | 1.22–1.42% |

That first acceptance increased total time in all eight comparisons. Cap-only
also lost in seven. The effects need not add because the combined learner
alternates turns. The veto is a diagnostic specific to this trace family.
A general fix would need a separate test, for example retesting the incumbent
after a promising trial and checking the result on fresh inputs.

## P4 · Returning to an earlier region

One invocation executes bursts, pollute, then bursts again. A and B occupy
separate PC ranges in one continuous trace. We use deliberately different
initial settings so restoration is observable. The control discards A's
stored configuration when it returns. Both arms retain normal cache state.
We check the confirmed knob pair, not a full snapshot of speculative trials.

| Seed | Initial A | Saved A | Initial B | Saved B | A on return | Reset control | Restore vs reset at 1.2M |
|---|---|---|---|---|---|---|---:|
| 37 | 16/100 | 16/25 | 4/0 | 4/0 | 16/25 | 16/100 | −0.0355% |
| 53 | 16/100 | 8/25 | 4/0 | 8/0 | 8/25 | 16/100 | +0.0397% |

Both returned to A at retired count 800,015 including warmup. The final
comparison covers the entire measured sequence through 1,199,997 instructions.
It verifies that the simulator recalls the correct settings. There is no
consistent performance gain. Native multi-region tracing remains open.

## Reproduction

Install this directory under benchmarks/edp_matched/extended in the Kewei
checkout. From that directory use Python 3.11+ without optimization. The
offline check needs only the standard library and parent benchmark files.

~~~sh
python -B experiment.py verify
~~~

The check validates SHA-256 hashes, parses all 104 saved runs, checks clock
accounting and region entries, and regenerates the comparison tables in a
temporary directory. It does not run ChampSim. To rerun, use a fresh directory
outside any Git checkout with space for about 1.3 GB of uncompressed traces
plus the build. The pinned Git objects must be available.

Windows PowerShell with MSYS2 UCRT64 GCC/G++ 15.2, zlib, bzip2 and liblzma
on PATH, the project's fmt and nlohmann headers, and CLI11 2.4.2 headers

~~~powershell
python -B build.py "$env:TEMP/edp-build" --headers "$headers" --cli "$cli" --jobs 4
python -B experiment.py run "$env:TEMP/edp-build" "$env:TEMP/edp-runs" --jobs 4
~~~

Set $headers to the include directory containing fmt and nlohmann, and $cli
to the include directory containing CLI. Windows uses binary trace I/O and
the configured subset of modules. On Linux the following uses the parent
benchmark's dependency layout. The Linux build path is untested here.

~~~sh
python3 -B build.py /tmp/edp-build --headers "$DEPS" --jobs 4
export LD_LIBRARY_PATH="/tmp/edp-build/source/champsim/source-linux/vcpkg_installed/x64-linux/lib:$LD_LIBRARY_PATH"
python3 -B experiment.py run /tmp/edp-build /tmp/edp-runs --jobs 4
~~~

The archived runs used the base diagnostic build for the first 84 runs
and a rebuild with veto.patch for the final 20 controls. The packaged build
includes both patches and activates the veto only for the eight veto runs.
Run metadata uses the logical executable name prototype. Binary hashes are
in results/binaries.json. Recompilation can change executable hashes.

## Evidence guide

- results/retrain.csv and gather_transfer.csv cover the two recorded training profiles.
- results/training.csv and transfer.csv cover the two modeled workloads.
- results/ablation.csv, events.csv and veto.csv show timings and learner decisions.
- results/transitions.csv and regions.csv give the A → B → A entries and times.
- results/evidence.zip contains the 104 logs, command settings and region maps.
- results/traces.csv lists trace hashes. Recorded inputs come from the parent
  benchmark. The generator reproduces the other ten traces.
- The run count is 24 modeled training + 12 modeled transfer + 12 recorded
  training + 12 recorded transfer + 32 ablation + 8 veto + 4 region runs.
