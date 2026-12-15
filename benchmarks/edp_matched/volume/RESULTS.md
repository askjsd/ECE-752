# EDP benchmark results

All 1,424 runs passed the log checks. We used 912 runs for the recorded inputs and 512 runs for modeled region revisits. Count each run once, even when it contributed multiple checkpoints. Negative numbers mean shorter simulated time. Every percentage in the last column is the geometric mean of the ratios minus one.

## What happens when hardware changes a starting setting?

The comparison below uses the same initial settings and input for each learner and its fixed control. Cap learning begins at the first mapped load. The six recorded inputs include four gather inputs, so the pooled numbers give gather more weight. These comparisons describe a grid of starting settings. They do not measure the value of a compiler's ability to choose those settings.

| Learner near 200k | Pairs | Faster | Tied | Slower | Time change |
|---|---:|---:|---:|---:|---:|
| cap | 150 | 61 | 5 | 84 | -0.670% |
| fill | 150 | 62 | 1 | 87 | +0.409% |
| both | 150 | 66 | 6 | 78 | +0.226% |

Three of the 600 grid checkpoints lacked an endpoint shared by all four policies. Each mode still matched its own fixed baseline at the same retired instruction count. With cap learning allowed during warm-up, 62 of 150 combined cases ran faster, six tied and 82 ran slower at the final checkpoint.

## Do saved settings help on a return to the same region?

| Region transitions | Pairs | Faster | Tied | Slower | Time change |
|---|---:|---:|---:|---:|---:|
| All | 256 | 86 | 100 | 70 | -0.006% |
| 2 switches | 252 | 86 | 97 | 69 | -0.006% |
| 6 switches | 4 | 0 | 3 | 1 | +0.006% |

All restoration runs recovered the settings saved on departure. Exactly two switches isolate a single return. Extra switches near boundaries can reset both regions, so use the two-switch subset for that question. Timings include the whole sequence. The settings table has no modeled eviction or access cost.

## Files

The six unprefixed CSVs are the aligned tables. The two whole_ CSVs use the original warm-up behavior. For an offline report, place the unprefixed CSVs under aligned and the two whole_ CSVs under whole without that prefix. Run report.py as shown in README.md. The two verification commands in README.md also rebuild those directories from the raw log archives.

The retrospective splits in heldout-summary.jsonl reuse prior simulation results. Across all two-input training splits, choosing a fixed setting on training data gave -1.07% geometric mean held-out IPC on 58 Pfbench traces and +11.31% on 16 instruction traces relative to defaults. Here positive IPC change means faster. The splits share inputs and are not independent trials.
