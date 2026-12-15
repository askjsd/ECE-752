"""Checkpoint each finished simulation and assemble the same evidence archives."""
import concurrent.futures
import contextlib
import datetime
import itertools
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import zipfile
import zlib

import grid
import sweep as s
from sweep import exp


def run_group(db, target, job, jobs, gen, entry_only=False):
    if target.exists():
        return
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        Path("logs").mkdir()
        meta = dict(simulator=exp.sha(exp.SIM))
        if isinstance(job, int):
            records = {}
            for key in s.REGIONS:
                records[key, "repeat"] = s.capture(gen, key, job, 800)
                records[key, "fresh"] = s.capture(gen, key, job + 10000, 240)
            cases = sorted(s.matrix(job), key=lambda x: -x[2])
            meta.update(generator=exp.sha(gen), inputs=dict(s.work((x, records, target.parent)) for x in cases))
            tasks = {f"{s.case_id(*c)}-{clock}-{arm}": (c, clock, arm)
                     for c, clock, arm in itertools.product(cases, s.CLOCKS, s.ARMS)}
            invoke = s.task
        else:
            name = job["case"]
            meta.update(case=name, trace_sha256=exp.sha(grid.trace_for(job)))
            tasks = {f"{name}-{c}-{f}-{m}": (job, c, f, m)
                     for c, f, m in itertools.product(grid.CAPS, grid.FILLS, grid.MODES)}
            if entry_only:
                tasks = {n: t for n, t in tasks.items()
                         if t[3] in ("cap", "both") or t[1:3] == (16, 50)}
                meta["entry_only"] = True
            invoke = grid.trial
        manifest = json.dumps(meta, sort_keys=True, indent=2)
        key = s.digest(manifest.encode())
        done = {r[0] for r in db.execute("select name from runs where tag=?", (key,))}
        assert done.issubset(tasks)
        print(datetime.datetime.now(), target.name, "resuming", len(done), flush=True)
        with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
            batch = {pool.submit(invoke, args): n for n, args in tasks.items() if n not in done}
            for future in concurrent.futures.as_completed(batch):
                future.result()
                n = batch[future]
                files = [zlib.compress(Path("logs", n + "." + ext).read_bytes(), 2)
                         for ext in ("json", "map", "log")]
                with db:
                    db.execute("insert into runs values(?,?,?,?,?)", (key,n,*files))
        with zipfile.ZipFile(target.with_suffix(".part"), "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            z.writestr("manifest.json",manifest)
            for n in sorted(tasks):
                files = db.execute("select settings,mapping,log from runs where tag=? and name=?", (key,n)).fetchone()
                for ext, data in zip(("json","map","log"),files):
                    z.writestr("logs/" + n + "." + ext, zlib.decompress(data))
        target.with_suffix(".part").rename(target)
        print(datetime.datetime.now(), "ARCHIVED", target.name, flush=True)


if __name__ == "__main__":
    assert __debug__
    root = Path.cwd()
    entry_only = "--entry" in sys.argv
    out = root / ("entry" if entry_only else "raw")
    out.mkdir(exist_ok=True)
    ext = ".exe" if os.name == "nt" else ""
    exp.SIM = root / "bin" / (("entry" if entry_only else "prototype") + ext)
    gen = root / "bin" / ("access_trace" + ext)
    db = sqlite3.connect(root / ("entry.sqlite" if entry_only else "completed.sqlite"))
    db.execute("create table if not exists runs (tag text, name text, settings blob, mapping blob, log blob, primary key(tag,name))")
    queue = [i for pair in itertools.zip_longest(grid.cases(), s.SEEDS) for i in pair if i is not None]
    if entry_only:
        queue = sorted(grid.cases(), key=lambda item: item["case"] != "stream")
    for item in queue:
        stem = "seed-" + str(item) if isinstance(item, int) else "grid-" + item["case"]
        run_group(db, out / (stem + ".zip"), item, int(sys.argv[1]), gen, entry_only)
    db.close()
