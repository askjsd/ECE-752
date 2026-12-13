"""Shared pieces for the final report: the trace list, running one simulation, parsing its output.

Every simulation result is cached on disk (one JSON per run, keyed by a hash of the trace, the
instruction counts, the binary and the environment), so the tuner and the evaluation share runs
and an interrupted job resumes where it stopped.
"""
import hashlib
import json
import lzma
import os
import re
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
BENCH = REPO / "benchmarks"
# The simulator: FINAL_BINARY if set (run_report_windows.py sets it to the .exe it builds),
# else the Linux build from champsim/build_knobbed.sh.
BINARY = os.environ.get("FINAL_BINARY", os.path.expanduser("~/champsim-final/bin/champsim_duel"))
# Linux only: libsnappy etc. for the local build (ignored on Windows, where the runner puts the
# vcpkg DLL folder on PATH instead).
LIBS = os.path.expanduser("~/pin-dl/libs/usr/lib/x86_64-linux-gnu")

# ---------------------------------------------------------------------------------------------
# Traces: (suite, name, path, warmup rule). Rules follow benchmarks/README.md.
# ---------------------------------------------------------------------------------------------


def _frac(f):
    return lambda n: (int(n * f), n - int(n * f) - 1)


def _fixed(w, s):
    return lambda n: (w, min(s, n - w - 1))


def traces():
    out = []
    pf = BENCH / "pfbench" / "traces"
    for p in sorted(pf.glob("*.champsim.xz")):
        name = p.name[: -len(".champsim.xz")]
        rule = _frac(0.5) if name.startswith(("chase", "jump")) else _frac(0.2)
        out.append(("pfbench", name, p, rule))
    for p in sorted((BENCH / "traces" / "multi").glob("*.champsim.xz")):
        out.append(("pfbench", p.name[: -len(".champsim.xz")], p, _frac(0.5)))
    for p in sorted((BENCH / "traces" / "flagbench").glob("*.champsim.xz")):
        out.append(("flagbench", p.name[: -len(".champsim.xz")], p, _frac(0.2)))
    out.append(("flagbench", "k_mix2s", BENCH / "traces/custom/k_mix2s/k_mix2s.champsim.xz", _fixed(2_400_000, 9_600_000)))
    out.append(("flagbench", "k_mixload", BENCH / "traces/custom/k_mixload/k_mixload.champsim.xz", _fixed(460_000, 1_830_000)))
    for p in sorted((BENCH / "traces" / "codewalk").glob("*.champsim.xz")):
        out.append(("codewalk", p.name[: -len(".champsim.xz")], p, _frac(0.25)))
    for p in sorted((BENCH / "traces" / "marathon").glob("*.champsim.xz")):
        out.append(("marathon", p.name[: -len(".champsim.xz")], p, _fixed(1_000_000, 10**12)))
    return out


_LEN_DIR = HERE / "results" / "lengths"


def trace_length(path):
    """Instructions in a trace (64-byte records), cached in one small file per trace."""
    _LEN_DIR.mkdir(parents=True, exist_ok=True)
    f = _LEN_DIR / (hashlib.sha1(str(path).encode()).hexdigest()[:16] + ".txt")
    if not f.exists():
        n = 0  # Python's lzma, so no xz tool is needed (Windows has none)
        opener = lzma.open if str(path).endswith(".xz") else open
        with opener(path, "rb") as fh:
            while chunk := fh.read(1 << 22):
                n += len(chunk)
        tmp = f.with_suffix(".tmp%d" % os.getpid())
        tmp.write_text(f"{n // 64} {path}\n")
        tmp.replace(f)
    return int(f.read_text().split()[0])


def window(trace_entry):
    _, _, path, rule = trace_entry
    return rule(trace_length(path))


# ---------------------------------------------------------------------------------------------
# One simulation
# ---------------------------------------------------------------------------------------------

RUNS = HERE / "results" / "runs"
_PAT = {
    "cycles": re.compile(r"^CPU 0 cumulative IPC: [\d.]+ instructions: (\d+) cycles: (\d+)(?: time_ps: (\d+))?", re.M),
    "l1d": re.compile(r"cpu0->cpu0_L1D LOAD\s+ACCESS:\s+(\d+)\s+HIT:\s+\d+\s+MISS:\s+(\d+)"),
    "l1i": re.compile(r"cpu0->cpu0_L1I LOAD\s+ACCESS:\s+(\d+)\s+HIT:\s+\d+\s+MISS:\s+(\d+)"),
    "l2": re.compile(r"cpu0->cpu0_L2C LOAD\s+ACCESS:\s+(\d+)\s+HIT:\s+\d+\s+MISS:\s+(\d+)"),
    "llc": re.compile(r"cpu0->LLC LOAD\s+ACCESS:\s+(\d+)\s+HIT:\s+\d+\s+MISS:\s+(\d+)"),
    "pcstat": re.compile(r"^\[cpu0_(L1D|L1I) pc-stats\] key (0x[0-9a-f]+) accesses=(\d+) misses=(\d+)", re.M),
    "learn": re.compile(r"^\[set_duel cpu0_(L1D|L1I)\] learn: .*final (.*)$", re.M),
    "dvfs": re.compile(r"^\[dvfs\].*$", re.M),
}


def _key(path, warm, sim, env):
    st = os.stat(BINARY)
    h = hashlib.sha1(json.dumps([str(path), warm, sim, sorted(env.items()), st.st_size, int(st.st_mtime)]).encode())
    # hint files are part of the key by content, not by name
    for v in sorted(env):
        if v.endswith("_PC_HINTS") and env[v]:
            h.update(Path(env[v]).read_bytes())
    return h.hexdigest()[:20]


def parse(text):
    m = _PAT["cycles"].search(text)
    if not m:
        return None
    r = {"instructions": int(m.group(1)), "cycles": int(m.group(2)), "time_ps": int(m.group(3)) if m.group(3) else None}
    for c in ("l1d", "l1i", "l2", "llc"):
        mm = _PAT[c].search(text)
        r[c + "_access"], r[c + "_miss"] = (int(mm.group(1)), int(mm.group(2))) if mm else (0, 0)
    r["pc"] = {"L1D": {}, "L1I": {}}
    for cache, key, acc, miss in _PAT["pcstat"].findall(text):
        r["pc"][cache][key] = [int(acc), int(miss)]
    r["learn"] = dict(_PAT["learn"].findall(text))
    r["dvfs"] = _PAT["dvfs"].findall(text)
    return r


def simulate(path, warm, sim, env=None, tag=""):
    """Run (or fetch from cache) one simulation; returns the parsed dict, or None on failure."""
    env = {k: str(v) for k, v in (env or {}).items()}
    RUNS.mkdir(parents=True, exist_ok=True)
    key = _key(path, warm, sim, env)
    out = RUNS / (key + ".json")
    if out.exists():
        return json.loads(out.read_text())
    full = dict(os.environ)
    full.pop("DUEL_LEARN", None)
    if os.name != "nt":
        full["LD_LIBRARY_PATH"] = LIBS
    full.update(env)
    cmd = [BINARY, "--warmup-instructions", str(warm), "--simulation-instructions", str(sim), str(path)]
    p = subprocess.run(cmd, env=full, capture_output=True, text=True, encoding="utf-8", errors="replace")
    r = parse(p.stdout)
    if r is None:
        err = RUNS / (key + ".err")
        err.write_text(" ".join(cmd) + "\n" + json.dumps(env) + "\n" + p.stdout[-4000:] + p.stderr[-4000:])
        return None
    r["env"] = env
    r["trace"] = str(path)
    r["tag"] = tag
    tmp = out.with_suffix(".tmp%d" % os.getpid())
    tmp.write_text(json.dumps(r))
    tmp.replace(out)
    return r
