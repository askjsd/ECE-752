"""Export the benchmark's pinned inputs from this repository without changing branches."""
import hashlib
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
PIN = "69fa9105c9f6dc3967b77556628adedb98a683ba"


def export(dest):
    files = {}
    for line in (ROOT / "evidence/source-blobs.txt").read_text().splitlines():
        oid, name = line.split("  ", 1)
        if name.startswith("/") or ".." in name.split("/") or "\\" in name:
            raise ValueError(name)
        files[name] = oid
    repo = ROOT.parents[1]
    listing = subprocess.check_output(
        ["git", "ls-tree", "-r", PIN, "--", "benchmarks/pfbench", "champsim"],
        cwd=repo, text=True)
    tree = {}
    for row in listing.splitlines():
        meta, name = row.split("\t", 1)
        tree[name] = meta.split()[2]
    if any(tree.get(name) != oid for name, oid in files.items()):
        raise ValueError("The input manifest does not match the pinned commit")
    batch = "".join(oid + "\n" for oid in files.values()).encode()
    data = subprocess.check_output(["git", "cat-file", "--batch"], cwd=repo, input=batch)
    dest.mkdir()
    pos = 0
    for name, oid in files.items():
        end = data.index(b"\n", pos)
        actual, kind, length = data[pos:end].decode().split()
        content = data[end+1:end+1+int(length)]
        pos = end + 2 + int(length)
        digest = hashlib.sha1(b"blob " + length.encode() + b"\0" + content).hexdigest()
        if actual != oid or kind != "blob" or digest != oid:
            raise ValueError(name)
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    print("Verified and exported", len(files), "source files from", PIN)


if __name__ == "__main__":
    export(Path(sys.argv[1]))
