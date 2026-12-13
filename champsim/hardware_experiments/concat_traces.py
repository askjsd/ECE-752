#!/usr/bin/env python3
"""Join two standard ChampSim input_instr traces into one uncompressed trace."""

import argparse
import gzip
import lzma
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

RECORD_BYTES = 64
CHUNK_BYTES = 1024 * 1024


def append_trace(source, output):
    opener = {".gz": gzip.open, ".xz": lzma.open}.get(source.suffix)
    size = 0
    with (opener(source, "rb") if opener else source.open("rb")) as trace:
        while chunk := trace.read(CHUNK_BYTES):
            output.write(chunk)
            size += len(chunk)
    if not size or size % RECORD_BYTES:
        raise ValueError(f"{source}: expected nonempty 64-byte ChampSim records")
    return size // RECORD_BYTES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    parser.add_argument("output", type=Path, help="new uncompressed .champsimtrace")
    args = parser.parse_args()
    if args.output.suffix != ".champsimtrace":
        parser.error("output must end in .champsimtrace")

    temporary = None
    try:
        with NamedTemporaryFile(dir=args.output.parent, delete=False) as output:
            temporary = Path(output.name)
            first_count = append_trace(args.first, output)
            second_count = append_trace(args.second, output)
        # Publish only after both inputs validate. Refuse to overwrite a trace.
        os.link(temporary, args.output)
    except (OSError, EOFError, ValueError, lzma.LZMAError) as error:
        parser.exit(1, f"{error}\n")
    finally:
        if temporary is not None:
            temporary.unlink()

    print(f"phase A: {first_count:,} instructions")
    print(f"phase B: {second_count:,} instructions")
    print(f"phase B first instruction (zero-based): {first_count:,}")
    print(f"total: {first_count + second_count:,} instructions")


if __name__ == "__main__":
    main()
