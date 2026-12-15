"""Audit individual simulator logs and reproduce all timing tables without ChampSim."""
import argparse
import contextlib
import csv
import io
import itertools
import json
import math
from pathlib import Path
import re
import statistics
import tempfile
import zipfile

from sweep import ARMS, BASE, CLOCKS, GAPS, KINDS, REGIONS, SEEDS, case_id, exp, mapping, matrix
from grid import CAPS, FILLS, MODES, TARGETS, cases, region

LEAVE = re.compile(r"^\[leave\] id=(\d+) cap=(\d+) fill=(\d+)$", re.M)


def file_hash(path):
    return exp.sha(path)


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def pct(x, y):
    return round(100 * (x / y - 1), 7)


@contextlib.contextmanager
def unpack(path, names):
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        with zipfile.ZipFile(path) as z:
            expected = {f"logs/{name}.{s}" for name in names for s in ("map", "log", "json")}
            expected.add("manifest.json")
            check(len(z.namelist()) == len(expected) and set(z.namelist()) == expected, path)
            for name in expected:
                z.extract(name)
        yield json.loads(Path("manifest.json").read_text())


def check_run(name, trace, end, mode, regions, clock, reset=False):
    log = Path("logs", name)
    cmd, config = json.loads(log.with_suffix(".json").read_text())
    expected = dict(EDP_ENABLED="1", DUEL_KNOBS_L1D="1", DUEL_SCORE="misses",
                    DUEL_VERBOSE="1", NNL_DEGREE="1", NNL_DISTANCE="1",
                    EDP_MAX_REQUESTS_PER_TARGET="16", EDP_L1_FILL_THRESHOLD_PERCENT="50",
                    DUEL_LEARN="L1D" if mode in ("cap", "both") else "0",
                    EDP_LEARN_FILL=str(int(mode == "fill")),
                    EDP_LEARN_CAP_AND_FILL=str(int(mode == "both")))
    if reset:
        expected["EDP_BENCH_RESEED"] = "1"
    if clock == "dvfs":
        expected.update(exp.CLOCK_ENV)
    expected["EDP_REGION_MAP"] = config["EDP_REGION_MAP"]
    check(config["EDP_REGION_MAP"].replace(chr(92), "/") == f"logs/{name}.map", name)
    check(config == expected, "settings " + name)
    check(cmd == ["prototype", "--warmup-instructions", "2048", "--simulation-instructions",
                  str(end), trace], "command " + name)
    actual = [tuple(map(int, row.split())) for row in log.with_suffix(".map").read_text().splitlines()]
    check(actual == sorted(regions), "map " + name)


def verify_seed(folder, seed):
    names = [f"{case_id(*case)}-{clock}-{mode}"
             for case, clock, mode in itertools.product(matrix(seed), CLOCKS, ARMS)]
    rows, checkpoints = [], []
    with unpack(folder / f"seed-{seed}.zip", names) as meta:
        inputs = meta["inputs"]
        check(set(inputs) == {case_id(*c) for c in matrix(seed)}, seed)
        for case, clock in itertools.product(matrix(seed), CLOCKS):
            _, a, gap, kind = case
            tag = case_id(*case)
            item = inputs[tag]
            b = next(k for k in REGIONS if k != a)
            check((item["seed"], item["a"], item["gap_k"], item["kind"]) == case, tag)
            check((item["a1_sha256"] == item["a2_sha256"]) == (kind == "repeat"), tag)
            end = (gap + 400) * 1000
            points = [t for t in exp.LONG if t <= end]
            pair = [f"{tag}-{clock}-{arm}" for arm in ARMS]
            for i, name in enumerate(pair):
                check_run(name, tag + ".champsim", end, "both", mapping(a), clock, bool(i))
            info = dict(seed=seed, first=a, other=b, gap_k=gap, return_order=kind, clock=clock)
            for t, n, times, runs in exp.compare(pair, points, clock == "dvfs"):
                if t < (gap + 200) * 1000:
                    check(times[0] == times[1], ("divergence before return", tag, clock, t))
                current = dict(**info, target=t, retired=n, restore_ps=times[0],
                               reset_ps=times[1], change_pct=pct(*times))
                checkpoints.append(current)
            check(t == end, tag)
            saved = []
            for i, (_, entries, _, text, _) in enumerate(runs):
                ids = [r[1] for r in entries]
                check(len(ids) >= 3 and len(ids) % 2 and
                      ids == [REGIONS[a], REGIONS[b]] * (len(ids)//2) + [REGIONS[a]], (tag, ids))
                check(all(r[1] <= r[0] < r[1]+256 and r[3] == 1 for r in entries), tag)
                check([r[4:] for r in entries[:2]] == [(16, 100), (4, 0)], tag)
                for r in entries:
                    x = min((2048, 200000, (gap + 200) * 1000), key=lambda n: abs(r[2]-n))
                    check(abs(r[2]-x) <= 256, (tag, entries))
                check(abs(entries[0][2]-2048)<=256 and abs(entries[1][2]-200000)<=256 and
                      abs(entries[-1][2]-(gap+200)*1000)<=256, (tag, entries))
                leaves = [tuple(map(int, r)) for r in LEAVE.findall(text)]
                check([r[0] for r in leaves] == ids[:-1], tag)
                check(re.findall(r"^\[reseed\] id=(\d+)$", text, re.M) == list(map(str, ids[2:])) * i, tag)
                for j in range(2,len(ids)):
                    start = (16,100) if j%2 == 0 else (4,0)
                    check(entries[j][4:] == (start if i else leaves[j-2][1:]), (tag,j,entries,leaves))
                saved.append(leaves)
            check(saved[0][:2] == saved[1][:2], (tag, saved))
            check([r[:4] for r in runs[0][1]] == [r[:4] for r in runs[1][1]], tag)
            cap, fill = saved[0][0][1:]
            if len(entries)==3 and (cap, fill) == (16, 100):
                check(times[0] == times[1], tag)
            rows.append(dict(**current, saved_cap=cap, saved_fill=fill, switches=len(entries)-1,
                             return_at_including_warmup=entries[-1][2], trace_sha256=item["trace_sha256"]))
    return rows, checkpoints, meta


def policy_compare(group, aligned):
    """Whole-policy controls can affect state before the region starts."""
    runs = [exp.inspect(name, TARGETS) for name in group]
    check(len({(r[0]["trace"], r[0]["warmup_retired"]) for r in runs}) == 1, group)
    check(len({r[1][0][:2] for r in runs}) == 1, group)
    if aligned:
        check(len({r[1][0][:3] for r in runs}) == 1, ("entry mismatch", group))
    for t in TARGETS:
        common = set.intersection(*(set(r[2][t]) for r in runs))
        base = runs[0][2][t]
        stats = {"four_way": int(bool(common))}
        for mode, run in zip(MODES[1:], runs[1:]):
            points = run[2][t]
            available = common or base.keys() & points.keys()
            check(available, ("no matched endpoint", group, mode, t))
            n = max(available)
            stats[mode + "_retired"] = n
            stats[mode + "_static_ps"] = base[n]
            stats[mode + "_ps"] = points[n]
            stats[mode + "_pct"] = pct(points[n], base[n])
        yield t, stats, runs


def entry_controls(folder, names, meta):
    """Replace only cap learners. Require static/fill parity at the default."""
    with zipfile.ZipFile(folder / ("grid-" + meta["case"] + ".zip")) as z:
        manifest = json.loads(z.read("manifest.json"))
        check(manifest["trace_sha256"] == meta["trace_sha256"] and
              manifest["case"] == meta["case"] and manifest["entry_only"], manifest)
        keep = {n for n in names if n.endswith(("-both","-cap","-16-50-static","-16-50-fill"))}
        files = {f"logs/{n}.{s}" for n in keep for s in ("json","log","map")}
        check(len(z.namelist()) == len(files)+1 and set(z.namelist()) == files | {"manifest.json"}, manifest)
        for n in keep:
            path = Path("logs", n)
            for suffix in (".json", ".map"):
                p = path.with_suffix(suffix)
                check(z.read(p.as_posix()) == p.read_bytes(), n)
            log = path.with_suffix(".log")
            if n.endswith(("-static", "-fill")):
                original = exp.inspect(n, TARGETS)
                log.write_bytes(z.read(log.as_posix()))
                control = exp.inspect(n, TARGETS)
                check(original[1:3] == control[1:3], ("control drift", n))
                check(original[0]["time_ps"] == control[0]["time_ps"], n)
            else:
                log.write_bytes(z.read(log.as_posix()))
        return manifest["simulator"]


def verify_grid(folder, item, entry=None):
    case = item["case"]
    rows = []
    names = [f"{case}-{c}-{f}-{m}" for c, f, m in itertools.product(CAPS, FILLS, MODES)]
    with unpack(folder / f"grid-{case}.zip", names) as meta:
        check(meta["case"] == case and meta["trace_sha256"] == item["trace_sha256"], case)
        if entry:
            meta["control_hash"] = entry_controls(entry, names, meta)
        for c, f in itertools.product(CAPS, FILLS):
            group = [f"{case}-{c}-{f}-{m}" for m in MODES]
            for mode, name in zip(MODES, group):
                check_run(name, f"test-{case}.champsim", TARGETS[-1], mode,
                          [(*region(item), c, f)], "fixed")
            for t, measured, runs in policy_compare(group, entry):
                stats = dict(case=case, seed=int(item["seed"]), cap=c, fill=f, target=t, **measured)
                stats.update({m + "_entry": r[1][0][2] for m, r in zip(MODES, runs)})
                stats["both_fill_decisions"] = runs[-1][3].count("[edp fill]") if t == TARGETS[-1] else ""
                rows.append(stats)
            for mode, (result, entries, _, text, config) in zip(MODES, runs):
                check(len(entries) == 1, (case, entries))
                e = entries[0]
                check(e[:2] == (int(item["load_pc"], 16), int(item["region_id"], 16)), e)
                check(e[3:] == (int(mode in ("cap", "both")), c, f), (mode, e, c, f))
                check(result["warmup_retired"] == int(item["warmup_retired"]), case)
                if mode == "both":
                    turn = re.search(r"\[edp cap\+fill\] retired=(\d+) fill turn", text)
                    check(turn is not None, (case, mode, c, f))
                    if "[edp fill]" not in text:
                        check(int(turn[1]) + 100000 > result["warmup_retired"] + result["instructions"],
                              ("missing decision after full window", case, c, f))
                else:
                    check(("[edp fill]" in text) == (mode == "fill"), (case, mode, c, f))
                check(("[edp cap+fill]" in text) == (mode == "both"), (case, mode, c, f))
    return rows, meta


def summary(values):
    return dict(comparisons=len(values), faster=sum(v < 0 for v in values),
                equal=values.count(0), slower=sum(v > 0 for v in values),
                median_pct=round(statistics.median(values), 6),
                geometric_pct=round(100*math.expm1(statistics.mean(math.log1p(v/100) for v in values)), 6),
                min_pct=min(values), max_pct=max(values))


def save(out, name, rows, verify):
    data = io.StringIO()
    writer = csv.DictWriter(data, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    file = out / name
    if verify:
        check(file.read_text(encoding="utf-8") == data.getvalue(), name)
    else:
        file.write_text(data.getvalue(), encoding="utf-8", newline="")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path)
    parser.add_argument("tables", type=Path)
    parser.add_argument("--partial", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--entry", type=Path, help="Additional entry-only controls")
    args = parser.parse_args()
    check(__debug__, "Do not disable assertions")
    folder = args.raw.resolve()
    out = args.tables.resolve()
    out.mkdir(exist_ok=True, parents=True)
    region_rows, points, grid_rows, sources, manifests = [], [], [], [], []
    for seed in SEEDS:
        if args.partial and not (folder / f"seed-{seed}.zip").exists():
            continue
        rows, pts, meta = verify_seed(folder, seed)
        region_rows.extend(rows)
        points.extend(pts)
        sources.extend(meta["inputs"].values())
        manifests.append(meta)
        print("Verified return seed", seed, flush=True)
    for item in cases():
        if args.partial and not (folder / ("grid-" + item["case"] + ".zip")).exists():
            continue
        if args.entry and args.partial and not (args.entry / ("grid-" + item["case"] + ".zip")).exists():
            continue
        rows, meta = verify_grid(folder, item, args.entry.resolve() if args.entry else None)
        grid_rows.extend(rows)
        manifests.append(meta)
        print("Verified grid", item["case"], flush=True)
    check(len({m["simulator"] for m in manifests}) == 1, "inconsistent build or no runs")
    if not args.partial:
        check(len(region_rows) == 256 and len(grid_rows) == 600, "incomplete design")
    if region_rows:
        check(len({s["trace_sha256"] for s in sources}) == len(sources), "duplicate traces")
        check(len({m["generator"] for m in manifests if "generator" in m}) == 1, "generator")
        save(out, "region_pairs.csv", region_rows, args.verify)
        save(out, "region_checkpoints.csv", points, args.verify)
        save(out, "region_inputs.csv", sources, args.verify)
        groups = []
        for k in ("all", "switches", "first", "return_order", "clock", "gap_k", "seed"):
            for v in sorted({r.get(k, "all") for r in region_rows}):
                group = [r for r in region_rows if r.get(k, "all") == v]
                vals = [r["change_pct"] for r in group]
                groups.append(dict(group=k, value=v, **summary(vals)))
        save(out, "region_summary.csv", groups, args.verify)
        print(groups[0])
    if grid_rows:
        if args.entry:
            check(len({m["control_hash"] for m in manifests if "control_hash" in m}) == 1, "entry build")
        save(out, "grid.csv", grid_rows, args.verify)
        groups = []
        for t, mode in itertools.product(TARGETS, MODES[1:]):
            for case in ["all"] + sorted({r["case"] for r in grid_rows}):
                group = [r for r in grid_rows if r["target"] == t and case in ("all", r["case"])]
                vals = [r[mode + "_pct"] for r in group]
                groups.append(dict(case=case, target=t, mode=mode, **summary(vals)))
        save(out, "grid_summary.csv", groups, args.verify)
        print(groups[-len({r["case"] for r in grid_rows})-1])
    print(len(region_rows)*2 + len(grid_rows) + (len(grid_rows)//100*52 if args.entry else 0),
          "simulations in verified batches")


if __name__ == "__main__":
    main()
