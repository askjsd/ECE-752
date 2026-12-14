"""Matched EDP controls. Run with Python 3.11+ from a new output directory."""
import argparse
import csv

import json
import lzma
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

HERE = Path(__file__).resolve().parent
BENCH = Path(os.environ.get("EDP_BASE", HERE.parent)).resolve()
sys.path.insert(0, str(BENCH))
from suite import CLOCK_ENV, check_clock, many, marks, parse, pool, sha, table

DEFAULT = (16, 50)
LONG = marks + [900000, 1200000]
REGIONS = {"bursts": 0x410000, "pollute": 0x420000}
ENTRY = re.compile(r"^\[region\] pc=(\d+) id=(\d+) retired=(\d+) learn=(\d) enabled=1 cap=(\d+) fill=(\d+)$", re.M)
BOUNDARY = re.compile(r"^\[boundary\] n=(\d+) retired=(\d+) cycles=(\d+) time_ps=(\d+)$", re.M)
ARMS = ("static", "cap", "fill", "both")


def simulate(name, trace, count, mode, regions=(), initial=DEFAULT, dvfs=False):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CHAMPSIM_", "DUEL_", "NNL_", "EDP_"))}
    settings = dict(EDP_ENABLED="1", DUEL_KNOBS_L1D="1", DUEL_SCORE="misses",
                    DUEL_VERBOSE="1", NNL_DEGREE="1", NNL_DISTANCE="1",
                    EDP_MAX_REQUESTS_PER_TARGET=str(initial[0]),
                    EDP_L1_FILL_THRESHOLD_PERCENT=str(initial[1]),
                    DUEL_LEARN="L1D" if mode in ("cap", "both") else "0",
                    EDP_LEARN_FILL=str(int(mode == "fill")),
                    EDP_LEARN_CAP_AND_FILL=str(int(mode == "both")))
    if dvfs:
        settings.update(CLOCK_ENV)
    if name.endswith("-veto"):
        settings["EDP_BENCH_VETO_FIRST"] = "1"
    if name.endswith("-reseed"):
        settings["EDP_BENCH_RESEED"] = "1"
    if regions:
        path = Path("logs", name + ".map")
        path.write_text("".join("%d %d %d %d\n" % row for row in sorted(regions)))
        settings["EDP_REGION_MAP"] = str(path)
    argv = [str(SIM), "--warmup-instructions", "2048", "--simulation-instructions", str(count), trace]
    log = Path("logs", name + ".log")
    log.with_suffix(".json").write_text(json.dumps([["prototype", *argv[1:]], settings], indent=2))
    with log.open("wb") as output:
        subprocess.run(argv, stdout=output, stderr=subprocess.STDOUT, env={**env, **settings}, check=True)
    print("completed", name, flush=True)


def inspect(name, targets, scheduled=False):
    log = Path("logs", name + ".log")
    text = log.read_text()
    command, config = json.loads(log.with_suffix(".json").read_text())
    result = parse(text, include_clock=True)
    check_clock(text, result, scheduled)
    assert result["trace"] == command[-1]
    assert result["instructions_requested"] == targets[-1] == int(command[4])
    assert targets[-1] <= result["instructions"] <= targets[-1]+3
    assert 2048 <= result["warmup_retired"] <= 2051
    assert "Reached end of trace" not in text
    points = {t: {} for t in targets}
    for target, retired, cycles, time in map(lambda row: tuple(map(int, row)), BOUNDARY.findall(text)):
        if target in points:
            assert target-512 < retired <= target
            assert 250*cycles <= time <= 500*cycles if scheduled else time == 500*cycles
            points[target][retired] = time
    assert all(points.values())
    entries = [tuple(map(int, m)) for m in ENTRY.findall(text)]
    return result, entries, points, text, config


def compare(names, targets, scheduled=False):
    runs = [inspect(n, targets, scheduled) for n in names]
    assert len({(row[0]["trace"], row[0]["warmup_retired"]) for row in runs}) == 1
    assert len({row[1][0][:3] for row in runs}) == 1, names
    for target in targets:
        counts = set.intersection(*(set(row[2][target]) for row in runs))
        if not counts:
            raise ValueError(f"No shared cycle boundary for {names} near {target}")
        retired = max(counts)
        yield target, retired, [row[2][target][retired] for row in runs], runs


def gather_inputs():
    with (BENCH/"restart-results/entries.csv").open() as f:
        return [r for r in csv.DictReader(f) if r["kernel"] == "gather"]


def ablate():
    jobs = []
    with zipfile.ZipFile(BENCH/"restart-results/evidence.zip") as extra:
        for item in gather_inputs():
            case = item["case"]
            trace = f"test-{case}.champsim"
            if case == "gather":
                compressed = (BENCH/"inputs"/(trace+".xz")).read_bytes()
            else:
                compressed = extra.read("extra-traces/"+trace+".xz")
            Path(trace).write_bytes(lzma.decompress(compressed))
            assert sha(trace) == item["trace_sha256"]
            lo = int(item["region_id"],16)
            region, = [tuple(map(int, line.split())) for line in (BENCH/"results/test.map").read_text().splitlines()
                       if int(line.split()[0]) == lo]
            assert region[2:] == (4,100)
            for policy in ("fixed","dvfs"):
                for arm in ARMS:
                    jobs.append((f"{policy}-{case}-{arm}",trace,600000,arm,[region],DEFAULT,policy=="dvfs"))
    many(simulate, jobs, JOBS)


def verify_ablation():
    rows = []
    events = []
    for policy, folder in (("fixed","restart-results"), ("dvfs","restart-dvfs")):
        with (BENCH/folder/"matched.csv").open() as f:
            reference = {(r["case"],int(r["target"])): r for r in csv.DictReader(f)}
        for item in gather_inputs():
            case = item["case"]
            names = [f"{policy}-{case}-{a}" for a in ARMS]
            for target, count, times, runs in compare(names,marks,policy=="dvfs"):
                ref = reference[case,target]
                assert runs[-1][2][target][int(ref["matched_retired"])] == int(ref["hinted_ps"])
                row = dict(clock=policy, case=case, target=target, matched_retired=count)
                row.update({arm+"_ps": t for arm,t in zip(ARMS,times)})
                row.update({arm+"_vs_static_pct": round(100*(t/times[0]-1),5) for arm,t in zip(ARMS[1:],times[1:])})
                rows.append(row)
            for arm,(result,entries,_,text,config) in zip(ARMS,runs):
                entry, = entries
                assert entry[4:] == (4,100) and entry[0] == int(item["load_pc"],16)
                assert entry[3] == int(arm in ("cap","both"))
                assert config["DUEL_KNOBS_L1D"] == "1"
                assert ("[edp fill]" in text) == (arm in ("fill","both"))
                assert ("[edp cap+fill]" in text) == (arm == "both")
                if arm == "cap":
                    epochs = re.findall(r"^\[set_duel .*?\] epoch \d+ retired=.*$", text, re.M)
                    assert epochs and all(set(re.findall(r"l1_fill=(\d+)", line)) == {"100"} for line in epochs)
                for line in text.splitlines():
                    if line.startswith("[edp fill]") or re.search(r" epoch \d+ retired=", line):
                        events.append(dict(clock=policy,case=case,mode=arm,event=line))
    table("ablation.csv",rows)
    table("events.csv",events)
    print("Verified four arms on four gather inputs under two clock policies")



TRAIN_SEEDS = (11, 23)
TEST_SEEDS = (37, 53)


def make_trace(generator, kernel, seed):
    trace = f"{kernel}-{seed}.champsim"
    subprocess.run([generator, kernel, str(seed), trace], check=True)
    assert Path(trace).stat().st_size >= (LONG[-1]+35000)*64
    return dict(kernel=kernel, seed=seed, trace=trace, sha256=sha(trace))


def run_profiles(generator):
    inputs = [make_trace(generator,k,s) for k in REGIONS for s in TRAIN_SEEDS+TEST_SEEDS]
    assert len({r["sha256"] for r in inputs}) == len(inputs)
    table("inputs.csv", inputs)
    jobs = []
    for k in REGIONS:
        for seed in TRAIN_SEEDS:
            for cap,fill in pool:
                jobs.append((f"train-{k}-{seed}-{cap}-{fill}",f"{k}-{seed}.champsim",
                             200000,"static",(),(cap,fill)))
    many(simulate, jobs, JOBS)


def profiles():
    selected = {}
    rows = []
    for kernel in REGIONS:
        for seed in TRAIN_SEEDS:
            group = []
            for cap,fill in pool:
                name = f"train-{kernel}-{seed}-{cap}-{fill}"
                result, entries, _, _, config = inspect(name,[200000])
                assert not entries and config["DUEL_LEARN"] == "0"
                assert result["trace"] == f"{kernel}-{seed}.champsim"
                assert int(config["EDP_MAX_REQUESTS_PER_TARGET"]) == cap
                assert int(config["EDP_L1_FILL_THRESHOLD_PERCENT"]) == fill
                group.append(dict(kernel=kernel,seed=seed,cap=cap,fill=fill,
                                  retired=result["instructions"],time_ps=result["time_ps"],
                                  ps_per_instruction=result["ps_per_instruction"]))
            best = min(group, key=lambda row: row["ps_per_instruction"])
            selected[kernel,seed] = best["cap"], best["fill"]
            for row in group:
                row["selected"] = int(row is best)
            rows.extend(group)
    table("training.csv",rows)
    return selected


def run_transfer():
    decisions = profiles()
    jobs = []
    for kernel,lo in REGIONS.items():
        for seed in TEST_SEEDS:
            for label,knobs in [("default",DEFAULT)]+[(f"profile{s}",decisions[kernel,s]) for s in TRAIN_SEEDS]:
                case = f"{kernel}-{seed}"
                jobs.append((f"{case}-{label}",case+".champsim",LONG[-1],"both",[(lo,lo+256,*knobs)]))
    many(simulate, jobs, JOBS)


def verify_transfer():
    decisions = profiles()
    rows = []
    for kernel,lo in REGIONS.items():
        for seed in TEST_SEEDS:
            case = f"{kernel}-{seed}"
            for training in TRAIN_SEEDS:
                cap,fill = decisions[kernel,training]
                names = [case+"-default",case+f"-profile{training}"]
                for target,retired,times,runs in compare(names,LONG):
                    for run,knobs in zip(runs,(DEFAULT,(cap,fill))):
                        result,entries,_,raw,config = run
                        entry, = entries
                        assert entry[1] == lo and lo <= entry[0] < lo+256
                        assert entry[3:] == (1,*knobs)
                        assert result["trace"] == case+".champsim"
                        assert config["EDP_LEARN_CAP_AND_FILL"] == "1"
                        assert f"region {lo} hint" in raw
                    if (cap,fill) == DEFAULT:
                        assert times[0] == times[1]
                    rows.append(dict(kernel=kernel,training_seed=training,test_seed=seed,
                                     cap=cap,fill=fill,target=target,matched_retired=retired,
                                     default_ps=times[0],hint_ps=times[1],
                                     change_pct=round(100*(times[1]/times[0]-1),5)))
    table("transfer.csv",rows)
    print("Verified 2 kernels x 2 training profiles x 2 test inputs x 10 checkpoints")


def run_regions(generator):
    jobs = []
    for seed in TEST_SEEDS:
        trace = make_trace(generator, "aba", seed)["trace"]
        for arm in ("restore", "reseed"):
            regions = [(0x410000, 0x410100, 16, 100), (0x420000, 0x420100, 4, 0)]
            jobs.append((f"aba-{seed}-{arm}", trace, LONG[-1], "both", regions))
    many(simulate, jobs, JOBS)


def verify_regions():
    rows = []
    transitions = []
    a, b = REGIONS.values()
    for seed in TEST_SEEDS:
        names = [f"aba-{seed}-{arm}" for arm in ("restore", "reseed")]
        for target, retired, times, runs in compare(names, LONG):
            if target <= 600000:
                assert times[0] == times[1]
            rows.append(dict(seed=seed, target=target, matched_retired=retired,
                             restore_ps=times[0], reseed_ps=times[1],
                             restore_vs_reseed_pct=round(100*(times[0]/times[1]-1), 5)))
        assert [x[:4] for x in runs[0][1]] == [x[:4] for x in runs[1][1]]
        saved = []
        for i, (result, entries, _, text, config) in enumerate(runs):
            assert result["trace"] == f"aba-{seed}.champsim"
            assert config.get("EDP_BENCH_RESEED", "0") == str(i)
            assert config["EDP_LEARN_CAP_AND_FILL"] == "1"
            assert [r[1] for r in entries] == [a, b, a]
            assert all(r[1] <= r[0] < r[1]+256 and r[3] == 1 for r in entries)
            assert entries[0][4:] == (16, 100) and entries[1][4:] == (4, 0)
            assert all(abs(r[2]-expected) <= 128 for r,expected in zip(entries,(2048,400000,800020)))
            leaves = [tuple(map(int, m)) for m in re.findall(
                r"^\[leave\] id=(\d+) cap=(\d+) fill=(\d+)$", text, re.M)]
            assert [r[0] for r in leaves] == [a, b]
            saved.append(leaves)
            assert leaves[0][1:] != entries[0][4:] and leaves[0][1:] != leaves[1][1:]
            assert re.findall(r"^\[reseed\] id=(\d+)$", text, re.M) == [str(a)]*i
            assert entries[2][4:] == (entries[0][4:] if i else leaves[0][1:])
            for j,entry in enumerate(entries):
                transitions.append(dict(seed=seed, mode=("restore","reseed")[i],
                                        visit=("A1","B","A2")[j], retired=entry[2],
                                        pc=hex(entry[0]), region=hex(entry[1]),
                                        entry_cap=entry[4], entry_fill=entry[5],
                                        exit_cap=leaves[j][1] if j<2 else "",
                                        exit_fill=leaves[j][2] if j<2 else ""))
        assert saved[0] == saved[1]
    table("regions.csv", rows)
    table("transitions.csv", transitions)
    print("Verified saved and reset configurations on both A-B-A inputs")


def retrain():
    jobs = [(f"retrain-{seed}-{c}-{f}",f"test-gather-{seed}.champsim",200000,"static",(),(c,f))
            for seed in (53,101) for c,f in pool]
    many(simulate, jobs, JOBS)


def retrained():
    choices = {}
    data = []
    for seed in (53,101):
        group = []
        for c,f in pool:
            result, entries, _, _, config = inspect(f"retrain-{seed}-{c}-{f}",[200000])
            assert result["trace"] == f"test-gather-{seed}.champsim"
            assert not entries and config["DUEL_LEARN"] == "0"
            assert (int(config["EDP_MAX_REQUESTS_PER_TARGET"]),
                    int(config["EDP_L1_FILL_THRESHOLD_PERCENT"])) == (c,f)
            group.append(dict(seed=seed,cap=c,fill=f,retired=result["instructions"],
                              time_ps=result["time_ps"],ps_per_instruction=result["ps_per_instruction"]))
        winner = min(group,key=lambda x:x["ps_per_instruction"])
        choices[seed] = winner["cap"],winner["fill"]
        for row in group:
            row["selected"] = int(row is winner)
        data.extend(group)
    table("retrain.csv",data)
    return choices


def controls():
    choices = retrained()
    jobs = []
    for item in gather_inputs():
        case = item["case"]
        region, = [tuple(map(int, line.split()[:2])) for line in (BENCH/"results/test.map").read_text().splitlines()
                   if int(line.split()[0]) == int(item["region_id"],16)]
        args = [("veto",(4,100))]
        if int(item["seed"]) not in choices:
            args += [("default",DEFAULT)] + [(f"from{s}",pair) for s,pair in choices.items()]
        for policy in ("fixed","dvfs"):
            for label,knobs in args:
                jobs.append((f"{policy}-{case}-{label}",f"test-{case}.champsim",600000,"both",
                             [(*region,*knobs)],DEFAULT,policy=="dvfs"))
    many(simulate, jobs, JOBS)



def verify_controls():
    choices = retrained()
    transfer = []
    veto = []
    for policy, folder in (("fixed","restart-results"),("dvfs","restart-dvfs")):
        with (BENCH/folder/"matched.csv").open() as f:
            reference = {(r["case"],int(r["target"])): r for r in csv.DictReader(f)}
        for item in gather_inputs():
            case = item["case"]
            prefix = f"{policy}-{case}-"
            names = [prefix+x for x in ("static","both","veto")]
            for target, count, times, runs in compare(names, marks, policy=="dvfs"):
                if target <= 100000:
                    assert times[1] == times[2]
                veto.append(dict(clock=policy,case=case,target=target,matched_retired=count,
                                 static_ps=times[0],both_ps=times[1],veto_ps=times[2],
                                 veto_vs_both_pct=round(100*(times[2]/times[1]-1),5),
                                 veto_vs_static_pct=round(100*(times[2]/times[0]-1),5)))
            control, intervention = runs[1:]
            assert control[1] == intervention[1]
            assert intervention[4] == {**control[4], "EDP_BENCH_VETO_FIRST":"1", "EDP_REGION_MAP":intervention[4]["EDP_REGION_MAP"]}
            assert Path("logs",prefix+"veto.map").read_text() == Path("logs",prefix+"both.map").read_text()
            when, = re.findall(r"^\[veto\] retired=(\d+) baseline=100 candidate=0$", intervention[3],re.M)
            for run, verdict in ((control,"true"),(intervention,"false")):
                assert f"[edp fill] retired={when} baseline=100 candidate=0 accepted={verdict}" in run[3]
            if int(item["seed"]) in choices:
                continue
            names = [prefix+"default"]+[prefix+f"from{s}" for s in choices]
            for target, count, times, runs in compare(names,marks,policy=="dvfs"):
                ref = reference[case,target]
                assert runs[0][2][target][int(ref["matched_retired"])] == int(ref["default_ps"])
                for run,knobs in zip(runs,[DEFAULT,*choices.values()]):
                    entry, = run[1]
                    assert entry[3:] == (1,*knobs) and entry[0] == int(item["load_pc"],16)
                    assert run[4]["EDP_LEARN_CAP_AND_FILL"] == "1"
                    if knobs == (4,100):
                        assert run[2][target] == control[2][target]
                for (train,(cap,fill)),value in zip(choices.items(),times[1:]):
                    transfer.append(dict(clock=policy,training_seed=train,test_seed=item["seed"],
                                         data_lines=item["data_lines"],cap=cap,fill=fill,target=target,
                                         matched_retired=count,default_ps=times[0],hint_ps=value,
                                         change_pct=round(100*(value/times[0]-1),5)))
    table("gather_transfer.csv",transfer)
    table("veto.csv",veto)
    print("Verified recorded-trace profile transfer and first-decision intervention")



def validate():
    assert len(list(Path("logs").glob("*.log"))) == 104
    for log in Path("logs").glob("*.log"):
        args, cfg = json.loads(log.with_suffix(".json").read_text())
        assert args[1:4] == ["--warmup-instructions","2048","--simulation-instructions"]
        if "EDP_REGION_MAP" in cfg:
            path = log.with_suffix(".map")
            assert cfg["EDP_REGION_MAP"].replace("\\","/") == path.as_posix()
            assert path.is_file()
    verify_ablation()
    verify_transfer()
    verify_regions()
    verify_controls()


def archive(destination, simulator, generator, second=None):
    destination.mkdir()
    inputs = [dict(trace=p.name, instructions=p.stat().st_size//64, sha256=sha(p))
              for p in sorted(Path(".").glob("*.champsim"))]
    assert len(inputs) == 14 and len({row["sha256"] for row in inputs}) == 14
    table("traces.csv",inputs)
    tools = {"base_simulator":sha(simulator),"generator":sha(generator),
             "controls_simulator":sha(second or simulator)}
    (destination/"binaries.json").write_text(json.dumps(tools,indent=2)+"\n",newline="\n")
    for path in Path(".").glob("*.csv"):
        shutil.copyfile(path,destination/path.name)
    with zipfile.ZipFile(destination/"evidence.zip","w",zipfile.ZIP_DEFLATED,compresslevel=9) as z:
        for path in sorted(Path("logs").glob("*")):
            assert path.suffix in (".json",".log",".map")
            z.write(path,path.as_posix())
    with (destination/"SHA256SUMS").open("w",newline="\n") as f:
        for path in sorted(destination.iterdir()):
            if path.name != "SHA256SUMS":
                f.write(sha(path)+"  "+path.name+"\n")


def read_table(path):
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def verify(folder):
    import tempfile
    import contextlib
    for row in (folder/"SHA256SUMS").read_text().splitlines():
        digest,name = row.split("  ",1)
        assert sha(folder/name) == digest, name
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        with zipfile.ZipFile(folder/"evidence.zip") as z:
            for name in z.namelist():
                if not re.fullmatch(r"logs/[\w-]+\.(log|json|map)",name):
                    raise ValueError(name)
                z.extract(name)
        validate()
        for path in Path(".").glob("*.csv"):
            assert read_table(path) == read_table(folder/path.name),path.name
        traces = {r["trace"]:r["sha256"] for r in read_table(folder/"traces.csv")}
        assert len(traces) == len(set(traces.values())) == 14
        for r in gather_inputs():
            assert traces["test-"+r["case"]+".champsim"] == r["trace_sha256"]
        for r in read_table(folder/"inputs.csv"):
            assert traces[r["trace"]] == r["sha256"]
        assert set(traces) == {json.loads(p.read_text())[0][-1] for p in Path("logs").glob("*.json")}
    print("Archive and regenerated tables verified for all 104 simulations")


def main():
    global SIM, JOBS
    if not __debug__:
        raise SystemExit("Use Python without -O. Assertions are part of the checks.")
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action",required=True)
    checker = actions.add_parser("verify")
    checker.add_argument("results",type=Path,nargs="?",default=HERE/"results")
    runner = actions.add_parser("run")
    runner.add_argument("build",type=Path)
    runner.add_argument("output",type=Path)
    runner.add_argument("--jobs",type=int,default=4)
    args = parser.parse_args()
    if args.action == "verify":
        verify(args.results.resolve())
        return
    suffix = ".exe" if os.name == "nt" else ""
    SIM = args.build.resolve()/("prototype"+suffix)
    generator = args.build.resolve()/("access_trace"+suffix)
    JOBS = args.jobs
    assert SIM.is_file() and generator.is_file() and JOBS > 0
    args.output.mkdir()
    os.chdir(args.output)
    Path("logs").mkdir()
    ablate()
    retrain()
    controls()
    run_profiles(generator)
    run_transfer()
    run_regions(generator)
    validate()
    archive(Path("results"),SIM,generator)
    verify(Path("results").resolve())


if __name__ == "__main__":
    main()
