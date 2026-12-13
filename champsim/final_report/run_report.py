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

  run_report.py [--jobs 20] [--only suite,suite]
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
    a = ap.parse_args()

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


if __name__ == "__main__":
    main()
