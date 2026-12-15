# EDP starting settings and region revisits

This extension uses the simulator and fixed traces from [the matched-restart experiments](../extended/README.md). It examines when learning helps across starting settings and what happens when a load returns to an earlier region. The simulated hardware in the main project is unchanged.

## Protocol

* Replay six recorded Pfbench traces at 2 GHz under all 25 combinations of cap 1, 2, 4, 8, 16 and L1 fill threshold 0, 25, 50, 75, 100 percent. Hold both settings fixed or learn cap, fill, or both. The four checkpoints at 25k, 50k, 100k and 200k instructions share a run. Four inputs are gather, one is stream and one is phase. Treat these as correlated tests.
* The base build permits cap learning before it enters the region. On Stream the first mapped load appears at 2,066 retired instructions instead of 2,057. The entry build delays cap learning until that load. It runs both cap-learning modes again, plus static and fill-only parity checks at 16/50 on each input. The aligned analysis shares the original static and fill-only measurements. This gives 600 initial runs, 300 controls and 12 parity checks.
* Model A, B, then A again, using captured Pfbench load offsets in a synthetic five-instruction loop. A runs for 200k instructions, B runs for 100k, 200k, 500k or 800k, then A returns for roughly 200k. Reverse the roles of bursts and pollute, repeat A or regenerate its accesses with seed + 10000, and test eight seeds at a fixed clock and with scheduled DVFS. Compare restoring settings with resetting them on every revisit. Both retain cache contents. This gives 256 pairs, or 512 runs. The region map has no modeled capacity or access cost.
* Compare elapsed ps at the latest shared retirement count within 511 instructions of each target. Negative percentage changes mean faster. If all four grid modes lack a common count, match each learner separately with its static baseline and set four_way to zero. Report full-sequence time for the region study. Filter switches to 2 for exactly one visit to B and one return to A. Out-of-order loads can cause additional switches near a boundary.

## Repeat on Windows

Use Python 3.11 or newer and the MinGW and header dependencies described in the parent build instructions. Use a fresh work directory outside the checkout and resolve the paths below before running. Set EDP_BASE to the absolute path to benchmarks/edp_matched in the repository. Use header-only CLI11 v2.4.2 and the same compiler for both builds.

~~~powershell
$vol = Join-Path $env:EDP_BASE 'volume'
python -B "$env:EDP_BASE/extended/build.py" bin --headers "$headers" --cli "$cli" --jobs 4
python -B "$vol/entry_build.py" bin
python -B "$vol/resume.py" 6
python -B "$vol/resume.py" 2 --entry
python -B "$vol/verify.py" raw whole
python -B "$vol/verify.py" raw aligned --entry entry
python -B "$vol/report.py" aligned ECE-752-Benchmark-Explorer.html
~~~

Resume from the same directory after an interruption, with unchanged inputs and binaries. Use one process per database. A completed ZIP contains command settings, mapping files, simulator logs and a manifest. The verifier also works without running ChampSim when the raw and entry directories are present. Add --verify to compare regenerated tables to existing ones. Use --partial only for diagnostics.

## Separate retrospective check

Run node transfer.cjs from inside a checkout containing commit 69fa9105, redirecting stdout to a CSV and stderr to a JSON lines file. This reuses earlier hardware-only measurements to test fixed setting selection on held-out inputs. The split counts do not represent new simulator runs. Here positive IPC change means faster.
