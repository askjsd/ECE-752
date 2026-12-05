import unittest

import insn_tuning as it
import knob_carbs as kc

STREAM, CHASE = 0x401000, 0x401008


class FakeSim:
    """Cycles fall when the stream load uses stride and the chase load uses markov."""

    def __init__(self):
        self.pc_misses = {}
        self.calls = 0

    def run(self, hint, key, insert="mru", pc_hints_text=None, pc_stats=0):
        self.calls += 1
        per_pc = {}
        for line in (pc_hints_text or "").splitlines():
            pc, h = line.split()
            per_pc[int(pc, 16)] = h
        src = {pc: per_pc.get(pc, hint).split(",")[0] for pc in (STREAM, CHASE)}
        misses = {
            STREAM: 10 if src[STREAM] == "source=stride" else 100,
            CHASE: 10 if src[CHASE] == "source=markov" else 90,
        }
        if pc_stats:
            self.pc_misses[key] = misses
        return float(1000 + sum(misses.values()))


class InsnTuningTest(unittest.TestCase):
    def test_probes_are_the_nine_staged_probes(self):
        ids = it.probe_ids()
        self.assertEqual(len(ids), 9)
        self.assertEqual(ids[0], 0)
        self.assertEqual(len(set(ids)), 9)

    def test_variants_change_level_and_fill_only(self):
        self.assertEqual(it.variants(0), [])
        cid = it.probe_ids()[3]  # stride, level 3
        base = kc.fields(cid)
        for v in it.variants(cid):
            f = kc.fields(v)
            self.assertEqual(f["source"], base["source"])
            self.assertTrue(f["level"] != base["level"] or f["fill"] == 3)

    def test_hints_text_lists_one_instruction_per_line(self):
        text = it.hints_text({CHASE: it.probe_ids()[6], STREAM: it.probe_ids()[3]})
        lines = text.splitlines()
        self.assertEqual([l.split()[0] for l in lines], [hex(STREAM), hex(CHASE)])
        self.assertTrue(lines[1].split()[1].startswith("source=markov"))

    def test_tuner_gives_each_load_its_own_engine_within_budget(self):
        sim = FakeSim()
        result = it.Tuner(sim, k=2, budget=16, seed=0, global_tries=2).run()
        self.assertEqual(len(result["trace"]), 16)
        self.assertEqual(result["cycles"], 1020.0)
        engines = {pc: h.split(",")[0] for pc, h in result["hints"].items()}
        engines.setdefault(hex(STREAM), result["default"].split(",")[0])
        engines.setdefault(hex(CHASE), result["default"].split(",")[0])
        self.assertEqual(engines, {hex(STREAM): "source=stride", hex(CHASE): "source=markov"})

    def test_k_limits_the_picked_instructions(self):
        result = it.Tuner(FakeSim(), k=1, budget=14, seed=1, global_tries=2).run()
        self.assertEqual(result["picked"], [hex(STREAM)])
        self.assertTrue(set(result["hints"]) <= {hex(STREAM)})


if __name__ == "__main__":
    unittest.main()
