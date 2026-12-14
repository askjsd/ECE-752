# How much time did the learner have to adapt?

The 58 Pfbench cap-and-fill runs in the hardware-only sweep include **27 runs
without a completed fill decision**. Six never reached the fill turn and 21
started one without finishing. Of the 31 runs with a decision, 17 accepted
at least one change. A rejected trial can still affect IPC.

In 21 of 58 runs the entire measured region is shorter than the 100,000
instructions needed for two fill windows, even before counting time spent
dueling the request cap. Those 21 need not be the same runs as the 21 that
started a trial without finishing. This identifies a limit on what the sweep
can demonstrate about fill adaptation. It does not establish what would
happen on longer traces.

## Reproduce from the repository root

~~~sh
python -B benchmarks/edp_matched/extended/verify_hardware.py
~~~

Pass an optional output directory to write the per-trace tables. Python
reads the existing [hardware sweep](https://github.com/askjsd/ECE-752/tree/69fa9105c9f6dc3967b77556628adedb98a683ba/champsim/learning_module/hardware-only-prefetcher-tuning-results)
using git show and git cat-file. The pinned main commit must be present.
No simulator build is required. This is a reanalysis of the team's hardware
sweep, separate from the extended regional hint experiments.

- [Fill timing and decisions](fill-decisions.csv) subtracts actual warmup
  retirement from the event counter. A blank first event means none was logged.
- [Instruction prefetcher](icache-ratios.csv) uses 16 codewalk cases and 20 enabled
  fixed pairs per case, including the default. Online NNL learns both knobs.
- [Data prefetcher](pfbench-ratios.csv) uses 58 cases and 25 enabled fixed pairs
  per case, including the default. Online EDP learns cap and fill.
- Each entry uses IPC from instructions divided by cycles. We compare against
  both prefetchers at their defaults. We take the geometric mean of the ratios.
  The best fixed setting is chosen per trace with hindsight.

| Cohort | Online IPC vs defaults | Best enabled fixed vs defaults |
|---|---:|---:|
| NNL across 16 codewalk cases | +8.51% | +13.33% |
| EDP across 58 Pfbench cases | −0.10% | +0.82% |

These are calculated from results.csv at the stated revision. The separate
NNL table in the learning module README reports +8.2% and +13.2%. Its per-case
values differ from the CSV. For example, the best enabled fixed setting on
c_seq_1024 improves IPC by about 64% in the CSV and 60% in that table. Keep
each comparison tied to its own source.

## Both prefetchers learning

| Mixed trace | Both learners vs defaults | Both vs NNL learning with EDP at default |
|---|---:|---:|
| Data-heavy | +18.12% | +0.28% |
| Balanced | +27.96% | −1.98% |

On the data-heavy trace both learners reach 1.619× the IPC of both prefetchers
disabled. NNL learning alone with EDP at default reaches 1.615×. The normalized
table is specific to this one mix. It measures hardware learners without a
compiler hint. It cannot establish that initializing a learner from a profile
improves its performance.
