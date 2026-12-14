#!/usr/bin/env python3
"""Compare paired, single-core ChampSim logs using region-of-interest simulated time."""
import argparse
import json
import re
from pathlib import Path

ROI = re.compile(
    r"^CPU (\d+) cumulative IPC: \S+ instructions: (\d+) cycles: (\d+)(?: time_ps: (\d+))?\s*$",
    re.MULTILINE)
PERIOD = re.compile(r"^CPU 0 DVFS transitions: (\d+) time_at_period_ps: ([^\n]*)$", re.MULTILINE)


def match_one(pattern, text, name):
    matches = re.findall(pattern, text, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError(f"expected one {name}, found {len(matches)}")
    return matches[0]


def parse(text, *, include_clock=False):
    parts = text.split("Region of Interest Statistics")
    if len(parts) != 2:
        raise ValueError("expected exactly one completed ROI summary")
    prefix, roi = parts
    if "=== Simulation ===" not in prefix:
        raise ValueError("missing Simulation heading")
    final_phase = prefix.rsplit("=== Simulation ===", 1)[1]
    requested_warm = int(match_one(r"^Warmup Instructions:\s*(\d+)\s*$", prefix, "warmup count"))
    requested_sim = int(match_one(r"^Simulation Instructions:\s*(\d+)\s*$", prefix, "simulation count"))
    trace = match_one(r"^CPU 0 runs (.+?)\s*$", final_phase, "CPU 0 trace")
    rows = ROI.findall(roi)
    if len(rows) != 1 or rows[0][0] != "0":
        raise ValueError("expected exactly one CPU 0 ROI row")
    _, instructions, cycles, time_ps = rows[0]
    if not time_ps:
        raise ValueError("ROI time_ps missing; do not infer time from cycles for a changing clock")
    instructions, cycles, time_ps = map(int, (instructions, cycles, time_ps))
    if min(instructions, cycles, time_ps, requested_sim) <= 0 or instructions < requested_sim:
        raise ValueError("invalid or incomplete ROI")
    before_banner = prefix.rsplit("=== Simulation ===", 1)[0]
    # Limit the period-bucket check to the completed Simulation phase, never warmup.
    tail = before_banner.rsplit("Warmup complete", 1)[-1]
    periods = PERIOD.findall(tail)
    if len(periods) > 1:
        raise ValueError("multiple CPU 0 DVFS summaries in the simulation phase")
    if periods:
        report = periods[0][1].split()
        buckets = [tuple(map(int, x.split("="))) for x in report if re.fullmatch(r"\d+=\d+", x)]
        if not buckets or len(buckets) != len(report) or any(period <= 0 for period, _ in buckets):
            raise ValueError("invalid DVFS period buckets")
        if len({period for period, _ in buckets}) != len(buckets):
            raise ValueError("duplicate DVFS periods")
        if sum(duration for _, duration in buckets) != time_ps:
            raise ValueError("DVFS simulation buckets do not sum to ROI time_ps")
    result = {
        "trace": trace, "warmup_requested": requested_warm, "instructions_requested": requested_sim,
        "instructions": instructions, "cycles": cycles, "time_ps": time_ps,
        "ipc": instructions / cycles, "ps_per_instruction": time_ps / instructions,
    }
    if include_clock:
        if not periods:
            raise ValueError("missing Simulation DVFS summary")
        result.update(
            warmup_retired=int(match_one(r"^Warmup complete CPU 0 instructions: (\d+)", prefix,
                                         "actual CPU 0 warmup count")),
            clock_transitions=int(periods[0][0]),
            time_at_period_ps=dict(buckets),
        )
    return result


def compare(baseline, candidate, allow_distinct_trace=False):
    same_trace = baseline["trace"] == candidate["trace"]
    if not same_trace and not allow_distinct_trace:
        raise ValueError("different logged trace paths; use identical traces or explicitly allow a verified pair")
    for key in ("warmup_requested", "instructions_requested"):
        if baseline[key] != candidate[key]:
            raise ValueError(f"mismatched {key}")
    equal_retired = baseline["instructions"] == candidate["instructions"]
    return {
        "baseline": baseline, "candidate": candidate, "same_logged_trace_path": same_trace,
        "equal_retired_instructions": equal_retired,
        "throughput_ratio": baseline["ps_per_instruction"] / candidate["ps_per_instruction"],
        "equal_work_elapsed_speedup": (
            baseline["time_ps"] / candidate["time_ps"] if equal_retired and same_trace else None
        ),
    }


def compare_clock(baseline, candidate):
    result = compare(baseline, candidate)
    if baseline["warmup_retired"] != candidate["warmup_retired"]:
        raise ValueError("different actual warmup retirement counts")
    if not result["equal_retired_instructions"]:
        raise ValueError("different actual ROI retirement counts")
    if baseline["clock_transitions"] != 0 or set(baseline["time_at_period_ps"]) != {500}:
        raise ValueError("fixed-clock ROI must stay at 500 ps")
    buckets = candidate["time_at_period_ps"]
    if candidate["clock_transitions"] < 1 or set(buckets) != {250, 500} or min(buckets.values()) <= 0:
        raise ValueError("variable-clock ROI must switch and spend time at both 500 and 250 ps")
    result["elapsed_time_reduction_pct"] = 100 * (1 - candidate["time_ps"] / baseline["time_ps"])
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("baseline", type=Path)
    ap.add_argument("candidate", type=Path)
    ap.add_argument("--allow-distinct-trace", action="store_true",
                    help="allow a verified trace pair, e.g. separately generated hinted/unhinted traces")
    ap.add_argument("--require-clock-switch", action="store_true",
                    help="require matched retirement and an actual ROI switch from the 500 ps clock")
    args = ap.parse_args()
    if args.require_clock_switch and args.allow_distinct_trace:
        ap.error("--require-clock-switch needs an identical trace")
    try:
        baseline = parse(args.baseline.read_text(), include_clock=args.require_clock_switch)
        candidate = parse(args.candidate.read_text(), include_clock=args.require_clock_switch)
        result = (compare_clock(baseline, candidate) if args.require_clock_switch
                  else compare(baseline, candidate, args.allow_distinct_trace))
    except (OSError, ValueError) as error:
        ap.exit(2, f"comparison rejected: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
