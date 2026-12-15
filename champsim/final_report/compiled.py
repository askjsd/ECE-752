"""Build a benchmark with prefetch hints compiled in, and trace it.

Every benchmark in the report comes from C source: the pfbench binary (pfbench, multi, codewalk and
marathon suites) or a flagbench/custom kernel. `recipe()` gives each trace its sources, flags, start
and end symbols and arguments, matching how the original traces were made (benchmarks/README.md).

    build(recipe, spec)  -> binary   gcc -S once per source, hint_pass.py, assemble, link
    trace(recipe, bin)   -> trace    champsim/dr_trace/trace_dr.sh (DynamoRIO), ROI only

Each step is cached by content hash under results/compiled/, so identical specs share a binary and a
trace. Linux only: needs gcc, objdump and DynamoRIO (DR, PY in the environment).
"""
import hashlib
import lzma
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import hint_pass

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
BENCH = REPO / "benchmarks"
PFB = BENCH / "pfbench"
TRACE_DR = REPO / "champsim" / "dr_trace" / "trace_dr.sh"
OUT = HERE / "results" / "compiled"
DR = os.environ.get("DR", str(Path.home() / "pin-dl/dr/DynamoRIO-Linux-11.3.0-1"))
PY = os.environ.get("PY", str(Path.home() / "pin-dl/venv/bin/python"))
LIBS = str(Path.home() / "pin-dl/libs/usr/lib/x86_64-linux-gnu")

PFB_SRC = ["main.c", "pfb_common.c", "k_pointer.c", "k_indirect.c", "k_stride.c", "k_stream.c", "k_mix.c",
           "k_multi.c", "k_code.c", "k_code_gen.c", "k_long.c"]
# pfbench/Makefile CFLAGS; PFB_NO_SWPF: no software-prefetch instructions (hardware prefetchers only)
PFB_CFLAGS = ["-O2", "-g", "-std=gnu11", "-fno-tree-vectorize", "-fno-tree-loop-distribute-patterns",
              "-fno-unroll-loops", "-fno-pie", "-fno-omit-frame-pointer", "-DPFB_NO_SWPF", f"-I{PFB}"]
FB_CFLAGS = ["-O3", "-g", "-no-pie", "-fno-pie", f"-I{BENCH / 'tools' / 'fakem5'}",
             f"-I{BENCH / 'flagbench' / 'kernels'}"]


def _sha(*parts):
    h = hashlib.sha256()
    for p in parts:
        h.update(p if isinstance(p, bytes) else str(p).encode())
        h.update(b"\0")
    return h.hexdigest()[:20]


def _atomic_write(path, data, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp")
    with os.fdopen(fd, mode) as f:
        f.write(data)
    os.replace(tmp, path)


def _pfb_suite():
    sys.path.insert(0, str(PFB))
    from run_all import SUITE  # noqa: E402
    return {s[0]: (s[1], list(s[2])) for s in SUITE}


def recipe(suite, name):
    """How to build and trace one benchmark of the report; None if it has no source here."""
    if suite in ("pfbench", "codewalk", "marathon"):
        base = {"family": "pfbench", "sources": [str(PFB / f) for f in PFB_SRC], "cflags": PFB_CFLAGS,
                "ldflags": ["-no-pie", "-lm"], "start": "pfb_roi_begin", "end": "pfb_roi_end"}
        tail = ["--quiet=1", "--perf=off"]
        if suite == "codewalk":
            m = re.fullmatch(r"c_(\w+)_(\d+)", name)
            return dict(base, args=["codewalk", f"--order={m.group(1)}", f"--code-kib={m.group(2)}", *tail],
                        count=8_000_000, window=None)
        suite_args = _pfb_suite()
        key = f"marathon_{name}" if suite == "marathon" else name
        if key not in suite_args:
            return None
        kernel, args = suite_args[key]
        if suite == "marathon":
            # First 20M instructions of the ROI. DynamoRIO records from process start (setup runs a
            # large memset whose rep iterations count as instructions), so the window is wide; its
            # -trace_after_instrs skip counts a rep instruction once and cannot be aimed at the ROI.
            return dict(base, args=[kernel, *args, *tail], count=20_000_000, window=200_000_000)
        return dict(base, args=[kernel, *args, *tail], count=5_000_000, window=None)
    if suite == "flagbench":
        if name in ("k_mix2s", "k_mixload"):
            src, count = BENCH / "custom" / f"{name}.c", (12_000_000 if name == "k_mix2s" else 5_000_000)
        else:
            src, count = BENCH / "flagbench" / "kernels" / f"{name}.c", 5_000_000
        return {"family": f"flagbench/{name}", "sources": [str(src)], "cflags": FB_CFLAGS, "ldflags": ["-no-pie", "-lm"],
                "start": "m5_work_begin", "end": "m5_work_end", "args": [], "count": count, "window": None}
    return None


def _sh(cmd, **kw):
    p = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if p.returncode:
        raise RuntimeError(f"{shlex.join(map(str, cmd))} failed:\n{p.stdout[-2000:]}{p.stderr[-2000:]}")
    return p


def asm_files(r):
    """gcc -S output for each source, made once per family and flag set."""
    key = _sha(r["family"], *r["cflags"], *[Path(s).read_bytes() for s in r["sources"]],
               *[p.read_bytes() for p in sorted(PFB.glob("*.h"))] if r["family"] == "pfbench" else [])
    d = OUT / "asm" / key
    out = [d / (Path(s).stem + ".s") for s in r["sources"]]
    if all(p.exists() for p in out):
        return out
    if r["family"] == "pfbench" and not (PFB / "k_code_gen.c").exists():
        _sh(["make", "-C", str(PFB), "k_code_gen.c"])
    d.mkdir(parents=True, exist_ok=True)
    for s, o in zip(r["sources"], out):
        if not o.exists():
            tmp = o.with_suffix(f".s.tmp{os.getpid()}_{threading.get_ident()}")
            _sh(["gcc", *r["cflags"], "-S", s, "-o", str(tmp)])
            os.replace(tmp, o)
    return out


def build(r, spec):
    """Binary with the spec's hints compiled in (spec None: no markers at all)."""
    objs = []
    for s in asm_files(r):
        if spec is None:
            text = s.read_text()
        else:
            out, _ = hint_pass.apply(s.read_text().splitlines(keepends=True), spec)
            text = "".join(out)
        h = _sha(text)
        o = OUT / "obj" / f"{h}.o"
        if not o.exists():
            src = OUT / "obj" / f"{h}.s.tmp{os.getpid()}_{threading.get_ident()}.s"
            src.write_text(text)
            tmp = o.with_suffix(f".o.tmp{os.getpid()}_{threading.get_ident()}")
            _sh(["gcc", "-c", str(src), "-o", str(tmp)])
            os.replace(tmp, o)
            src.unlink(missing_ok=True)
        objs.append(o)
    h = _sha(*[o.name for o in objs], *r["ldflags"])
    b = OUT / "bin" / h
    if not b.exists():
        b.parent.mkdir(parents=True, exist_ok=True)
        tmp = b.with_name(f".{h}.tmp{os.getpid()}_{threading.get_ident()}")
        _sh(["gcc", *map(str, objs), *r["ldflags"], "-o", str(tmp)])
        os.replace(tmp, b)
    return b


def trace(r, binary):
    """ROI trace of the binary run with the recipe's arguments; cached by binary and command."""
    key = _sha(Path(binary).read_bytes(), *r["args"], r["start"], r["end"], r["count"], r["window"], r.get("preskip"),
               TRACE_DR.read_bytes(), (TRACE_DR.parent / "to_champsim.py").read_bytes())
    t = OUT / "traces" / f"{key}.champsim.xz"
    if t.exists():
        return t
    t.parent.mkdir(parents=True, exist_ok=True)
    tmp = t.with_name(f".{key}.tmp{os.getpid()}_{threading.get_ident()}.champsim.xz")
    cmd = ["bash", str(TRACE_DR), "-o", str(tmp), "-S", r["start"], "-E", r["end"], "-t", str(r["count"])]
    if r["window"]:
        cmd += ["-W", str(r["window"])]
    if r.get("preskip"):
        cmd += ["-P", str(r["preskip"])]
    cmd += ["--", str(binary), *r["args"]]
    env = dict(os.environ, DR=DR, PY=PY, LD_LIBRARY_PATH=LIBS)
    _sh(cmd, env=env, cwd=str(t.parent))
    os.replace(tmp, t)
    return t


def build_and_trace(r, spec):
    return trace(r, build(r, spec))


def index(binary):
    """{function: [pc, ...]} of counted instructions (hint_pass instruction indices)."""
    cache = OUT / "index" / f"{_sha(Path(binary).read_bytes())}.json"
    if cache.exists():
        return json.loads(cache.read_text())
    idx = {f: [pc for pc, _ in v] for f, v in hint_pass.index_binary(str(binary)).items()}
    _atomic_write(cache, json.dumps(idx))
    return idx


def instructions(trace_path):
    """Instructions in a trace, not counting prefetch-hint marker records (ChampSim drops those)."""
    cache = Path(str(trace_path) + ".count")
    if cache.exists():
        return int(cache.read_text())
    n = 0
    with lzma.open(trace_path, "rb") as f:
        while chunk := f.read(64 * 65536):
            # byte 10 of each 64-byte record is destination_registers[0]; 253 = REG_PF_MARKER
            n += len(chunk) // 64 - chunk[10::64].count(253)
    _atomic_write(cache, str(n))
    return n
