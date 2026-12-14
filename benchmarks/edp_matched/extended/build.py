"""Build the controlled experiments in an empty directory outside any checkout."""
import argparse
import concurrent.futures
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
BASE = Path(os.environ.get("EDP_BASE", HERE.parent)).resolve()


def run(*argv):
    subprocess.run(argv, check=True)


def windows(headers, cli, jobs, output):
    for name in ("fmt","nlohmann","CLI"):
        shutil.copytree((cli if name == "CLI" else headers)/name, name)
    main = Path("src/main.cc")
    text = main.read_text()
    marker = "    configured_environment gen_environment{};"
    # Retain the whitespace of the pinned version.
    marker = next(line for line in text.splitlines() if line.strip() == marker.strip())
    main.write_text("#include <fcntl.h>\n" + text.replace(marker,"  _set_fmode(_O_BINARY);\n"+marker,1))
    inf = Path("inc/inf_stream.h")
    inf.write_text(inf.read_text().replace("namespace champsim","#undef ERROR\nnamespace champsim",1))
    Path(".csconfig/module_decl.inc").touch()
    core = Path(".csconfig/core_inst.cc.inc")
    core.write_text(core.read_text().replace("\\","/"))
    code = re.search(r"# Build ID: (\w+)",Path("_configuration.mk").read_text())[1]
    flags = ["-std=c++17","-O2","-Iinc","-I.csconfig","-I.","-DCHAMPSIM_BUILD=0x"+code,
             "-DNOMINMAX","-DFMT_HEADER_ONLY","-Wa,-mbig-obj"]
    units = ["src","btb/basic_btb","branch/bimodal","knobbed_modules/prefetcher/edp",
             "knobbed_modules/prefetcher/next_n_line","prefetcher/no","replacement/lru"]
    def compile_one(p):
        obj = p.with_suffix(".o")
        run("g++", *flags, "-c",p,"-o",obj)
        return obj
    with concurrent.futures.ThreadPoolExecutor(jobs) as workers:
        objects = list(workers.map(compile_one, [p for d in units for p in Path(d).glob("*.cc")]))
    run("g++", *objects, "-llzma","-lz","-lbz2","-o",output/"prototype.exe")


def build():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path)
    parser.add_argument("--headers",type=Path,required=True,help="Windows include directory or Linux vcpkg_installed")
    parser.add_argument("--cli",type=Path,help="Windows include directory containing CLI11 v2.4.2")
    parser.add_argument("--jobs",type=int,default=4)
    args = parser.parse_args()
    headers = args.headers.resolve()
    cli = (args.cli or headers).resolve()
    dest = args.directory.resolve()
    dest.mkdir()
    os.chdir(dest)
    if not subprocess.run(["git","rev-parse","--is-inside-work-tree"],capture_output=True).returncode:
        raise ValueError("Choose a new build directory outside any Git checkout")
    run(sys.executable, "-B", BASE/"export_source.py", "source")
    os.chdir("source")
    for patch in (BASE/"clock.patch",BASE/"region.patch",BASE/"prefix.patch",
                  HERE/"controls.patch",HERE/"veto.patch"):
        run("git","apply","--ignore-space-change",patch)
    pf = Path("benchmarks/pfbench")
    win = os.name == "nt"
    run("gcc","-std=gnu11","-O2","-DPFB_NO_SWPF","-I",pf,HERE/"access_trace.c",
        pf/"pfb_common.c","-lm","-o",dest/("access_trace.exe" if win else "access_trace"))
    os.chdir("champsim/source-linux")
    shutil.copytree("../modules","knobbed_modules")
    if not win:
        shutil.copytree(headers,"vcpkg_installed")
    run(sys.executable,"config.sh","--module-dir","knobbed_modules",BASE/"champsim_config_duel.json")
    if win:
        windows(headers,cli,args.jobs,dest)
    else:
        run("make",f"-j{args.jobs}","CXXFLAGS=-O1")
        shutil.copy2("bin/champsim_duel",dest/"prototype")


if __name__ == "__main__":
    build()
