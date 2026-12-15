"""Run paired EDP return experiments. Outputs live outside the repository."""
import argparse
import concurrent.futures
import hashlib
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import zipfile

BASE = Path(os.environ.get("EDP_BASE", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(BASE / "extended"))
import experiment as exp

SEEDS = (71, 89, 107, 131, 151, 179, 197, 227)
GAPS = (100, 200, 500, 800)
REGIONS = {"bursts": 0x410000, "pollute": 0x420000}
ARMS = ("restore", "reseed")
CLOCKS = ("fixed", "dvfs")
KINDS = ("repeat", "fresh")
K = 64000  # 1000 synthetic instructions, 64 bytes each


def matrix(seed):
    return itertools.product([seed], REGIONS, GAPS, KINDS)


def case_id(seed, a, gap, kind):
    return f"{seed}-{a}-{gap}-{kind}"


def mapping(a):
    return [(lo, lo + 256, *( (16, 100) if key == a else (4, 0) ))
            for key, lo in REGIONS.items()]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def capture(gen, key, seed, length):
    raw = Path(f"{key}-{seed}.raw")
    subprocess.run([gen, key, str(seed), raw], check=True)
    with raw.open("rb") as f:
        data = f.read(length * K)
    assert len(data) == length * K
    raw.unlink()
    return data


def work(args):
    case, records, out = args
    seed, a, gap, kind = case
    name = case_id(*case)
    b = next(key for key in REGIONS if key != a)
    ret = records[a, kind]
    start = records[a, "repeat"]
    middle = records[b, "repeat"][:gap * K]
    assert (start[:200 * K] == ret[:200 * K]) == (kind == "repeat")
    file = Path(name + ".champsim")
    with file.open("wb") as f:
        f.write(start[:200 * K])
        f.write(middle)
        f.write(ret[:240 * K])
    meta = dict(seed=seed, a=a, gap_k=gap, kind=kind,
                trace_sha256=exp.sha(file), a1_sha256=digest(start[:200 * K]),
                a2_sha256=digest(ret[:200 * K]), b_sha256=digest(middle))
    return name, meta


def task(row):
    case, clock, arm = row
    seed, a, gap, kind = case
    name = case_id(*case)
    exp.simulate(f"{name}-{clock}-{arm}", name + ".champsim",
                 (gap + 400) * 1000, "both", mapping(a), exp.DEFAULT,
                 clock == "dvfs")


def run_seed(seed, gen, out, jobs):
    target = out / f"seed-{seed}.zip"
    if target.exists():
        raise FileExistsError(target)
    before = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            Path("logs").mkdir()
            records = {}
            for key in REGIONS:
                records[key, "repeat"] = capture(gen, key, seed, 800)
                records[key, "fresh"] = capture(gen, key, seed + 10000, 240)
            cases = list(matrix(seed))
            meta = dict(work((case, records, out)) for case in cases)
            assert len(set(x["trace_sha256"] for x in meta.values())) == len(cases)
            with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
                trials = itertools.product(sorted(cases,key=lambda t:-t[2]), CLOCKS, ARMS)
                list(pool.map(task, trials))
            with zipfile.ZipFile(target.with_suffix(".tmp"), "w",
                                 compression=zipfile.ZIP_DEFLATED, compresslevel=2) as z:
                z.writestr("manifest.json", json.dumps(dict(
                    inputs=meta, simulator=exp.sha(exp.SIM), generator=exp.sha(gen)
                ), sort_keys=True, indent=2))
                for path in sorted(Path("logs").iterdir()):
                    z.write(path)
            target.with_suffix(".tmp").rename(target)
        finally:
            os.chdir(before)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binaries", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--seeds", type=int, nargs="+", default=SEEDS)
    opts = parser.parse_args()
    assert __debug__
    ext = ".exe" if os.name == "nt" else ""
    exp.SIM = (opts.binaries / ("prototype" + ext)).resolve()
    gen = (opts.binaries / ("access_trace" + ext)).resolve()
    out = opts.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    for seed in opts.seeds:
        run_seed(seed, gen, out, opts.jobs)
        print("Archived", seed, round(time.monotonic() - start, 2), flush=True)
