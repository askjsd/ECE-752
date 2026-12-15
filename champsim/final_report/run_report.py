#!/usr/bin/env python3
"""Run everything the final report needs: static tuning per trace and cache, then every
configuration on every trace. Results land in results/ (one JSON per simulation, shared cache);
summarize.py turns them into tables and plots.

Configurations (L1D = EDP, L1I = next-N-line):
  off         no prefetching at all
  default     both prefetchers at their default settings, no tuning (the basic data path)
  static_l1d  static tuning of EDP only (global CARBS setting + per-load hints); L1I default
  static_l1i  static tuning of next-N-line only (global + per-code-chunk hints); L1D default
  static      both static results together
  dyn_l1d     the online set-dueling learner on EDP only (DUEL_LEARN=L1D)
  dyn_l1i     the learner on next-N-line only (DUEL_LEARN=L1I)
  dyn         the learner on both (DUEL_LEARN=1)
  static_dyn  static settings and hints, with the learner on top (it tunes the unhinted rest)

Two ways to do static tuning:
  --mode compiled (default, Linux): the hints are compiled into the program (static_compiled.py).
      Every setting CARBS tries is a new binary and a new trace. Every configuration of a benchmark
      runs on a trace of the same build layout: off, default and the learner on the base build
      (hint slots present, empty), the static ones on their tuned builds.
  --mode fixed: the original traces, with the static hints given to the simulator from a file
      (static_tuning.py). This is what run_report_windows.py uses, since tracing needs gcc and
      DynamoRIO.

  run_report.py [--jobs 20] [--only suite,suite] [--mode compiled|fixed]
"""
import argparse
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402

PY = sys.executable
CONFIGS = ["off", "default", "static_l1d", "static_l1i", "static", "dyn_l1d", "dyn_l1i", "dyn", "static_dyn"]
# Long traces get a smaller tuning budget (each simulation takes 10-20 minutes).
BUDGET = {"marathon": (12, 6)}
COMPILED_BUDGET = {"marathon": (8, 4)}  # every sample is a 200M-instruction DynamoRIO run (~15 min)
DEFAULT_BUDGET = (16, 8)

lock = threading.Lock()


def log(msg):
    with lock:
        print(msg, flush=True)


def static_env(tdir, which):
    env = {}
    for cache in (["l1d", "l1i"] if which == "both" else [which]):
        r = json.loads((tdir / f"static_{cache}.json").read_text())
        env.update({k: v for k, v in r["env"].items()})
        if r["hint_file"]:
            env["EDP_PC_HINTS" if cache == "l1d" else "NNL_PC_HINTS"] = r["hint_file"]
        if cache == "l1i":
            env["NNL_PC_GRAIN"] = r["grain"]
    return env


def config_env(cfg, tdir):
    return {
        "off": lambda: {"EDP_ENABLED": 0, "NNL_DEGREE": 0},
        "default": lambda: {},
        "static_l1d": lambda: static_env(tdir, "l1d"),
        "static_l1i": lambda: static_env(tdir, "l1i"),
        "static": lambda: static_env(tdir, "both"),
        "dyn_l1d": lambda: {"DUEL_LEARN": "L1D"},
        "dyn_l1i": lambda: {"DUEL_LEARN": "L1I"},
        "dyn": lambda: {"DUEL_LEARN": "1"},
        "static_dyn": lambda: dict(static_env(tdir, "both"), DUEL_LEARN="1"),
    }[cfg]()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jobs", type=int, default=20)
    ap.add_argument("--only", default="")
    ap.add_argument("--mode", choices=["compiled", "fixed"], default="compiled")
    a = ap.parse_args()
    if a.mode == "compiled":
        return main_compiled(a)

    entries = [t for t in common.traces() if not a.only or t[0] in a.only.split(",")]
    with ThreadPoolExecutor(a.jobs) as ex:  # trace lengths first (xz -dc each once)
        list(ex.map(lambda t: common.trace_length(t[2]), entries))
    entries.sort(key=lambda t: -common.trace_length(t[2]))  # longest first
    index = []
    for suite, name, path, rule in entries:
        warm, sim = rule(common.trace_length(path))
        index.append({"suite": suite, "name": name, "trace": str(path), "warmup": warm, "sim": sim})
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / "index.json").write_text(json.dumps(index, indent=1))

    ex = ThreadPoolExecutor(a.jobs)
    futures = []

    def sim(e, cfg):
        tdir = HERE / "results" / "static" / e["suite"] / e["name"]
        r = common.simulate(e["trace"], e["warmup"], e["sim"], config_env(cfg, tdir), tag=cfg)
        rec = {"suite": e["suite"], "name": e["name"], "config": cfg, "result": r}
        out = HERE / "results" / "eval" / e["suite"] / e["name"]
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{cfg}.json").write_text(json.dumps(rec))
        log(f"done {e['suite']}/{e['name']} {cfg}: {r['cycles'] if r else 'FAILED'}")

    def tune(e, cache, done):
        tdir = HERE / "results" / "static" / e["suite"] / e["name"]
        tdir.mkdir(parents=True, exist_ok=True)
        if not (tdir / f"static_{cache}.json").exists():
            g, r = BUDGET.get(e["suite"], DEFAULT_BUDGET)
            with open(tdir / f"tune_{cache}.log", "w") as f:
                subprocess.run([PY, str(HERE / "static_tuning.py"), "--trace", e["trace"], "--warmup", str(e["warmup"]),
                                "--sim", str(e["sim"]), "--cache", cache, "--out", str(tdir),
                                "--global-budget", str(g), "--refine-budget", str(r)], stdout=f, stderr=subprocess.STDOUT)
        log(f"tuned {e['suite']}/{e['name']} {cache}")
        with lock:
            done.add(cache)
            ready = {"l1d": ["static_l1d"], "l1i": ["static_l1i"]}[cache]
            if done == {"l1d", "l1i"}:
                ready += ["static", "static_dyn"]
        for cfg in ready:
            futures.append(ex.submit(sim, e, cfg))

    # tuning jobs first (they are the long sequential chains), then the independent configs
    for e in index:
        done = set()
        for cache in ("l1d", "l1i"):
            futures.append(ex.submit(tune, e, cache, done))
    for e in index:
        for cfg in ("off", "default", "dyn_l1d", "dyn_l1i", "dyn"):
            futures.append(ex.submit(sim, e, cfg))
    i = 0
    while i < len(futures):  # futures grows as tuning finishes
        futures[i].result()
        i += 1
    ex.shutdown()
    log("all done")


def main_compiled(a):
    import compiled
    import static_compiled

    entries = [t for t in common.traces() if not a.only or t[0] in a.only.split(",")]
    entries = [t for t in entries if compiled.recipe(t[0], t[1]) is not None]
    order = {"marathon": 0, "codewalk": 1, "flagbench": 2, "pfbench": 3}
    entries.sort(key=lambda t: order.get(t[0], 9))  # longest traces first
    root = HERE / "results"
    ex = ThreadPoolExecutor(a.jobs)
    futures = []
    index = []

    def record(e, cfg, r, trace):
        rec = {"suite": e["suite"], "name": e["name"], "config": cfg, "result": r, "trace": str(trace)}
        out = root / "eval" / e["suite"] / e["name"]
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{cfg}.json").write_text(json.dumps(rec))
        log(f"done {e['suite']}/{e['name']} {cfg}: {r['cycles'] if r else 'FAILED'}")

    def base_sim(e, prep, cfg):
        env = {"off": {"EDP_ENABLED": 0, "NNL_DEGREE": 0}, "default": {}, "dyn_l1d": {"DUEL_LEARN": "L1D"},
               "dyn_l1i": {"DUEL_LEARN": "L1I"}, "dyn": {"DUEL_LEARN": "1"}}[cfg]
        r = common.simulate(prep["base_trace"], prep["warmup"], prep["sim"], env, tag=cfg)
        record(e, cfg, r, prep["base_trace"])

    def static_sim(e, prep, tdir, cfg):
        parts = {"static_l1d": ["l1d"], "static_l1i": ["l1i"], "static": ["l1d", "l1i"],
                 "static_dyn": ["l1d", "l1i"]}[cfg]
        res = {c: json.loads((tdir / f"static_{c}.json").read_text()) for c in parts}
        spec = static_compiled.static_spec(prep, res)
        t = compiled.build_and_trace(prep["recipe"], spec)
        env = {"DUEL_LEARN": "1"} if cfg == "static_dyn" else {}
        r = common.simulate(t, prep["warmup"], prep["sim"], env, tag=cfg)
        record(e, cfg, r, t)

    def tune(e, prep, tdir, cache, done):
        if not (tdir / f"static_{cache}.json").exists():
            g, rb = COMPILED_BUDGET.get(e["suite"], DEFAULT_BUDGET)
            with open(tdir / f"tune_{cache}.log", "w") as f:
                subprocess.run([PY, str(HERE / "static_compiled.py"), "--suite", e["suite"], "--name", e["name"],
                                "--cache", cache, "--out", str(tdir), "--global-budget", str(g),
                                "--refine-budget", str(rb)], stdout=f, stderr=subprocess.STDOUT)
        ok = (tdir / f"static_{cache}.json").exists()
        log(f"tuned {e['suite']}/{e['name']} {cache}" + ("" if ok else " FAILED, see " + str(tdir / f"tune_{cache}.log")))
        with lock:
            done.add(cache)
            ready = {"l1d": ["static_l1d"], "l1i": ["static_l1i"]}[cache] if ok else []
            if done == {"l1d", "l1i"} and all((tdir / f"static_{c}.json").exists() for c in ("l1d", "l1i")):
                ready += ["static", "static_dyn"]
        for cfg in ready:
            futures.append(ex.submit(static_sim, e, prep, tdir, cfg))

    def prepare(e):
        tdir = root / "static" / e["suite"] / e["name"]
        tdir.mkdir(parents=True, exist_ok=True)
        if not (tdir / "prep.json").exists():
            with open(tdir / "prep.log", "w") as f:
                subprocess.run([PY, str(HERE / "static_compiled.py"), "--suite", e["suite"], "--name", e["name"],
                                "--cache", "prep", "--out", str(tdir)], stdout=f, stderr=subprocess.STDOUT)
        if not (tdir / "prep.json").exists():
            log(f"prepare {e['suite']}/{e['name']} FAILED, see {tdir / 'prep.log'}")
            return
        prep = json.loads((tdir / "prep.json").read_text())
        with lock:
            index.append({"suite": e["suite"], "name": e["name"], "trace": prep["base_trace"],
                          "warmup": prep["warmup"], "sim": prep["sim"]})
        log(f"prepared {e['suite']}/{e['name']}")
        done = set()
        for cache in ("l1d", "l1i"):
            futures.append(ex.submit(tune, e, prep, tdir, cache, done))
        for cfg in ("off", "default", "dyn_l1d", "dyn_l1i", "dyn"):
            futures.append(ex.submit(base_sim, e, prep, cfg))

    # The shared pfbench build first, once, so parallel jobs do not all make it.
    for s in {t[0] for t in entries}:
        first = next(t for t in entries if t[0] == s)
        compiled.asm_files(compiled.recipe(first[0], first[1]))
    for suite, name, _, _ in entries:
        futures.append(ex.submit(prepare, {"suite": suite, "name": name}))
    i = 0
    while i < len(futures):
        futures[i].result()
        i += 1
    ex.shutdown()
    root.mkdir(exist_ok=True)
    (root / "index.json").write_text(json.dumps(index, indent=1))
    log("all done")


if __name__ == "__main__":
    main()
