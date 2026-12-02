import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from knob_carbs import Simulator


class SimulatorProgressTests(unittest.TestCase):
    def test_reports_started_and_completed_simulations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "champsim_knobbed.exe"
            trace = root / "sample.champsimtrace"
            binary.touch()
            trace.touch()
            simulator = Simulator(
                binary, trace, 100, 1000, root / "cache.json"
            )
            completed = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=(
                    "CPU 0 cumulative IPC: 1.0 instructions: 1000 cycles: 900\n"
                ),
                stderr="",
            )
            output = StringIO()

            with patch(
                "knob_carbs.subprocess.run", return_value=completed
            ), redirect_stdout(output):
                cycles = simulator.run("source=off", "off")

            self.assertEqual(cycles, 900.0)
            self.assertIn("starting simulation 1", output.getvalue())
            self.assertIn("simulation 1 complete", output.getvalue())
            self.assertIn("900 cycles", output.getvalue())

    def test_deadlocking_candidate_is_reported_and_cached_as_invalid(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "champsim_knobbed.exe"
            trace = root / "sample.champsimtrace"
            binary.touch()
            trace.touch()
            simulator = Simulator(
                binary, trace, 100, 1000, root / "cache.json"
            )
            crashed = subprocess.CompletedProcess(
                args=[],
                returncode=0xC0000409,
                stdout="cpu0_L1D_MSHR empty\nDRAM Channel 0\n",
                stderr="",
            )
            output = StringIO()

            with patch(
                "knob_carbs.subprocess.run", return_value=crashed
            ) as run, redirect_stdout(output):
                self.assertIsNone(simulator.run("source=markov", "2532"))
                self.assertIsNone(simulator.run("source=markov", "2532"))

            self.assertEqual(run.call_count, 1)
            self.assertIn("deadlock detector", output.getvalue())
            self.assertIn("candidate 2532 marked invalid", output.getvalue())

    def test_deadlocking_baseline_still_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "champsim_knobbed.exe"
            trace = root / "sample.champsimtrace"
            binary.touch()
            trace.touch()
            simulator = Simulator(
                binary, trace, 100, 1000, root / "cache.json"
            )
            crashed = subprocess.CompletedProcess(
                args=[],
                returncode=0xC0000409,
                stdout="cpu0_L1D_MSHR empty\nDRAM Channel 0\n",
                stderr="",
            )

            with patch("knob_carbs.subprocess.run", return_value=crashed):
                with self.assertRaisesRegex(RuntimeError, "ChampSim exited"):
                    simulator.run("source=off", "off")


if __name__ == "__main__":
    unittest.main()
