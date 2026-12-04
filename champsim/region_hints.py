"""Compiler-neutral static code-region manifest handling for knobbed prefetching."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

MAX_INITIAL_REGIONS = 8


@dataclass(frozen=True)
class CodeRegion:
    id: str
    start: int
    end: int
    parent: str | None
    kind: str
    memory_ops: int
    loop_depth: int

    @property
    def static_priority(self) -> int:
        return self.memory_ops * (1 << min(self.loop_depth, 8))


def _address(value, field):
    try:
        if isinstance(value, str):
            result = int(value, 0)
        elif type(value) is int:
            result = value
        else:
            raise TypeError
    except (TypeError, ValueError) as exc:
        raise ValueError(f"region {field} must be an integer address") from exc
    if result < 0 or result >= 1 << 64:
        raise ValueError(f"region {field} is outside the 64-bit address space")
    return result


def load_manifest(path):
    """Load version-1 compiler metadata; region discovery never reads a trace."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError(
            "region manifest must be a JSON object with version=1"
        )
    entries = data.get("regions")
    if not isinstance(entries, list):
        raise ValueError("region manifest must contain a regions array")

    regions = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("each region manifest entry must be an object")
        region_id = entry.get("id")
        if not isinstance(region_id, str) or not region_id.strip():
            raise ValueError("each region must have a non-empty string id")
        if region_id in seen:
            raise ValueError(f"duplicate region id: {region_id}")
        seen.add(region_id)
        start = _address(entry.get("start_pc"), "start_pc")
        end = _address(entry.get("end_pc"), "end_pc")
        if end <= start:
            raise ValueError(
                f"region {region_id}: end_pc must exceed start_pc"
            )
        parent = entry.get("parent")
        if parent is not None and (not isinstance(parent, str) or not parent):
            raise ValueError(
                f"region {region_id}: parent must be an id or null"
            )
        kind = entry.get("kind", "block")
        if not isinstance(kind, str) or kind not in {
            "function",
            "loop",
            "block",
        }:
            raise ValueError(
                f"region {region_id}: kind must be function, loop, or block"
            )
        memory_ops = entry.get("memory_ops", 0)
        loop_depth = entry.get("loop_depth", 0)
        if type(memory_ops) is not int or memory_ops < 0:
            raise ValueError(
                f"region {region_id}: memory_ops must be a non-negative integer"
            )
        if type(loop_depth) is not int or loop_depth < 0:
            raise ValueError(
                f"region {region_id}: loop_depth must be a non-negative integer"
            )
        regions.append(
            CodeRegion(
                region_id, start, end, parent, kind, memory_ops, loop_depth
            )
        )

    by_id = {region.id: region for region in regions}
    for region in regions:
        if region.parent is None:
            continue
        parent = by_id.get(region.parent)
        if parent is None:
            raise ValueError(
                f"region {region.id}: unknown parent {region.parent}"
            )
        if parent.start > region.start or parent.end < region.end:
            raise ValueError(
                f"region {region.id}: parent range must contain child range"
            )
        chain = {region.id}
        while parent is not None:
            if parent.id in chain:
                raise ValueError(
                    f"region {region.id}: parent hierarchy contains a cycle"
                )
            chain.add(parent.id)
            parent = (
                by_id.get(parent.parent) if parent.parent is not None else None
            )
    return data, tuple(regions)


def initial_region_limit(candidate_count, max_regions=MAX_INITIAL_REGIONS):
    """Use a square-root budget, bounded by available regions and the configured cap."""
    if candidate_count < 0:
        raise ValueError("candidate_count cannot be negative")
    if max_regions < 1:
        raise ValueError("max_regions must be at least one")
    if candidate_count == 0:
        return 0
    ceil_sqrt = math.isqrt(candidate_count - 1) + 1
    return min(candidate_count, max_regions, ceil_sqrt)


def select_regions(regions, max_regions=MAX_INITIAL_REGIONS):
    """Select fixed, statically valuable memory regions in the initial tuning pass."""
    eligible = [region for region in regions if region.memory_ops > 0]
    limit = initial_region_limit(len(eligible), max_regions)
    selected = sorted(
        eligible, key=lambda r: (-r.static_priority, r.start, r.id)
    )[:limit]
    return parents_first(selected, regions)


def parents_first(selected, all_regions):
    """Order regions for KNOBBED_PC_REGIONS. The prefetcher checks regions in reverse
    order (the last match wins), so ancestors must precede descendants."""
    by_id = {region.id: region for region in all_regions}

    def hierarchy_depth(region):
        depth = 0
        parent_id = region.parent
        while parent_id is not None and parent_id in by_id:
            depth += 1
            parent_id = by_id[parent_id].parent
        return depth

    return tuple(
        sorted(selected, key=lambda r: (hierarchy_depth(r), r.start, r.id))
    )


def select_by_misses(regions, misses, k):
    """The k regions with the most L1D demand misses in a profiling run.

    `misses` maps region id -> misses measured with every eligible region present and
    all of them on the default hint, so each count is the region's own (exclusive)
    misses: a miss inside a nested loop counts for the innermost region only.
    Regions with no misses are never selected. Ties go to the higher static priority."""
    if k < 1:
        raise ValueError("k must be at least one")
    ranked = sorted(
        (r for r in regions if misses.get(r.id, 0) > 0),
        key=lambda r: (-misses[r.id], -r.static_priority, r.start, r.id),
    )
    return parents_first(ranked[:k], regions)


def nearest_selected_parent(region, selected, all_regions):
    selected_ids = {item.id for item in selected}
    by_id = {item.id: item for item in all_regions}
    parent_id = region.parent
    while parent_id is not None:
        if parent_id in selected_ids:
            return parent_id
        parent = by_id.get(parent_id)
        parent_id = parent.parent if parent is not None else None
    return None


class AdaptiveHoistProbability:
    """Beta-smoothed merge probability; nested-loop hoists start with higher odds."""

    def __init__(self, nested_loop=False):
        self.alpha = 3 if nested_loop else 1
        self.beta = 1

    @property
    def probability(self):
        return self.alpha / (self.alpha + self.beta)

    def propose(self, rng):
        return rng.random() < self.probability

    def observe(self, accepted):
        if accepted:
            self.alpha += 1
        else:
            self.beta += 1


def region_file_text(regions, hints, removed=()):
    """Create KNOBBED_PC_REGIONS contents; later (nested) ranges take precedence."""
    removed = set(removed)
    lines = []
    for region in regions:
        if region.id in removed:
            continue
        spec = hints.get(region.id)
        if not spec:
            continue
        lines.append(f"{region.start:#x} {region.end:#x} {spec}")
    return "\n".join(lines) + ("\n" if lines else "")
