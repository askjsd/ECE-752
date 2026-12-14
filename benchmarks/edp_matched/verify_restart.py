"""Audit the saved clock pair and the two matched restart experiments offline."""
from contextlib import chdir
import csv
import json
import lzma
from pathlib import Path
import tempfile
from zipfile import ZipFile

from bench import materialize
from restart import ARCHIVED, EXTRA, pair
from suite import choose, sha, table
from clock_roi_check.compare_roi import compare_clock, parse

HERE = Path(__file__).resolve().parent
FIXED = HERE / "restart-results"
DVFS = HERE / "restart-dvfs"


def verify_clock():
    folder = HERE.parent / "clock_roi_check/results"
    digest, name = (folder / "SHA256SUMS").read_text().split()
    assert name == "hinted.champsim.xz" and sha(folder / name) == digest
    rows = [parse((folder / f"{mode}.log").read_text(), include_clock=True)
            for mode in ("off", "on")]
    result = compare_clock(*rows)
    assert json.loads(json.dumps(result)) == json.loads((folder / "comparison.json").read_text())
    data = lzma.decompress((folder / name).read_bytes())
    lo = rows[0]["warmup_retired"] * 64
    hi = lo + rows[0]["instructions"] * 64
    assert len(data) % 64 == 0 and hi <= len(data)
    assert any(data[i+10:i+12] == bytes([254, 4]) for i in range(lo, hi, 64))
    print("PASS matched clock pair, real switch and measured level-3 trace marker")


def verify_restart(folder, scheduled):
    with tempfile.TemporaryDirectory() as work, chdir(work):
        materialize()
        settings = {k: tuple(v) for k, v in choose().items()}
        with ZipFile(FIXED / "evidence.zip") as inputs:
            assert inputs.read("test.map") == inputs.read("archived-test.map") == Path("test.map").read_bytes()
            for case, *_ in EXTRA:
                trace = Path(f"test-{case}.champsim")
                trace.write_bytes(lzma.decompress(inputs.read(f"extra-traces/{trace}.xz")))
        with ZipFile(folder / "evidence.zip") as logs:
            for name in logs.namelist():
                if name.startswith("logs/") and name.endswith((".json", ".log")):
                    logs.extract(name)
            for case, *_ in ARCHIVED + EXTRA:
                for arm in ("default-restart", "hinted-restart"):
                    log = Path(f"logs/prototype-{case}-{arm}-600000-16-50.log")
                    assert log.is_file() and log.with_suffix(".json").is_file()
            pairs = [pair(*case, "test", settings, scheduled) for case in ARCHIVED + EXTRA]
            for path in Path(".").glob("*-restart.map"):
                assert logs.read(path.name).decode().splitlines() == path.read_text().splitlines()
        table("entries.csv", [entry for entry, _ in pairs])
        table("matched.csv", [row for _, points in pairs for row in points])
        for name in ("entries.csv", "matched.csv"):
            assert Path(name).read_text() == (folder / name).read_text(), name
    print(f"PASS {folder.name} 6 pairs, 48 matched checkpoints")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Enable assertions for verification")
    verify_clock()
    verify_restart(FIXED, False)
    verify_restart(DVFS, True)
    assert (FIXED / "entries.csv").read_text() == (DVFS / "entries.csv").read_text()
