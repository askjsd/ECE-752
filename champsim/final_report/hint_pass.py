#!/usr/bin/env python3
"""Compile prefetch hints into a program: an assembly pass over `gcc -S` output (x86-64, AT&T).

Each hint is a `nopl (0x50460000 | kind << 12 | cfg)(%rax)` marker, a no-op on real hardware. The
tracer (champsim/dr_trace/to_champsim.py) turns it into a marker record, and ChampSim's trace reader
drops the record and records the hint (champsim/source-*/inc/pf_hint_registry.h), so markers cost no
simulated instructions.

Spec (JSON):
  {"start_symbol": "pfb_roi_begin",          # function whose first instruction starts the trace
   "global": {"edp": CFG, "nln": CFG},       # program-wide settings, placed at start_symbol
   "loads": [{"func": F, "idx": I, "cfg": CFG}, ...],   # EDP setting for the I-th instruction of F
   "funcs": [{"func": F, "cfg": CFG}, ...]}              # next-N-line setting for all of F's code
CFG 0 means "no hint here". Slots with CFG 0 still get a marker, so every build that uses the same
slots has the same code layout and differs only in marker payloads.

Instruction index I counts F's instructions in order, skipping every nop (gcc's and the assembler's
alignment padding, and these markers), so the same index works on the .s file and on `objdump -d` of
any build of it (see `index_binary`).

    hint_pass.py in.s -o out.s --spec spec.json
"""
import argparse
import json
import re
import subprocess
import sys

MAGIC = 0x50460000
EDP_LOAD, NLN_SET, NLN_CLEAR, EDP_GLOBAL, NLN_GLOBAL = 1, 2, 3, 4, 5

# Value tables; keep in step with pf_hint_registry.h
EDP_CAPS = [1, 2, 3, 4, 6, 8, 12, 16]
EDP_FILLS = [0, 25, 50, 100]
NLN_DEGREES = [0, 1, 2, 3, 4, 6, 8, 16]
NLN_DISTANCES = [1, 2, 4, 8]


def edp_cfg(enabled, max_requests, l1_fill):
    return 1 + ((1 if enabled else 0) << 5 | EDP_CAPS.index(max_requests) << 2 | EDP_FILLS.index(l1_fill))


def nln_cfg(degree, distance):
    return 1 + (NLN_DEGREES.index(degree) << 2 | NLN_DISTANCES.index(distance))


def marker(kind, cfg):
    return f"\tnopl\t{hex(MAGIC | kind << 12 | cfg)}(%rax)\t# prefetch hint kind {kind} cfg {cfg}\n"


LABEL = re.compile(r"^([A-Za-z_.$][\w.$]*):")
TYPE_FUNC = re.compile(r"^\s*\.type\s+([\w.$]+)\s*,\s*@function")
SIZE = re.compile(r"^\s*\.size\s+([\w.$]+)\s*,")
INSN = re.compile(r"^\s+([a-z][\w.]*)\b")


def is_insn(line):
    """An instruction line (not a directive, label or comment), and its mnemonic."""
    m = INSN.match(line)
    if not m or line.lstrip().startswith("."):
        return None
    return m.group(1)


def counted(mnemonic):
    return not mnemonic.startswith("nop")


def apply(lines, spec):
    funcs_typed = {m.group(1) for l in lines if (m := TYPE_FUNC.match(l))}
    loads = {}
    for h in spec.get("loads", []):
        loads[(h["func"], int(h["idx"]))] = int(h["cfg"])
    nln = {h["func"]: int(h["cfg"]) for h in spec.get("funcs", [])}
    start = spec.get("start_symbol")
    g = spec.get("global", {})
    out, cur, idx, placed = [], None, 0, set()
    first_insn_pending = False
    for line in lines:
        m = LABEL.match(line)
        if m and m.group(1) in funcs_typed:
            cur, idx = m.group(1), 0
            out.append(line)
            first_insn_pending = True
            continue
        if cur and (s := SIZE.match(line)) and s.group(1) == cur:
            cur = None
            out.append(line)
            continue
        mn = is_insn(line) if cur else None
        if mn:
            if first_insn_pending:
                first_insn_pending = False
                if cur == start:
                    out.append(marker(EDP_GLOBAL, int(g.get("edp", 0))))
                    out.append(marker(NLN_GLOBAL, int(g.get("nln", 0))))
                    placed.add(("start", cur))
                if cur in nln:
                    out.append(marker(NLN_SET, nln[cur]))
                    placed.add(("func", cur))
            if counted(mn):
                if (cur, idx) in loads:
                    out.append(marker(EDP_LOAD, loads[(cur, idx)]))
                    placed.add(("load", cur, idx))
                if cur in nln and mn in ("ret", "retq"):
                    out.append(marker(NLN_CLEAR, 0))
                idx += 1
        out.append(line)
    return out, placed


def run_pass(src, dst, spec):
    lines = open(src).readlines()
    out, placed = apply(lines, spec)
    with open(dst, "w") as f:
        f.writelines(out)
    return placed


OBJ_FUNC = re.compile(r"^([0-9a-f]+) <([^>]+)>:$")
OBJ_INSN = re.compile(r"^\s+([0-9a-f]+):\s+(\S+)")


def index_binary(binary):
    """{function: [(pc, mnemonic), ...]} of counted instructions, from objdump -d.

    The list position is the instruction index the spec uses."""
    out = subprocess.run(["objdump", "-d", "--no-show-raw-insn", binary], capture_output=True, text=True,
                         check=True).stdout
    funcs, cur = {}, None
    for line in out.splitlines():
        m = OBJ_FUNC.match(line)
        if m:
            cur = m.group(2)
            funcs.setdefault(cur, [])
            continue
        m = OBJ_INSN.match(line)
        if m and cur is not None:
            mn = m.group(2)
            if mn.startswith("(bad)") or not counted(mn):
                continue
            funcs[cur].append((int(m.group(1), 16), mn))
    return funcs


def index_asm(paths):
    """{function: number of counted instructions} over .s files, to check against index_binary."""
    counts = {}
    for p in paths:
        lines = open(p).readlines()
        typed = {m.group(1) for l in lines if (m := TYPE_FUNC.match(l))}
        cur = None
        for line in lines:
            m = LABEL.match(line)
            if m and m.group(1) in typed:
                cur = m.group(1)
                counts.setdefault(cur, 0)
                continue
            if cur and (s := SIZE.match(line)) and s.group(1) == cur:
                cur = None
                continue
            mn = is_insn(line) if cur else None
            if mn and counted(mn):
                counts[cur] += 1
    return counts


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--spec", required=True)
    a = ap.parse_args()
    placed = run_pass(a.src, a.out, json.load(open(a.spec)))
    print(f"{len(placed)} hint sites", file=sys.stderr)


if __name__ == "__main__":
    main()
