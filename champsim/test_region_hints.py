import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from knob_carbs import Simulator
from region_hints import (
    AdaptiveHoistProbability,
    CodeRegion,
    initial_region_limit,
    load_manifest,
    nearest_selected_parent,
    region_file_text,
    select_by_misses,
    select_regions,
)


class RegionManifestTests(unittest.TestCase):
    def test_region_count_scales_with_eligible_blocks_and_cap(self):
        self.assertEqual(initial_region_limit(0), 0)
        self.assertEqual(initial_region_limit(1), 1)
        self.assertEqual(initial_region_limit(4), 2)
        self.assertEqual(initial_region_limit(20), 5)
        self.assertEqual(initial_region_limit(100, 6), 6)

    def test_selection_uses_static_memory_and_loop_priority(self):
        candidates = [
            CodeRegion("function", 0x1000, 0x2000, None, "function", 10, 0),
            CodeRegion("outer", 0x1100, 0x1800, "function", "loop", 2, 1),
            CodeRegion("inner", 0x1200, 0x1400, "outer", "loop", 2, 2),
            CodeRegion("no-memory", 0x2000, 0x2100, None, "block", 0, 0),
        ]
        selected = select_regions(candidates, max_regions=2)
        self.assertEqual(
            {region.id for region in selected}, {"function", "inner"}
        )
        self.assertEqual(selected[0].id, "function")
        self.assertEqual(selected[1].id, "inner")

    def test_selected_regions_keep_ancestors_before_children(self):
        candidates = [
            CodeRegion("parent", 0x1000, 0x2000, None, "function", 1, 2),
            CodeRegion("child", 0x1100, 0x1200, "parent", "block", 1, 0),
        ]
        selected = select_regions(candidates, max_regions=2)
        self.assertEqual(
            [region.id for region in selected], ["parent", "child"]
        )

    def test_miss_selection_takes_top_k_and_keeps_parents_first(self):
        regions = [
            CodeRegion("fn", 0x1000, 0x2000, None, "function", 9, 0),
            CodeRegion("hot", 0x1100, 0x1200, "fn", "loop", 1, 1),
            CodeRegion("warm", 0x1300, 0x1400, "fn", "loop", 1, 1),
            CodeRegion("cold", 0x1500, 0x1600, "fn", "loop", 50, 3),
        ]
        misses = {"fn": 300, "hot": 900, "warm": 40, "cold": 0}
        top2 = select_by_misses(regions, misses, 2)
        self.assertEqual([r.id for r in top2], ["fn", "hot"])  # parent first
        top9 = select_by_misses(regions, misses, 9)
        # regions without misses are never hinted, whatever their static priority
        self.assertEqual([r.id for r in top9], ["fn", "hot", "warm"])

    def test_manifest_validates_nested_ranges(self):
        manifest = {
            "version": 1,
            "regions": [
                {
                    "id": "f",
                    "start_pc": "0x1000",
                    "end_pc": "0x2000",
                    "memory_ops": 1,
                },
                {
                    "id": "loop",
                    "start_pc": "0x1100",
                    "end_pc": "0x1200",
                    "parent": "f",
                    "kind": "loop",
                    "memory_ops": 2,
                    "loop_depth": 1,
                },
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "regions.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            loaded, regions = load_manifest(path)
        self.assertEqual(loaded["version"], 1)
        self.assertEqual([region.id for region in regions], ["f", "loop"])

    def test_manifest_rejects_non_containing_parent(self):
        manifest = {
            "version": 1,
            "regions": [
                {"id": "f", "start_pc": 0x1000, "end_pc": 0x1100},
                {
                    "id": "loop",
                    "start_pc": 0x1200,
                    "end_pc": 0x1300,
                    "parent": "f",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "regions.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError, "parent range must contain"
            ):
                load_manifest(path)

    def test_manifest_rejects_parent_cycles(self):
        manifest = {
            "version": 1,
            "regions": [
                {
                    "id": "a",
                    "start_pc": 0x1000,
                    "end_pc": 0x2000,
                    "parent": "b",
                },
                {
                    "id": "b",
                    "start_pc": 0x1000,
                    "end_pc": 0x2000,
                    "parent": "a",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "regions.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError, "hierarchy contains a cycle"
            ):
                load_manifest(path)

    def test_hoist_probability_updates_from_outcomes(self):
        nested = AdaptiveHoistProbability(nested_loop=True)
        ordinary = AdaptiveHoistProbability()
        self.assertGreater(nested.probability, ordinary.probability)
        before = nested.probability
        nested.observe(True)
        self.assertGreater(nested.probability, before)
        before = ordinary.probability
        ordinary.observe(False)
        self.assertLess(ordinary.probability, before)

    def test_region_file_omits_merged_ranges(self):
        regions = (
            CodeRegion("function", 0x1000, 0x2000, None, "function", 3, 0),
            CodeRegion("loop", 0x1100, 0x1200, "function", "loop", 2, 1),
        )
        text = region_file_text(
            regions,
            {"function": "source=stride", "loop": "source=markov"},
            {"loop"},
        )
        self.assertEqual(text, "0x1000 0x2000 source=stride\n")

    def test_nearest_selected_parent_walks_unselected_ancestors(self):
        regions = (
            CodeRegion("function", 0x1000, 0x2000, None, "function", 1, 0),
            CodeRegion("outer", 0x1100, 0x1800, "function", "loop", 1, 1),
            CodeRegion("inner", 0x1200, 0x1300, "outer", "loop", 1, 2),
        )
        self.assertEqual(
            nearest_selected_parent(
                regions[2], (regions[0], regions[2]), regions
            ),
            "function",
        )


class SimulatorFailureTests(unittest.TestCase):
    def test_nonzero_simulator_exit_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "champsim"
            trace = root / "trace"
            binary.touch()
            trace.touch()
            sim = Simulator(binary, trace, 0, 1, root / "cache.json")
            sim.cache["failure"] = None
            failure = SimpleNamespace(
                returncode=3221225781, stderr="", stdout=""
            )
            with patch("knob_carbs.subprocess.run", return_value=failure):
                with self.assertRaisesRegex(RuntimeError, "0xc0000135"):
                    sim.run("source=off", "failure")
            self.assertFalse(sim.inflight)


if __name__ == "__main__":
    unittest.main()
