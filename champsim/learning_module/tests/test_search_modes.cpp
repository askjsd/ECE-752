// Tests the adaptive and multi search modes of RuntimeLearner.
// g++ -std=c++20 test_search_modes.cpp && ./a.out
#include <cassert>
#include <cmath>
#include <vector>
#include <cstdio>
#include <set>

#include "../runtime_learner.h"

namespace
{
template <typename Settings>
struct FakePrefetcher {
    Settings knobs{};
    void set_knobs(Settings values) { knobs = values; }
    Settings get_knobs() const { return knobs; }
};
} // namespace

int main()
{
    using namespace warm_start;

    // adaptive: knob 4 (data max requests) starts at 16 going up, so it bounces down
    // by its step (2). Accepting doubles the step (next try moves 4); rejecting
    // halves it and reverses the direction.
    {
        FakePrefetcher<InstructionPrefetcherSettings> instruction;
        FakePrefetcher<DataPrefetcherSettings> data;
        RuntimeLearner learner(100, SearchMode::adaptive);
        learner.enter_region(1, RegionEntry{}, 0, 0, instruction, data);
        std::uint64_t r = 0, c = 0;
        bool accept_next = true;
        auto report = [](RegionId, RuntimeLearner::Decision) {};
        int seen = 0;
        int values[3] = {};
        for (int trial = 0; trial < 18; ++trial) {
            r += 100; c += 100;                          // baseline window, IPC 1
            learner.observe(r, c, instruction, data, report);
            const bool knob4 = trial % 6 == 4;
            if (knob4) {
                values[seen++] = data.knobs.max_requests_per_target;
            }
            r += 100; c += (knob4 && accept_next) ? 50 : 200; // trial: IPC 2 or 0.5
            learner.observe(r, c, instruction, data, report);
            if (knob4 && seen == 2) {
                accept_next = false;
            }
        }
        // 16 -> 14 (step 2, accepted), 14 -> 10 (step 4, accepted), then 10 -> 2 (step 8)
        assert(values[0] == 14 && values[1] == 10 && values[2] == 2);
    }

    // multi: every trial changes at least one knob, only to allowed values, and the
    // options that keep paying off become more likely.
    {
        FakePrefetcher<InstructionPrefetcherSettings> instruction;
        FakePrefetcher<DataPrefetcherSettings> data;
        RuntimeLearner learner(100, SearchMode::multi, 7);
        learner.enter_region(1, RegionEntry{}, 0, 0, instruction, data);
        const std::set<int> caps{1, 2, 4, 8, 16}, fills{0, 25, 50, 75, 100};
        unsigned changed_bits = 0;
        int early = 0, late = 0;
        std::uint64_t r = 0, c = 0;
        for (int trial = 0; trial < 400; ++trial) {
            r += 100; c += 100;
            const auto before_i = instruction.knobs;
            const auto before_d = data.knobs;
            learner.observe(r, c, instruction, data, [](RegionId, RuntimeLearner::Decision) {});
            const bool any = before_i.enabled != instruction.knobs.enabled ||
                             before_i.confidence_threshold != instruction.knobs.confidence_threshold ||
                             before_i.destination_cap != instruction.knobs.destination_cap ||
                             before_d.enabled != data.knobs.enabled ||
                             before_d.max_requests_per_target != data.knobs.max_requests_per_target ||
                             before_d.l1_fill_threshold_percent != data.knobs.l1_fill_threshold_percent;
            assert(any);
            assert(caps.count(data.knobs.max_requests_per_target));
            assert(fills.count(data.knobs.l1_fill_threshold_percent));
            const bool good = data.knobs.max_requests_per_target == 2;
            (trial < 100 ? early : late) += trial >= 100 && trial < 300 ? 0 : good;
            r += 100; c += good ? 90 : 110; // a cap of 2 is ~20% faster than the rest
            learner.observe(r, c, instruction, data, [&](RegionId, RuntimeLearner::Decision d) {
                changed_bits |= d.changed;
            });
        }
        assert(changed_bits == 0x3f); // every knob got tried
        std::printf("multi: cap=2 proposed in %d of the first 100 trials, %d of the last 100\n", early, late);
        assert(late > early);
    }
    // options: repeat=2 needs 4 windows per decision; threshold 5% rejects a 3%
    // gain; settle skips instructions after each change; patience freezes.
    {
        FakePrefetcher<InstructionPrefetcherSettings> instruction;
        FakePrefetcher<DataPrefetcherSettings> data;
        LearnerOptions o;
        o.repeat = 2;
        o.threshold = 0.05;
        o.settle = 50;
        o.patience = 2;
        RuntimeLearner learner(100, SearchMode::single, 1, o);
        learner.enter_region(1, RegionEntry{}, 0, 0, instruction, data);
        std::vector<RuntimeLearner::Decision> ds;
        auto rep = [&](RegionId, RuntimeLearner::Decision d) { ds.push_back(d); };
        std::uint64_t r = 0, c = 0;
        auto window = [&](double ipc, bool after_change) {
            if (after_change) { // settling: these 50 instructions are not measured
                r += 50; c += 500;
                learner.observe(r, c, instruction, data, rep);
            }
            r += 100; c += static_cast<std::uint64_t>(100 / ipc);
            learner.observe(r, c, instruction, data, rep);
        };
        window(1.0, false);  // A
        window(1.03, true);  // B
        assert(ds.empty());
        window(1.0, true);   // A
        assert(ds.empty());
        window(1.03, true);  // B -> decide: +3% < 5%, rejected
        assert(ds.size() == 1 && !ds[0].accepted);
        assert(std::abs(ds[0].trial_ipc - 1.03) < 0.01); // settling cycles not counted
        for (int w = 0; w < 4; ++w) window(1.0 + 0.03 * (w % 2), true);
        assert(ds.size() == 2 && learner.frozen()); // 2 rejections in a row
        const auto before = ds.size();
        for (int w = 0; w < 8; ++w) window(2.0, true);
        assert(ds.size() == before); // frozen: no more trials
    }
    // early abort: a candidate window running at half the IPC is given up after
    // abort_check instructions, not run to the end of the window
    {
        FakePrefetcher<InstructionPrefetcherSettings> instruction;
        FakePrefetcher<DataPrefetcherSettings> data;
        LearnerOptions o;
        o.abort_drop = 0.25;
        o.abort_check = 20;
        RuntimeLearner learner(100, SearchMode::single, 1, o);
        learner.enter_region(1, RegionEntry{}, 0, 0, instruction, data);
        std::vector<RuntimeLearner::Decision> ds;
        auto rep = [&](RegionId, RuntimeLearner::Decision d) { ds.push_back(d); };
        learner.observe(100, 100, instruction, data, rep); // baseline IPC 1
        assert(!instruction.knobs.enabled);                // trying knob 0
        learner.observe(110, 120, instruction, data, rep); // 10 instr: too early to judge
        assert(ds.empty());
        learner.observe(125, 150, instruction, data, rep); // 25 instr at IPC 0.5: abort
        assert(ds.size() == 1 && !ds[0].accepted && learner.aborted() == 1);
        assert(instruction.knobs.enabled);                 // back to the current settings
    }
    // no_switch: the on/off knobs (0 and 3) are never tried
    {
        FakePrefetcher<InstructionPrefetcherSettings> instruction;
        FakePrefetcher<DataPrefetcherSettings> data;
        LearnerOptions o;
        o.no_switch = true;
        for (auto mode : {SearchMode::single, SearchMode::adaptive, SearchMode::multi}) {
            RuntimeLearner learner(100, mode, 3, o);
            learner.enter_region(1, RegionEntry{}, 0, 0, instruction, data);
            unsigned bits = 0;
            std::uint64_t r = 0;
            for (int t = 0; t < 60; ++t) {
                r += 100;
                learner.observe(r, r, instruction, data, [](RegionId, RuntimeLearner::Decision) {});
                assert(instruction.knobs.enabled && data.knobs.enabled);
                r += 100;
                learner.observe(r, r, instruction, data, [&](RegionId, RuntimeLearner::Decision d) { bits |= d.changed; });
            }
            assert((bits & 0x09) == 0 && bits != 0);
        }
    }
    // ABBA order, noise check and confirmation
    {
        LearnerOptions o;
        o.repeat = 2;
        o.abba = true;
        FakePrefetcher<InstructionPrefetcherSettings> instruction;
        FakePrefetcher<DataPrefetcherSettings> data;
        RuntimeLearner learner(100, SearchMode::single, 1, o);
        learner.enter_region(1, RegionEntry{}, 0, 0, instruction, data);
        std::vector<RuntimeLearner::Decision> ds;
        auto rep = [&](RegionId, RuntimeLearner::Decision d) { ds.push_back(d); };
        std::uint64_t r = 0, c = 0;
        auto win = [&](double ipc) { r += 100; c += static_cast<std::uint64_t>(100 / ipc); learner.observe(r, c, instruction, data, rep); };
        // order: A (enabled) B (disabled) B A
        win(1.0); assert(!instruction.knobs.enabled);
        win(1.0); assert(!instruction.knobs.enabled); // B again: no switch
        win(1.0); assert(instruction.knobs.enabled);  // back to A
        // a steady IPC rise of 10% per window: A=1.0,1.3  B=1.1,1.2 -> equal pools, rejected
        // (A B A B would see B ahead and accept)
        win(1.3);
        assert(ds.size() == 1 && !ds[0].accepted);
    }
    {
        LearnerOptions o;
        o.repeat = 2;
        o.noise_k = 1.0;
        FakePrefetcher<InstructionPrefetcherSettings> instruction;
        FakePrefetcher<DataPrefetcherSettings> data;
        RuntimeLearner learner(100, SearchMode::single, 1, o);
        learner.enter_region(1, RegionEntry{}, 0, 0, instruction, data);
        std::vector<RuntimeLearner::Decision> ds;
        auto rep = [&](RegionId, RuntimeLearner::Decision d) { ds.push_back(d); };
        std::uint64_t r = 0, c = 0;
        auto win = [&](double ipc) { r += 100; c += static_cast<std::uint64_t>(100 / ipc); learner.observe(r, c, instruction, data, rep); };
        // A windows 0.8 and 1.2 (spread 40%), B 1.1 twice: +10% is within the noise
        win(0.8); win(1.1); win(1.2); win(1.1);
        assert(ds.size() == 1 && !ds[0].accepted);
        // quiet windows: A 1.0, 1.0; B 1.1, 1.1 -> +10% beats a 0% spread
        win(1.0); win(1.1); win(1.0); win(1.1);
        assert(ds.size() == 2 && ds[1].accepted);
    }
    {
        LearnerOptions o;
        o.confirm = true;
        FakePrefetcher<InstructionPrefetcherSettings> instruction;
        FakePrefetcher<DataPrefetcherSettings> data;
        RuntimeLearner learner(100, SearchMode::single, 1, o);
        learner.enter_region(1, RegionEntry{}, 0, 0, instruction, data);
        std::vector<RuntimeLearner::Decision> ds;
        auto rep = [&](RegionId, RuntimeLearner::Decision d) { ds.push_back(d); };
        std::uint64_t r = 0, c = 0;
        auto win = [&](double ipc) { r += 100; c += static_cast<std::uint64_t>(100 / ipc); learner.observe(r, c, instruction, data, rep); };
        win(1.0); win(2.0);              // first trial passes: re-test, no decision yet
        assert(ds.empty() && instruction.knobs.enabled); // back on the current settings
        win(1.0); assert(!instruction.knobs.enabled);
        win(0.9);                         // the re-test loses: rejected
        assert(ds.size() == 1 && !ds[0].accepted && instruction.knobs.enabled);
        win(1.0); win(1.5); win(1.0); win(1.5); // next knob wins twice: accepted
        assert(ds.size() == 2 && ds[1].accepted);
    }
    std::puts("test_search_modes: all checks passed");
    return 0;
}
