"""Link the entry-only cap-learning control from the Windows extended build."""
import re
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
source = root / "source/champsim/source-linux"
module = source / "knobbed_modules/prefetcher/edp"
original = (module / "edp.cc").read_text()
assert original.count("duel_active()") == 5
edp = original.replace('#include "edp.h"', '''#include "edp.h"
// Exactly one simulated core and one EDP per process.
// Use ordinary EDP until a measured load enters the supplied region.
static bool entered_mapped_region = false;''', 1)
edp = edp.replace("if (cache->duel_active())", "if (entered_mapped_region && cache->duel_active())")
edp = edp.replace("if (!duel_active())", "if (!entered_mapped_region || !duel_active())")
edp = edp.replace("if (duel_active())", "if (entered_mapped_region && duel_active())")
edp = edp.replace("if (!settings.enabled && !duel_active())",
                  "if (!settings.enabled && !(entered_mapped_region && duel_active()))")
edp = edp.replace("active = r.lo;", "active = r.lo;\n                entered_mapped_region = true;")
edp = edp.replace("if (!intern_->warmup) {\n        if (learn_cap_and_fill)",
                  "if (entered_mapped_region && !intern_->warmup) {\n        if (learn_cap_and_fill)")
assert edp.count("entered_mapped_region") == 8
assert edp.count("entered_mapped_region = true") == 1
code = re.search(r"# Build ID: (\w+)",(source / "_configuration.mk").read_text())[1]
obj = root / "entry.o"
flags = ["-std=c++17", "-O2", "-Iinc", "-I.csconfig", "-I.", "-I" + str(module),
         "-DCHAMPSIM_BUILD=0x" + code, "-DNOMINMAX", "-DFMT_HEADER_ONLY", "-Wa,-mbig-obj"]
cpp = root / "entry.cc"
cpp.write_text(edp)
subprocess.run(["g++", *flags, "-c", cpp, "-o", obj], cwd=source, check=True)
units = ["src","btb/basic_btb","branch/bimodal","prefetcher/no",
         "knobbed_modules/prefetcher/next_n_line","replacement/lru"]
objects = [p.with_suffix(".o") for u in units for p in (source/u).glob("*.cc")]
special = source / "src/main_header.o"
if special.is_file():
    objects[objects.index(source / "src/main.o")] = special
subprocess.run(["g++", *objects, obj, "-llzma", "-lz", "-lbz2", "-o", root / "entry.exe"],
               cwd=source, check=True)
