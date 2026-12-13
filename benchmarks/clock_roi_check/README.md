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

The FP demo built and ran natively in the isolated cloud workspace. The pinned
source and commands were checked, and the comparison helper passed its fixture
tests and reproduced a tie in two repository logs with no clock transitions.
The new simulated pair was **not run successfully**: the cloud simulator build
did not complete, and there was no converted trace available. The older tie is
not evidence of DVFS benefit. This handoff does not modify the simulator or its defaults.
