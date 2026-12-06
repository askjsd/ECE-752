"""Linux counterpart of make_pe_region_manifest.py: same build_manifest()/validation, but
reads a non-PIE x86-64 ELF (functions from the symbol table, GNU objdump disassembly).
Non-PIE code runs at its link address, so the runtime base is 0 and PCs equal addresses."""
import json, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])  # repo champsim/
import make_pe_region_manifest as m

binary, trace, out = Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
ROOT_FN = sys.argv[5] if len(sys.argv) > 5 else "main"  # function treated as "main"
funcs, main = [], None
for line in subprocess.run(["nm", "-S", "--defined-only", str(binary)], capture_output=True, text=True, check=True).stdout.splitlines():
    p = line.split()
    if len(p) == 4 and p[2] in "tT" and int(p[1], 16) > 0:
        a = int(p[0], 16); funcs.append((a, a + int(p[1], 16)))
        if p[3] == ROOT_FN: main = a
text = None
for line in subprocess.run(["readelf", "-SW", str(binary)], capture_output=True, text=True, check=True).stdout.splitlines():
    p = line.replace("[ ", "[").split()
    if len(p) > 5 and p[1] == ".text":
        text = (int(p[3], 16), int(p[5], 16))
image = m.PEImage(0, text[0], text[1], tuple(sorted(set(funcs))))
dis = subprocess.run(["objdump", "-d", "--no-show-raw-insn" if False else "-w", str(binary)], capture_output=True, text=True, check=True).stdout
manifest = m.build_manifest(image, 0, main, m.parse_disassembly(dis))
pcs, fns = m.validate_trace_alignment(trace, manifest)
out.write_text(json.dumps(manifest, indent=1))
el = [r for r in manifest["regions"] if r["memory_ops"] > 0]
print(f"{out.name}: {len(manifest['regions'])} regions ({len(el)} with memory ops); trace PCs in .text: {pcs}")
for r in manifest["regions"]:
    print(f"   {r['id']:42s} {r['start_pc']}-{r['end_pc']} kind={r['kind']} mem={r['memory_ops']} depth={r['loop_depth']}")
