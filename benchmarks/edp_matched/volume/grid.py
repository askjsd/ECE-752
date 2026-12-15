"""Measure early EDP sensitivity to its starting pair on six recorded traces."""
import argparse
import concurrent.futures
import contextlib
import itertools
import json
import lzma
import os
from pathlib import Path
import tempfile
import time
import zipfile

from sweep import BASE, exp

CAPS = (1, 2, 4, 8, 16)
FILLS = (0, 25, 50, 75, 100)
MODES = ("static", "cap", "fill", "both")
TARGETS = (25000, 50000, 100000, 200000)


def cases():
    return exp.read_table(BASE / "restart-results" / "entries.csv")


def region(item):
    lo = int(item["region_id"], 16)
    pair, = [tuple(map(int, r.split()[:2]))
             for r in (BASE / "results/test.map").read_text().splitlines()
             if int(r.split()[0]) == lo]
    return pair


def trace_for(item):
    path = Path("test-" + item["case"] + ".champsim")
    archive = path.name + ".xz"
    if (BASE / "inputs" / archive).exists():
        data = (BASE / "inputs" / archive).read_bytes()
    else:
        with zipfile.ZipFile(BASE / "restart-results/evidence.zip") as z:
            data = z.read("extra-traces/" + archive)
    path.write_bytes(lzma.decompress(data))
    assert exp.sha(path) == item["trace_sha256"]
    return path.name


def trial(row):
    item, cap, fill, mode = row
    name = f"{item['case']}-{cap}-{fill}-{mode}"
    trace = "test-" + item["case"] + ".champsim"
    exp.simulate(name, trace, TARGETS[-1], mode,
                 [(*region(item), cap, fill)], exp.DEFAULT, False)


def run(item, out, jobs):
    target = out / ("grid-" + item["case"] + ".zip")
    if target.exists():
        raise FileExistsError(target)
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        Path("logs").mkdir()
        trace = trace_for(item)
        with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
            list(pool.map(trial, itertools.product([item], CAPS, FILLS, MODES)))
        with zipfile.ZipFile(target.with_suffix(".tmp"), "w", zipfile.ZIP_DEFLATED,
                             compresslevel=2) as z:
            z.writestr("manifest.json", json.dumps(dict(
                simulator=exp.sha(exp.SIM), trace_sha256=exp.sha(trace), case=item["case"]
            ), sort_keys=True, indent=2))
            for path in sorted(Path("logs").iterdir()):
                z.write(path)
        target.with_suffix(".tmp").rename(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binaries", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--only", nargs="+")
    args = parser.parse_args()
    assert __debug__
    ext = ".exe" if os.name == "nt" else ""
    exp.SIM = (args.binaries / ("prototype" + ext)).resolve()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    for item in cases():
        if args.only and item["case"] not in args.only:
            continue
        run(item, out, args.jobs)
        print("Archived", item["case"], round(time.monotonic() - start, 2), flush=True)
