# ECE 752: matched clock smoke test

This standalone benchmark check does not change the simulator. It requires an existing checkout at
`9859a66a0f9d575bc18f74149ff25d7c43e698ba`, a Linux ChampSim binary built from that
snapshot with the DVFS timing changes, DynamoRIO, Python with Capstone, and a C
compiler. You can use an existing team binary if you know which config built it.
The scripts can live on a different branch; pass a separate checkout at the pinned simulator revision.
For the team knobbed build, the repository provides `champsim/setup_linux.sh` and
`champsim/build_knobbed.sh linux`; choose build directories outside the checkout
with `CHAMPSIM_BUILD`, `CHAMPSIM_DEPS`, and `KNOBBED_BUILD`.

Set `DR` to the extracted DynamoRIO directory and optionally `PY` to your Python.
Run `bash run_clock_pair.sh /path/to/checkout /path/to/champsim /path/to/new-results`.
To replay the recorded trace, set `CLOCK_TRACE="$PWD/results/hinted.champsim.xz"`
from this directory. Trace replay needs neither DynamoRIO nor Capstone.
The script requires a new output directory outside the checkout. It keeps the
same binary, same trace, warmup and instruction counts, and transition penalty.
It changes only the clock-period table: fixed 500 ps versus 250 ps when the
demo requests level 3. The periods are simulator settings, not measured hardware.

Check the Simulation phase before interpreting numbers:
- Fixed: zero actual transitions and only the 500 ps bucket.
- Clock-enabled: actual transitions and positive time in the 250 ps bucket.
- Same completed ROI work. If the conditions do not hold, this is not a valid
  clock smoke test. Check hint decoding and the measured window.
- Compare simulated ROI time (`time_ps`), not host wall time, raw cycles, or IPC.
  The checker flags unequal retired counts and withholds equal-work speedup.

## Completed clock pair

| Clock | ROI retired | Cycles | Transitions | Simulated elapsed time |
|---|---:|---:|---:|---:|
| Fixed 500 ps | 1,000,002 | 1,046,243 | 0 | 523.1215 µs |
| Variable 500 → 250 ps | 1,000,002 | 1,069,344 | 1 | 473.3485 µs |

Both runs replayed the same 1.4 million-record trace on the pinned Linux knobbed
build. Both retired 100,001 warm-up instructions. The variable run spent
412.0250 µs at 500 ps and 61.3235 µs at 250 ps. Simulated elapsed time fell
9.51% despite the extra cycles, with the 2 µs transition penalty enabled.
The ROI ended during the first boost and therefore covers only the transition
into 250 ps. These timings apply to this trace and simulated clock table.

[Comparison](results/comparison.json) · [Fixed log](results/off.log) ·
[Variable log](results/on.log) · [Trace checksum](results/SHA256SUMS)

The saved logs and JSON use the trace basename in place of the original host-specific path. Run `python -B compare_roi.py --require-clock-switch results/off.log results/on.log` to recheck the pair. This knobbed simulator run predates the clock stall fix. The [scheduled EDP runs](../edp_matched/README.md#controlled-clock-transitions) use that fix and different workloads.
