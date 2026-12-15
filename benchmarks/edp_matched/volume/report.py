"""Embed the verified pair data for offline viewing."""
import csv
import json
from pathlib import Path
import sys

base = Path(__file__).resolve().parent
source = Path(sys.argv[1])
page = (base / "report-template.html").read_text(encoding="utf-8")
for tag, name in [("GRID", "grid"), ("REGIONS", "region_pairs"), ("WHOLE","grid")]:
    folder = source.parent / "whole" if tag=="WHOLE" else source
    with (folder / (name + ".csv")).open(newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows)==(256 if tag=="REGIONS" else 600)
    for r in rows:
        for k, x in list(r.items()):
            if k in ("first", "other", "case", "clock", "return_order", "trace_sha256"):
                continue
            if not x:
                r[k] = None
                continue
            r[k] = float(x) if "." in x else int(x)
    data = json.dumps(rows, separators=(",", ":")).replace("<", "\\u003c")
    page = page.replace("__" + tag + "__", data)
Path(sys.argv[2]).write_text(page, encoding="utf-8")
