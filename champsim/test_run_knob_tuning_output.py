import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from run_knob_tuning_windows import run_tuner_with_live_output


class TunerOutputTests(unittest.TestCase):
    def test_streams_child_output_to_console_and_log(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "tuner.log"
            console = StringIO()
            with redirect_stdout(console):
                result = run_tuner_with_live_output(
                    [
                        sys.executable,
                        "-u",
                        "-c",
                        "print('simulation started'); print('simulation complete')",
                    ],
                    os.environ.copy(),
                    log,
                    "sample",
                )

            self.assertEqual(result, 0)
            self.assertIn("[sample] simulation started", console.getvalue())
            self.assertIn("[sample] simulation complete", console.getvalue())
            log_text = log.read_text(encoding="utf-8")
            self.assertIn("simulation started", log_text)
            self.assertIn("simulation complete", log_text)


if __name__ == "__main__":
    unittest.main()
