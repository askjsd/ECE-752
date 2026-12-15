# Static prefetcher tuning (EDP + next-N-line): flow and benchmarks

**Goal.** Tune two hardware prefetchers offline, per program, and compile the result into the binary:
EDP (Entangling Data Prefetcher) in the 32 KiB L1D and next-N-line (NLN) in the 32 KiB L1I.

## Flow: program to result

```
C source --gcc -S--> assembly --hint_pass.py--> hinted assembly --gcc--> binary
   --DynamoRIO (drmemtrace, ROI only)--> to_champsim.py --> ChampSim trace (.champsim.xz)
   --ChampSim (L1I: NLN, L1D: EDP)--> cycles, misses
```

- **Hints** are no-op instructions (`nopl 0x5046xxxx(%rax)`) that the pass places:
  - before a load: its EDP setting
  - at a function's entry and before its returns: the NLN setting for that function's code
  - at the trace start: the program-wide settings
- The tracer turns hints into marker records. ChampSim reads each hint and drops the marker, so
  hints cost no simulated instructions.

## Static tuning, per program and per cache

1. **Profile.** Build without hints, trace, simulate with prefetching off. Up to 16 loads with the
   most L1D misses (each at least 1% of them) and up to 16 4 KiB code chunks with the most L1I misses
   (each at least 0.25%) become hint slots.
2. **CARBS** (Bayesian search) picks the program-wide setting. Every sample is rebuilt, retraced and
   simulated.
   - EDP: on/off, request cap (1-16), L1 fill threshold (0-100%)
   - NLN: degree (0-16), distance (1-8)
3. **Assign.** Each slot gets the sampled setting under which its own misses were lowest.
4. **Refine.** Greedy changes, kept only if the whole program gets faster.

Budget: 16 global + 8 refine builds (marathon 8 + 4). A cache with under 0.5 misses per 1000
instructions is not tuned.

## Benchmarks (88)

| Suite | # | What it stresses |
| --- | --- | --- |
| pfbench | 42 | One data-access pattern per kernel: streams, strides, gathers, pointer chasing, pollution, bursts |
| flagbench | 15 | Small compiled kernels: gemm, stencil, CRC, reductions |
| codewalk | 16 | L1I misses: 16 KiB-1 MiB of code walked in seq, jump, mixed and random order |
| marathon | 15 | Long phase-changing scenarios for online learners (first 20M instructions) |

**Compared configurations:** prefetching off; default (no tuning); static (each cache alone, both);
dynamic (online set-dueling learner); static + dynamic.

## Results (all 88 benchmarks)

Speedup over no prefetching (geometric mean):

| Suite | Default | Static | Dynamic | Static + dynamic |
| --- | --- | --- | --- | --- |
| pfbench (42) | +18.8% | +20.7% | +18.4% | +20.5% |
| flagbench (15) | +8.2% | +8.6% | +8.1% | +8.0% |
| codewalk (16) | +2.9% | +13.7% | +13.1% | +13.0% |
| marathon (15) | +30.2% | +32.1% | +32.3% | +28.6% |
| **all (88)** | **+15.7%** | **+19.1%** | **+17.8%** | **+18.2%** |

- **Head to head:** static is faster on 33 benchmarks, dynamic on 5, and 50 are ties (within 0.5%).
- **Instruction side:** on the 14 benchmarks that miss in the L1I, static NLN tuning gives +20.0%,
  against +6.6% at default; it cuts L1I misses from 73.6 to 25.6 per 1000 instructions.
- **Marathon:** the averages tie (+32.1% vs +32.3%) even though static wins 7 benchmarks and dynamic 2.
  These scenarios change phase, which suits an online learner: on `steady_stridealt`, dynamic gives
  +313% against static's +224%.
