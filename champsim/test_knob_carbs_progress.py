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
            simulator = Simulator(binary, trace, 100, 1000, root / "cache.json")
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


if __name__ == "__main__":
    unittest.main()
