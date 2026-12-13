#!/usr/bin/env python3
"""Build a raw ChampSim trace from a mixed evaluation phase CSV."""

import argparse
import csv
import lzma
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from concat_traces import CHUNK_BYTES, RECORD_BYTES


def write_trace(phases_csv, trace_root, output):
    offset = 0
    with phases_csv.open(newline="") as manifest:
        for phase in csv.DictReader(manifest):
            start, end, count = (int(phase[k]) for k in ("start", "end", "instructions"))
            if start != offset or count <= 0 or end != start + count:
                raise ValueError(f"Invalid phase boundaries at instruction {offset}")
            source = trace_root / phase["source"]
            opener = lzma.open if source.suffix == ".xz" else open
            remaining = count * RECORD_BYTES
            with opener(source, "rb") as trace:
                while remaining:
                    chunk = trace.read(min(CHUNK_BYTES, remaining))
                    if not chunk:
                        if trace.tell() == 0:
                            raise ValueError(f"{source} is empty")
                        trace.seek(0)
                        continue
                    if len(chunk) % RECORD_BYTES:
                        raise ValueError(f"{source} has a partial ChampSim record")
                    output.write(chunk)
                    remaining -= len(chunk)
            offset = end
    if not offset:
        raise ValueError("The phase CSV has no phases")
    return offset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phases_csv", type=Path)
    parser.add_argument("trace_root", type=Path, help="parent of icachemisstraces and Pfbench_traces")
    parser.add_argument("output", type=Path, help="new uncompressed .champsimtrace")
    args = parser.parse_args()

    temporary = None
    try:
        with NamedTemporaryFile(dir=args.output.parent, delete=False) as output:
            temporary = Path(output.name)
            count = write_trace(args.phases_csv, args.trace_root, output)
        os.link(temporary, args.output)
    except (OSError, EOFError, ValueError, lzma.LZMAError) as error:
        parser.exit(1, f"{error}\n")
    finally:
        if temporary is not None:
            temporary.unlink()
    print(f"Wrote {count:,} instructions to {args.output}")


if __name__ == "__main__":
    main()
