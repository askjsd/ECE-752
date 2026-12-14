#!/usr/bin/env python3
"""Compare two EDP learners that restart on the same region-entry load."""

import argparse
from contextlib import chdir
import json
import lzma
from pathlib import Path
import os
import re
import shutil
import struct

from bench import materialize
from suite import CLOCK_ENV, check_clock, choose, compile_hints, compile_pf, many, marks, run, sha, sim, symbols, table

DEFAULT = (16, 50)
ARCHIVED = (("gather", "gather", 37, 8192), ("stream", "stream", 37, 16384),
            ("phase", "phase", 37, 8192))
EXTRA = (("gather-53", "gather", 53, 8192), ("gather-101", "gather", 101, 8192),
         ("gather-211-wide", "gather", 211, 16384))
REGION = re.compile(r"^\[region\] pc=(\d+) id=(\d+) retired=(\d+) learn=1 enabled=1 cap=(\d+) fill=(\d+)$", re.M)
BOUNDARY = re.compile(r"^\[boundary\] n=(\d+) retired=(\d+) cycles=(\d+) time_ps=(\d+)$", re.M)


def trace_extra(case, kernel, seed, lines):
    trace = Path(f"test-{case}.champsim")
    run(["bash", "trace.sh", "-S", "pfb_roi_begin", "-W", "7000000", "-t", "635000",
         "-o", trace, "--", "./test", kernel, "--perf=off", f"--seed={seed}",
         f"--a-lines={lines}", "--n=8192", "--reps=32", "--dist=0"],
        f"logs/{case}.trace")
    assert trace.stat().st_size == 635000 * 64, case


def audit_run(row, bounds, seed, scheduled):
    raw = Path(row["log"]).read_text()
    entry, = REGION.findall(raw)
    pc, region, retired, cap, fill = map(int, entry)
    warmup, = re.findall(r"^Warmup complete CPU 0 instructions: (\d+)", raw, re.M)
    assert (cap, fill) == seed
    assert bounds[0] == region <= pc < bounds[1]
    assert int(warmup) <= retired < int(warmup) + marks[0]
    assert f"region {region} hint enabled=1 max_requests={cap} l1_fill={fill}" in raw
    assert "mode learn:" in raw
    check_clock(raw, row, scheduled)
    trace = Path(row["trace"]).read_bytes()
    first = next(index + 1 for index in range(int(warmup), int(warmup) + marks[0])
                 if struct.unpack_from("<Q", trace, index * 64)[0] == pc
                 and any(struct.unpack_from("<4Q", trace, index * 64 + 32)))
    points = {target: {} for target in marks}
    for target, count, cycles, time in (map(int, m) for m in BOUNDARY.findall(raw)):
        assert target - 512 < count <= target and (250*cycles <= time <= 500*cycles if scheduled else time == 500*cycles)
        points[target][count] = time
    return (pc, region, retired, int(warmup), first), points


def pair(case, kernel, seed, lines, split, settings, scheduled):
    ranges = [tuple(map(int, line.split())) for line in Path(f"{split}.map").read_text().splitlines()]
    # Symbols and the extracted ELF section were checked by compile_hints or materialize.
    lo, size = symbols(split)[f"k_{kernel}"]
    region, = [row for row in ranges if row[:2] == (lo, lo + size)]
    hinted = region[2:]
    assert hinted == settings[kernel]
    trace_path = Path(f"test-{case}.champsim")
    trace_hash = sha(trace_path)
    assert trace_hash != sha(f"train-{kernel}.champsim"), case
    results = []
    commands = []
    for arm, knobs in (("default-restart", DEFAULT), ("hinted-restart", hinted)):
        region_map = Path(f"{case}-{arm}.map")
        region_map.write_text(f"{lo} {lo + size} {knobs[0]} {knobs[1]}\n")
        row = sim(kernel, arm, marks[-1], binary="prototype", case=case, region_map=region_map, scheduled=scheduled)
        assert row["trace"] == str(trace_path)
        argv, env = json.loads(Path(row["log"]).with_suffix(".json").read_text())
        assert env.pop("EDP_REGION_MAP") == str(region_map)
        assert env["DUEL_LEARN"] == "L1D" and env["EDP_LEARN_CAP_AND_FILL"] == "1"
        assert {k: v for k, v in env.items() if k.startswith("CHAMPSIM_")} == (CLOCK_ENV if scheduled else {})
        commands.append((argv, env))
        results.append(audit_run(row, region[:2], knobs, scheduled))
    assert commands[0] == commands[1], case
    default_entry, default_points = results[0]
    hinted_entry, hinted_points = results[1]
    assert default_entry == hinted_entry and trace_hash == sha(trace_path), case
    pc, region_id, entry_retired, warmup, trace_load = default_entry

    matched = []
    for target in marks:
        count = max(default_points[target].keys() & hinted_points[target].keys())
        default_time = default_points[target][count]
        hinted_time = hinted_points[target][count]
        if hinted == DEFAULT:
            assert default_points[target] == hinted_points[target], case
        matched.append(dict(case=case, target=target, matched_retired=count,
                            default_ps=default_time, hinted_ps=hinted_time,
                            hinted_vs_default_pct=round(100 * (hinted_time / default_time - 1), 5)))
    return dict(case=case, kernel=kernel, seed=seed, data_lines=lines, trace_sha256=trace_hash,
                hint_cap=hinted[0], hint_fill=hinted[1], load_pc=hex(pc), region_id=hex(region_id),
                entry_retired=entry_retired, warmup_retired=warmup, trace_load_1based=trace_load), matched


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--extra", action="store_true", help="generate three additional held-out gather traces")
    parser.add_argument("--traces", type=Path, help="reuse extra traces generated by an earlier --extra run")
    parser.add_argument("--dvfs", action="store_true", help="use the same two clock transitions in both arms")
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable Python assertions")
    if args.traces and not args.extra:
        parser.error("--traces requires --extra")
    build, out = args.build.resolve(), args.out.resolve()
    trace_source = args.traces.resolve() if args.traces else None
    if args.dvfs and (build / "clock-revision.txt").read_text().strip() != "e222c2514b8cc5bb1c51376fe4b5770b4f738f61":
        parser.error("rebuild with the pinned clock fix")
    out.mkdir()
    with chdir(out):
        Path("logs").mkdir()
        shutil.copy2(build / "prototype", "prototype")
        Path("binaries.sha256").write_text(f"{sha('prototype')}  prototype\n")
        materialize()
        settings = {name: tuple(knobs) for name, knobs in choose().items()}
        cases = [(*case, "test", settings) for case in ARCHIVED]
        if args.extra:
            for name in ("test.map", "test.nm"):
                shutil.copy2(name, f"archived-{name}")
            cases = [(*case, "archived-test", settings) for case in ARCHIVED]
            # Supplied traces must use the archived executable's addresses.
            # Only newly generated traces should use the local toolchain's symbols.
            if not trace_source:
                os.environ["TRACER"] = str(build / "source/champsim/dynamorio/dr_trace")
                shutil.copytree(build / "source/benchmarks/pfbench", "benchmarks/pfbench")
                compile_pf()
                compile_hints()
            assert settings["gather"] != DEFAULT
            if trace_source:
                import csv
                with (Path(__file__).resolve().parent / "restart-results/entries.csv").open() as f:
                    expected = {r["case"]: r["trace_sha256"] for r in csv.DictReader(f)}
                for case, *_ in EXTRA:
                    trace = f"test-{case}.champsim"
                    if (trace_source / trace).is_file():
                        shutil.copy2(trace_source / trace, trace)
                    else:
                        with lzma.open(trace_source / f"{trace}.xz") as source, open(trace, "wb") as target:
                            shutil.copyfileobj(source, target)
                    assert Path(trace).stat().st_size == 635000 * 64 and sha(trace) == expected[case], case
            else:
                many(trace_extra, EXTRA, 3)
            cases += [(*case, "test", settings) for case in EXTRA]
        pairs = many(pair, [(*case, args.dvfs) for case in cases], 4)
        assert len({entry["trace_sha256"] for entry, _ in pairs}) == len(pairs)
        table("entries.csv", [entry for entry, _ in pairs])
        table("matched.csv", [row for _, rows in pairs for row in rows])
        print(f"PASS {len(pairs)} same-entry restart pairs and {len(pairs) * len(marks)} exact-retirement comparisons")


if __name__ == "__main__":
    main()
