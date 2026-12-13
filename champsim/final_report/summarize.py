#!/usr/bin/env python3
"""Turn results/ into the final report's tables (results/summary.json, results/*.csv) and plots
(plots/*.png). Run after run_report.py and run_clock.py; safe to run on partial results.

Speedup = cycles of the reference / cycles of the configuration, on the same instructions.
Averages are geometric means. MPKI = demand load misses per 1000 instructions.
"""
import csv
import json
import math
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

HERE = Path(__file__).resolve().parent
RES = HERE / "results"
PLOTS = HERE / "plots"
SUITES = ["pfbench", "flagbench", "codewalk", "marathon"]
CONFIGS = ["off", "default", "static_l1d", "static_l1i", "static", "dyn_l1d", "dyn_l1i", "dyn", "static_dyn"]
LABEL = {"off": "No prefetching", "default": "Default (untuned)", "static": "Static", "dyn": "Dynamic",
         "static_dyn": "Static + dynamic", "static_l1d": "Static", "static_l1i": "Static",
         "dyn_l1d": "Dynamic", "dyn_l1i": "Dynamic"}
# reference palette, categorical slots 1-4 in fixed order (see the dataviz skill)
C = {"default": "#257de0", "static": "#f47230", "dyn": "#00b894", "static_dyn": "#f2a600"}
SUITE_MARK = {"pfbench": "o", "flagbench": "s", "codewalk": "^", "marathon": "D"}
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"
L1I_MIN_MPKI = 0.5


def gmean(xs):
    xs = [x for x in xs if x and x > 0]
    return math.exp(sum(map(math.log, xs)) / len(xs)) if xs else float("nan")


def load():
    rows = defaultdict(dict)
    for f in RES.glob("eval/*/*/*.json"):
        r = json.loads(f.read_text())
        if r["result"]:
            rows[(r["suite"], r["name"])][r["config"]] = r["result"]
    static = {}
    for f in RES.glob("static/*/*/static_*.json"):
        r = json.loads(f.read_text())
        static[(f.parent.parent.name, f.parent.name, r["cache"])] = r
    return rows, static


def mpki(r, cache):
    return 1000.0 * r[cache + "_miss"] / max(1, r["instructions"])


def style(ax, ylabel):
    ax.set_ylabel(ylabel, color=TEXT2)
    ax.spines[["top", "right"]].set_visible(False)
    ax.spines[["left", "bottom"]].set_color(GRID)
    ax.tick_params(colors=TEXT2)
    ax.yaxis.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def bars(ax, groups, series, values, fmt="{:+.0f}%"):
    """values[(group, series)] = percent; thin bars with a 2px gap, direct labels on top."""
    n = len(series)
    w = 0.8 / n
    for i, s in enumerate(series):
        xs = [g + (i - (n - 1) / 2) * w for g in range(len(groups))]
        ys = [values.get((grp, s), float("nan")) for grp in groups]
        b = ax.bar(xs, ys, w * 0.92, color=C[s.split("_l1")[0]], label=LABEL[s], edgecolor="white", linewidth=1)
        for rect, y in zip(b, ys):
            if not math.isnan(y):
                ax.annotate(fmt.format(y), (rect.get_x() + rect.get_width() / 2, max(y, 0)), xytext=(0, 2),
                            textcoords="offset points", ha="center", va="bottom", fontsize=7, color=TEXT2)
    ax.set_xticks(range(len(groups)))
    ax.set_xticklabels(groups, color=TEXT)
    ax.axhline(0, color=TEXT2, linewidth=0.8)


def main():
    rows, static = load()
    PLOTS.mkdir(exist_ok=True)
    complete = {k: v for k, v in rows.items() if all(c in v for c in CONFIGS)}
    summary = {"traces_complete": len(complete), "traces_seen": len(rows)}

    # ---- per-trace table ----
    per_trace = []
    for (suite, name), v in sorted(complete.items()):
        off, dft = v["off"]["cycles"], v["default"]["cycles"]
        rec = {"suite": suite, "name": name, "instructions": v["off"]["instructions"],
               "l1d_mpki_off": mpki(v["off"], "l1d"), "l1i_mpki_off": mpki(v["off"], "l1i")}
        for c in CONFIGS:
            rec[f"speedup_{c}"] = off / v[c]["cycles"]
            rec[f"vs_default_{c}"] = dft / v[c]["cycles"]
            rec[f"l1d_mpki_{c}"] = mpki(v[c], "l1d")
            rec[f"l1i_mpki_{c}"] = mpki(v[c], "l1i")
        for cache in ("l1d", "l1i"):
            s = static.get((suite, name, cache))
            if s:
                rec[f"static_{cache}_setting"] = ",".join(f"{k}={x}" for k, x in s["global_cfg"].items())
                rec[f"static_{cache}_hints"] = len(s["hints"])
                rec[f"static_{cache}_sims"] = s["sims"]
                rec[f"static_{cache}_tuned"] = s["tuned"]
            rec[f"dyn_{cache}_final"] = v["dyn"]["learn"].get(cache.upper(), "")
        per_trace.append(rec)
    if per_trace:
        with open(RES / "per_trace.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=sorted({k for r in per_trace for k in r}, key=lambda k: (k not in ("suite", "name"), k)))
            w.writeheader()
            w.writerows(per_trace)

    def agg(subset, key):
        return gmean([r[key] for r in subset])

    groups = {s: [r for r in per_trace if r["suite"] == s] for s in SUITES}
    groups = {k: g for k, g in groups.items() if g}
    groups["all"] = per_trace
    l1i_set = [r for r in per_trace if r["l1i_mpki_off"] >= L1I_MIN_MPKI]
    table = {}
    for gname, g in groups.items():
        table[gname] = {"n": len(g)}
        for c in CONFIGS:
            table[gname][c] = {"speedup": agg(g, f"speedup_{c}"), "vs_default": agg(g, f"vs_default_{c}"),
                               "worst_vs_default": min((r[f"vs_default_{c}"] for r in g), default=float("nan")),
                               "l1d_mpki": sum(r[f"l1d_mpki_{c}"] for r in g) / len(g),
                               "l1i_mpki": sum(r[f"l1i_mpki_{c}"] for r in g) / len(g)}
    table["l1i_missing"] = {"n": len(l1i_set), "names": [r["suite"] + "/" + r["name"] for r in l1i_set]}
    for c in CONFIGS:
        if l1i_set:
            table["l1i_missing"][c] = {"speedup": agg(l1i_set, f"speedup_{c}"), "vs_default": agg(l1i_set, f"vs_default_{c}"),
                                       "l1i_mpki": sum(r[f"l1i_mpki_{c}"] for r in l1i_set) / len(l1i_set)}
    # static vs dynamic head to head, per trace
    h2h = {}
    for gname, g in groups.items():
        sw = sum(r["speedup_static"] > r["speedup_dyn"] * 1.005 for r in g)
        dw = sum(r["speedup_dyn"] > r["speedup_static"] * 1.005 for r in g)
        h2h[gname] = {"static_wins": sw, "dynamic_wins": dw, "ties": len(g) - sw - dw}
    summary.update(groups=table, head_to_head=h2h)
    summary["tuning_sims"] = {c: sum(r.get(f"static_{c}_sims", 0) for r in per_trace) for c in ("l1d", "l1i")}

    if per_trace:
        gl = list(groups)
        pct = lambda x: 100 * (x - 1)  # noqa: E731
        # 1. overall speedup over no prefetching
        fig, ax = plt.subplots(figsize=(9, 4))
        series = ["default", "static", "dyn", "static_dyn"]
        bars(ax, [f"{g}\n({table[g]['n']})" for g in gl], series,
             {(f"{g}\n({table[g]['n']})", s): pct(table[g][s]["speedup"]) for g in gl for s in series})
        style(ax, "Speedup over no prefetching, geomean (%)")
        ax.legend(frameon=False, ncol=4, loc="upper left", bbox_to_anchor=(0, 1.12), labelcolor=TEXT)
        fig.tight_layout()
        fig.savefig(PLOTS / "overall_speedup.png", dpi=160)
        plt.close(fig)

        # 2./3. per cache: L1D (EDP) and L1I (next-N-line), each tuned alone
        for cache, title, subset_groups in (
                ("l1d", "L1D, Entangling data prefetcher (EDP)", {g: groups[g] for g in gl}),
                ("l1i", "L1I, next-N-line", {**{g: [r for r in groups[g] if r["l1i_mpki_off"] >= L1I_MIN_MPKI] for g in gl}})):
            subset_groups = {g: s for g, s in subset_groups.items() if s}
            fig, ax = plt.subplots(figsize=(9, 4))
            ser = ["default", f"static_{cache}", f"dyn_{cache}"]
            labels = [f"{g}\n({len(s)})" for g, s in subset_groups.items()]
            vals = {}
            for lab, (g, s) in zip(labels, subset_groups.items()):
                for x in ser:
                    vals[(lab, x)] = pct(agg(s, f"speedup_{x}"))
            bars(ax, labels, ser, vals)
            style(ax, "Speedup over no prefetching, geomean (%)")
            ax.set_title(title + ("" if cache == "l1d" else f" (traces with ≥{L1I_MIN_MPKI} L1I MPKI)"),
                         color=TEXT, loc="left", fontsize=10)
            ax.set_ylim(top=ax.get_ylim()[1] * 1.18)  # headroom so the legend clears the bars
            ax.legend(frameon=False, ncol=3, loc="upper right", labelcolor=TEXT)
            fig.tight_layout()
            fig.savefig(PLOTS / f"per_cache_{cache}.png", dpi=160)
            plt.close(fig)

        # 4. static vs dynamic, per trace, relative to the default settings
        fig, ax = plt.subplots(figsize=(5.5, 5.5))
        lo, hi = 1e9, -1e9
        for s in SUITES:
            g = [r for r in per_trace if r["suite"] == s]
            if not g:
                continue
            xs = [pct(r["vs_default_static"]) for r in g]
            ys = [pct(r["vs_default_dyn"]) for r in g]
            lo, hi = min(lo, *xs, *ys), max(hi, *xs, *ys)
            ax.scatter(xs, ys, s=36, marker=SUITE_MARK[s], facecolor="none", edgecolor=TEXT, linewidth=1, label=s)
        pad = 0.05 * (hi - lo + 1)
        ax.plot([lo - pad, hi + pad], [lo - pad, hi + pad], color=TEXT2, linewidth=0.8, linestyle="--")
        ax.text(hi, lo, "static better ↘", ha="right", va="bottom", color=TEXT2, fontsize=8)
        ax.text(lo, hi, "↖ dynamic better", ha="left", va="top", color=TEXT2, fontsize=8)
        style(ax, "Dynamic: speedup over default (%)")
        ax.set_xlabel("Static: speedup over default (%)", color=TEXT2)
        ax.xaxis.grid(True, color=GRID, linewidth=0.8)
        ax.legend(frameon=False, labelcolor=TEXT, loc="center right")
        fig.tight_layout()
        fig.savefig(PLOTS / "static_vs_dynamic.png", dpi=160)
        plt.close(fig)

        # 5. misses: average MPKI per configuration, L1D and L1I side by side (separate charts)
        for cache, subset in (("l1d", per_trace), ("l1i", l1i_set)):
            if not subset:
                continue
            fig, ax = plt.subplots(figsize=(7, 3.4))
            cfgs = ["off", "default", f"static_{cache}", f"dyn_{cache}", "static_dyn"]
            ys = [sum(r[f"{cache}_mpki_{c}"] for r in subset) / len(subset) for c in cfgs]
            cols = ["#9c9c9c", C["default"], C["static"], C["dyn"], C["static_dyn"]]
            b = ax.bar(range(len(cfgs)), ys, 0.6, color=cols, edgecolor="white")
            for rect, y in zip(b, ys):
                ax.annotate(f"{y:.1f}", (rect.get_x() + rect.get_width() / 2, y), xytext=(0, 2), textcoords="offset points",
                            ha="center", fontsize=8, color=TEXT2)
            ax.set_xticks(range(len(cfgs)))
            ax.set_xticklabels([LABEL[c] for c in cfgs], color=TEXT, fontsize=8)
            style(ax, f"{cache.upper()} demand MPKI (mean)")
            ax.set_title(f"{cache.upper()} misses, {len(subset)} traces", color=TEXT, loc="left", fontsize=10)
            fig.tight_layout()
            fig.savefig(PLOTS / f"mpki_{cache}.png", dpi=160)
            plt.close(fig)

    # ---- clock analysis ----
    clock = []
    for f in sorted(RES.glob("clock/*/report.json")):
        r = json.loads(f.read_text())
        runs = r["runs"]
        b = runs.get("base/default")
        if not b:
            continue
        rec = {"kernel": r["kernel"], "best_ed2p_ratio": r["best_ed2p_ratio"], "knobs": r["knobs"],
               "boost_chosen": any(k.startswith("boost/") for k in runs)}
        if not rec["boost_chosen"]:
            # The compiler pass found no boost region that beat the base clock, so the shipped
            # binary is the unboosted one: boost results equal base results.
            runs = dict(runs, **{k.replace("base/", "boost/"): v for k, v in runs.items() if k.startswith("base/")})
        for k, v in runs.items():
            if v:
                rec[k] = {"time_ratio": v["time_ps"] / b["time_ps"], "energy_ratio": v["energy"] / b["energy"],
                          "ed2p_ratio": v["ed2p"] / b["ed2p"], "transitions": v["transitions"]}
        clock.append(rec)
    summary["clock"] = clock
    if clock:
        fig, ax = plt.subplots(figsize=(10, 4))
        ks = [c["kernel"] for c in clock]
        series = [("base/default", "default", "Default prefetching, base clock"),
                  ("base/dyn", "dyn", "Dynamic prefetching, base clock"),
                  ("boost/default", "static", "Default prefetching + tuned clock boost"),
                  ("boost/dyn", "static_dyn", "Dynamic prefetching + tuned clock boost")]
        w = 0.8 / len(series)
        for i, (key, col, lab) in enumerate(series):
            ys = [100 * (1 / c[key]["time_ratio"] - 1) if key in c else float("nan") for c in clock]
            # speedup over base clock, default prefetching = base/default
            ax.bar([x + (i - 1.5) * w for x in range(len(ks))], ys, w * 0.92, color=C[col], label=lab, edgecolor="white")
        ax.set_xticks(range(len(ks)))
        ax.set_xticklabels([k.replace("k_", "") for k in ks], rotation=30, ha="right", color=TEXT, fontsize=8)
        ax.axhline(0, color=TEXT2, linewidth=0.8)
        style(ax, "Speedup over default, base clock (%)")
        ax.legend(frameon=False, ncol=2, fontsize=8, labelcolor=TEXT, loc="upper left")
        fig.tight_layout()
        fig.savefig(PLOTS / "clock_speedup.png", dpi=160)
        plt.close(fig)
        fig, ax = plt.subplots(figsize=(10, 3.6))
        for i, (key, col, lab) in enumerate([("boost/default", "default", "Time"), (None, "static", "Energy"),
                                             (None, "dyn", "ED²P")]):
            vals = []
            for c in clock:
                v = c.get("boost/default")
                vals.append(float("nan") if not v else [v["time_ratio"], v["energy_ratio"], v["ed2p_ratio"]][i])
            ax.bar([x + (i - 1) * 0.27 for x in range(len(ks))], vals, 0.25, color=C[col], label=lab, edgecolor="white")
        ax.axhline(1, color=TEXT2, linewidth=0.8)
        ax.set_xticks(range(len(ks)))
        ax.set_xticklabels([k.replace("k_", "") for k in ks], rotation=30, ha="right", color=TEXT, fontsize=8)
        style(ax, "Tuned clock boost / base clock (ratio)")
        ax.legend(frameon=False, ncol=3, fontsize=8, labelcolor=TEXT)
        fig.tight_layout()
        fig.savefig(PLOTS / "clock_ratios.png", dpi=160)
        plt.close(fig)

    (RES / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps({g: {c: round(100 * (t[c]["speedup"] - 1), 1) for c in CONFIGS} | {"n": t["n"]}
                      for g, t in table.items() if g != "l1i_missing"}, indent=1) if per_trace else "no complete traces yet")
    print("head to head:", h2h)


if __name__ == "__main__":
    main()
