#!/usr/bin/env python3
"""Place clock hints the other way round: start fast, slow down where the program waits.

Reads the assembly that `gcc -S` writes (x86-64) and adds the same hints as
fp_boost_pass.py, whose parsing it reuses.

    --boost-all     go to the boosted clock at the start of main()
    --skip-chase    normal clock in loops where a read decides its own next address,
                    such as p = p->next
    --skip-lookup   normal clock in loops where one read gives the address of another
                    read or write, such as sum += x[col[i]] or x[col[i]] = 0

The skip flags need --boost-all: without it the program is never fast, so there is
nothing to slow down.

usage: wait_hints.py in.s -o out.s --boost-all [--skip-chase] [--skip-lookup] [--report]
"""
import argparse
import re
import sys
from pathlib import Path

from fp_boost_pass import SKIP_MEM, find_loops, functions, hint_line, jump_target, parse

NORMAL, FAST = 0, 1     # hint levels; the simulator decides how fast FAST is
SMALL_TABLE = 4095      # an index masked to at most this cannot reach far

REG = {}
for full, names in {"rax": "eax ax al ah", "rbx": "ebx bx bl bh", "rcx": "ecx cx cl ch", "rdx": "edx dx dl dh",
                    "rsi": "esi si sil", "rdi": "edi di dil", "rbp": "ebp bp bpl", "rsp": "esp sp spl"}.items():
    for name in [full, *names.split()]:
        REG[name] = full
for i in range(8, 16):
    for suffix in ("", "d", "w", "b"):
        REG[f"r{i}{suffix}"] = f"r{i}"
CALL_CLOBBERED = ("rax", "rcx", "rdx", "rsi", "rdi", "r8", "r9", "r10", "r11")


def regs(text):
    return [REG[r] for r in re.findall(r"%(\w+)", text) if r in REG]


def operands(text):
    """Split on commas that are not inside (...)."""
    return [p.strip() for p in re.split(r",(?![^()]*\))", text)] if text else []


def classify(body):
    """'chase', 'lookup' or None for one loop body (a list of (kind, line, mnemonic, operands)).

    Follows values through the registers for two trips round the loop. `came_from[reg]` is
    the set of reads that the register's current value depends on.
    """
    came_from, found = {}, None
    for _ in range(2):
        for _, line, mn, ops in body:
            ps = operands(ops)
            if mn.startswith("call"):
                for r in CALL_CLOBBERED:
                    came_from[r] = set()
                continue
            if mn.startswith(("j", "ret", "nop", "cmp", "test", "bt", "push", "prefetch", "ucomis", "comis")):
                continue
            mem = next((p for p in ps if "(" in p), None)
            dst = ps[-1] if ps else ""
            dst_regs = regs(dst) if "(" not in dst else []
            is_move = mn.startswith("mov") or mn.startswith("cmov")
            reads_memory = mem is not None and not SKIP_MEM.match(mn) and not (is_move and mem == dst)
            value = set()
            if is_move and mem is not None and mem == dst:
                if any(came_from.get(r) for r in regs(mem[mem.index("("):])):
                    found = "lookup"
            if reads_memory:
                base = regs(mem[mem.index("("):])
                depends = set().union(*(came_from.get(r, set()) for r in base)) if base else set()
                if line in depends:
                    return "chase"          # this read's address comes from this read, last time round
                if depends:
                    found = "lookup"
                # A spilled register or a one-byte index cannot send the next read far away.
                if "rsp" not in base and not re.match(r"mov[sz]b", mn):
                    value = {line}
            if not dst_regs:
                continue
            d = dst_regs[0]
            sources = [r for p in ps[:-1] if "(" not in p for r in regs(p)]
            if mn.startswith("lea"):
                came_from[d] = set().union(*(came_from.get(r, set()) for r in regs(ps[0]))) if regs(ps[0]) else set()
            elif mn.startswith(("div", "idiv", "mul")) or (mn.startswith("imul") and len(ps) == 1):
                both = set().union(*(came_from.get(r, set()) for r in ("rax", "rdx", d)))
                came_from["rax"], came_from["rdx"] = set(both), set(both)
            elif re.match(r"mov[sz]b", mn) or mn.startswith(("set", "pop")):
                came_from[d] = set()
            elif mn.startswith(("xor", "sub")) and sources == [d]:
                came_from[d] = set()
            elif mn.startswith("and") and re.match(r"\$\d+$", ps[0]) and int(ps[0][1:]) <= SMALL_TABLE:
                came_from[d] = set()
            else:
                new = value.union(*(came_from.get(r, set()) for r in sources))
                replaces = mn.startswith("mov") or len(ps) == 3
                came_from[d] = new if replaces else new | came_from.get(d, set())
    return found


def slow_regions(insns, loops, kinds, wanted):
    """Line ranges to run at the normal clock, as large as possible without covering fast loops."""
    ranges = {h: tuple(r) for h, r in loops.items()}

    def inside(a, b):
        return b[0] <= a[0] and a[1] <= b[1] and a != b

    inner = {h: r for h, r in ranges.items() if not any(inside(o, r) for o in ranges.values())}
    chosen = set()
    for h in inner:
        if kinds[h] not in wanted:
            continue
        region = ranges[h]
        # Climb out while every inner loop of the enclosing loop waits too: fewer clock changes.
        while True:
            outer = sorted((r for r in ranges.values() if inside(region, r)), key=lambda r: r[1] - r[0])
            if not outer:
                break
            members = [k for k, r in inner.items() if inside(r, outer[0])]
            indirect = any(jump_target(mn, ops)[1] for _, n, mn, ops in insns if outer[0][0] <= n <= outer[0][1])
            if indirect or any(kinds[k] not in wanted for k in members):
                break
            region = outer[0]
        chosen.add(region)
    return sorted(r for r in chosen if not any(inside(r, o) for o in chosen))


def wrap(lines, insns, labels, region, uid, before, after, replace):
    """Normal clock on every way into `region`, fast clock on every way out."""
    lo, hi = region
    stubs = []
    before.setdefault(lo, []).append(hint_line(NORMAL))
    for _, n, mn, ops in insns:
        within = lo <= n <= hi
        if mn == "ret" and within:
            before.setdefault(n, []).append(hint_line(FAST))
            continue
        target, _ = jump_target(mn, ops)
        if target is None:
            continue
        target_within = target in labels and lo <= labels[target] <= hi
        if within == target_within:
            continue
        name = f".LWAIT{uid}_{'in' if target_within else 'out'}_{n}"
        replace[n] = re.sub(re.escape(target) + r"(?![\w.$])", name, lines[n], count=1)
        stubs.append(f"{name}:\n{hint_line(NORMAL if target_within else FAST)}\tjmp\t{target}\n")
    done = f".LWAIT{uid}_done"
    tail = hint_line(FAST)
    if stubs:
        tail += f"\tjmp\t{done}\n{''.join(stubs)}{done}:\n"
    after.setdefault(hi, []).append(tail)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--boost-all", action="store_true")
    ap.add_argument("--skip-chase", action="store_true")
    ap.add_argument("--skip-lookup", action="store_true")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    if (a.skip_chase or a.skip_lookup) and not a.boost_all:
        ap.error("--skip-chase and --skip-lookup need --boost-all")
    wanted = {k for k, on in (("chase", a.skip_chase), ("lookup", a.skip_lookup)) if on}

    lines = Path(a.input).read_text().splitlines(keepends=True)
    recs = parse(lines)
    before, after, replace = {}, {}, {}
    uid = total = 0
    for start, end in functions(lines):
        labels, insns, loops = find_loops(lines, recs, start, end)
        name = next((lines[n].split(":")[0] for n in range(start, max(start - 4, -1), -1)
                     if re.match(r"[A-Za-z_][\w.$]*:", lines[n])), "?")
        if a.boost_all and name == "main":
            first = next(n for _, n, mn, _ in insns if not mn.startswith("endbr"))
            before.setdefault(first, []).insert(0, hint_line(FAST))
        total += len(loops)
        kinds = {}
        for h, (lo, hi) in loops.items():
            body = [i for i in insns if lo <= i[1] <= hi]
            # a jump to a computed address could leave the loop unseen, so leave those alone
            kinds[h] = None if any(jump_target(mn, ops)[1] for _, _, mn, ops in body) else classify(body)
        for region in slow_regions(insns, loops, kinds, wanted):
            uid += 1
            wrap(lines, insns, labels, region, uid, before, after, replace)
            if a.report:
                why = sorted({kinds[h] for h, r in loops.items() if region[0] <= r[0] and r[1] <= region[1]} & wanted)
                print(f"  {name}: lines {region[0] + 1}-{region[1] + 1} at normal clock ({', '.join(why)})", file=sys.stderr)

    out = []
    for n, raw in enumerate(lines):
        out += before.get(n, []) + [replace.get(n, raw)] + after.get(n, [])
    Path(a.output).write_text("".join(out))
    print(f"{a.input}: {total} loops, {uid} slowed down", file=sys.stderr)


if __name__ == "__main__":
    main()
