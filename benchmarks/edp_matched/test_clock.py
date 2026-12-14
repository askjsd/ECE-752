"""Validation controls for the scheduled clock mode, without a simulator."""
import unittest

from suite import check_clock


class ClockTest(unittest.TestCase):
    def check(self, line, scheduled=True):
        return check_clock('Warmup complete CPU 0\nCPU 0 DVFS transitions: ' +
                           line + '\n=== Simulation ===',
                           {'time_ps': 1500, 'cycles': 4 if scheduled else 3}, scheduled)

    def test_two_periods(self):
        self.assertEqual(self.check('2 time_at_period_ps: 500=1000 250=500'), 2)

    def test_fixed(self):
        self.assertEqual(self.check('0 time_at_period_ps: 500=1500', False), 0)

    def test_reject_invalid_clock_runs(self):
        for summary in ('0 time_at_period_ps: 500=1500',
                        '1 time_at_period_ps: 250=500 500=1000',
                        '2 time_at_period_ps: 250=500 500=500',
                        '2 time_at_period_ps: 250=0 500=1500',
                        '2 time_at_period_ps: 250=250 250=500 500=1000',
                        '2 time_at_period_ps: 400=500 500=1000'):
            with self.subTest(summary=summary), self.assertRaises(ValueError):
                self.check(summary)


if __name__ == '__main__':
    unittest.main()
