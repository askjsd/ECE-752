#!/usr/bin/env python3
r"""Run the final report on native Windows: build the simulator, then the same pipeline as Linux.

Stages:
  1. preflight  python + numpy + matplotlib, clang, make, ChampSim's vcpkg DLLs
                (champsim\run_knob_tuning_windows.py's checks; no xz tool needed)
  2. build      champsim\source-windows + champsim\modules with champsim_config_duel.json
                (next-N-line in L1I, EDP in L1D, set dueling, per-instruction hints), in a
                folder WITHOUT spaces (ChampSim's Makefile breaks on spaces)
  3. run        run_report.py --mode fixed: static tuning + every configuration on every trace.
                Static hints are given to the simulator from a file, on the existing traces:
                compiling hints into the programs (the Linux default, --mode compiled) needs gcc
                and DynamoRIO to rebuild and retrace every CARBS sample.
  4. summarize  summarize.py: tables in final_report\results, plots in final_report\plots

The traces are not in git: copy benchmarks\traces and benchmarks\pfbench\traces from a machine
that has them (see benchmarks\README.md) before running.

The clock (DVFS) analysis, run_clock.py, runs on Linux only: it compiles kernels with gcc, traces
them with DynamoRIO, and needs the clock-scaling changes that only champsim\source-linux has.
Copy its results folder (final_report\results\clock) over and summarize.py includes it.

Examples (PowerShell, from the repo root):
  python champsim\final_report\run_report_windows.py
  python champsim\final_report\run_report_windows.py --jobs 8 --only codewalk,pfbench
  python champsim\final_report\run_report_windows.py --summarize-only
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHAMPSIM = HERE.parent
sys.path.insert(0, str(CHAMPSIM))
import run_knob_tuning_windows as win  # noqa: E402  (preflight + native build)

CONFIG = CHAMPSIM / "champsim_config_duel.json"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build-dir", default=r"C:\champsim-final" if os.name == "nt" else str(Path.home() / "champsim-final-win"),
                    help="where to build (no spaces)")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--binary", help="use this simulator instead of building one")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 4) - 1))
    ap.add_argument("--only", default="", help="comma-separated suites: pfbench,flagbench,codewalk,marathon")
    ap.add_argument("--summarize-only", action="store_true")
    a = ap.parse_args()
    if " " in a.build_dir:
        sys.exit(f"--build-dir must not contain spaces: {a.build_dir}")

    if not a.summarize_only:
        try:
            import matplotlib  # noqa: F401
        except ImportError:
            sys.exit("matplotlib is missing. Run: python -m pip install numpy matplotlib")
        if a.binary:
            exe = Path(a.binary).resolve()
            dlls = win.SOURCE_WINDOWS / "vcpkg_installed" / "x64-windows" / "bin"
            os.environ["PATH"] = os.pathsep.join([str(dlls), os.environ.get("PATH", "")])
        else:
            win.preflight()
            exe = win.build(Path(a.build_dir), a.rebuild, config_path=CONFIG)
        print(f"Simulator: {exe}", flush=True)
        env = dict(os.environ, FINAL_BINARY=str(exe))
        cmd = [sys.executable, str(HERE / "run_report.py"), "--mode", "fixed", "--jobs", str(a.jobs)]
        if a.only:
            cmd += ["--only", a.only]
        r = subprocess.run(cmd, env=env)
        if r.returncode:
            sys.exit(r.returncode)
    subprocess.run([sys.executable, str(HERE / "summarize.py")], check=True)
    print(f"Tables: {HERE / 'results'}\nPlots:  {HERE / 'plots'}")


if __name__ == "__main__":
    main()
