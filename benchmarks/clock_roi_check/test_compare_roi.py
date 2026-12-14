import unittest

from compare_roi import compare, compare_clock, parse


def sample(*, cycles=10, time=5000, buckets="500=5000", instructions=20, warm=4, sim=20, trace="t.gz"):
    return f"""Warmup Instructions: {warm}
Simulation Instructions: {sim}
CPU 0 DVFS transitions: 0 time_at_period_ps: 900=9999
Warmup complete CPU 0 instructions: 4 cycles: 9 cumulative IPC: 0.444
Simulation finished CPU 0 instructions: {instructions} cycles: {cycles} cumulative IPC: 2
CPU 0 DVFS transitions: 0 time_at_period_ps: {buckets}
Simulation complete CPU 0 instructions: {instructions} cycles: {cycles} cumulative IPC: 2
=== Simulation ===
CPU 0 runs {trace}

Region of Interest Statistics

CPU 0 cumulative IPC: 2 instructions: {instructions} cycles: {cycles} time_ps: {time}
"""


class BenchmarkChecks(unittest.TestCase):
    def test_cycle_ranking_can_reverse(self):
        fixed = parse(sample())
        boosted = parse(sample(cycles=12, time=3500, buckets="250=2500 500=1000"))
        result = compare(fixed, boosted)
        self.assertLess(boosted["ipc"], fixed["ipc"])
        self.assertAlmostEqual(result["equal_work_elapsed_speedup"], 10 / 7)

    def test_mismatched_buckets(self):
        with self.assertRaisesRegex(ValueError, "do not sum"):
            parse(sample(time=6000))

    def test_ignores_warmup_time(self):
        self.assertEqual(parse(sample())["time_ps"], 5000)

    def test_missing_simulated_time(self):
        with self.assertRaisesRegex(ValueError, "time_ps missing"):
            parse(sample().replace(" time_ps: 5000", ""))

    def test_different_trace_requires_override(self):
        other = parse(sample(trace="alt.gz"))
        with self.assertRaisesRegex(ValueError, "different logged trace"):
            compare(parse(sample()), other)
        self.assertIsNone(compare(parse(sample()), other, True)["equal_work_elapsed_speedup"])

    def test_different_retirement_reports_throughput_only(self):
        self.assertIsNone(compare(parse(sample()), parse(sample(instructions=21)))["equal_work_elapsed_speedup"])

    def test_rejects_mismatched_warmup(self):
        with self.assertRaisesRegex(ValueError, "mismatched warmup"):
            compare(parse(sample()), parse(sample(warm=5)))

    def test_rejects_truncated_roi(self):
        with self.assertRaisesRegex(ValueError, "incomplete ROI"):
            parse(sample(instructions=19))

    def test_clock_gate_requires_a_switch(self):
        fixed = parse(sample(), include_clock=True)
        requested_only = parse(sample(time=3500, buckets="250=2500 500=1000"), include_clock=True)
        with self.assertRaisesRegex(ValueError, "must switch"):
            compare_clock(fixed, requested_only)
        switched = sample(time=3500, buckets="250=2500 500=1000").replace(
            "transitions: 0 time_at_period_ps: 250", "transitions: 1 time_at_period_ps: 250")
        result = compare_clock(fixed, parse(switched, include_clock=True))
        self.assertAlmostEqual(result["elapsed_time_reduction_pct"], 30)

    def test_clock_gate_rejects_different_actual_retirement(self):
        fixed = parse(sample(), include_clock=True)
        with self.assertRaisesRegex(ValueError, "different actual ROI"):
            compare_clock(fixed, parse(sample(instructions=21), include_clock=True))


if __name__ == "__main__":
    unittest.main()
