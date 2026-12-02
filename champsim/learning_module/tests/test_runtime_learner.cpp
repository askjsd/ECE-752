#include <array>
#include <cassert>
#include <vector>

#include "../runtime_learner.h"

namespace
{
template <typename Settings>
struct FakePrefetcher
{
    Settings knobs{};
    void set_knobs(Settings values) { knobs = values; }
    Settings get_knobs() const { return knobs; }
};
} // namespace

int main()
{
    using namespace warm_start;
    FakePrefetcher<InstructionPrefetcherSettings> instruction;
    FakePrefetcher<DataPrefetcherSettings> data;
    RuntimeLearner learner(100);
    RegionEntry hint;
    hint.instruction.destination_cap = 4;
    hint.data.max_requests_per_target = 8;

    std::vector<RuntimeLearner::Decision> decisions;
    const auto observe = [&](std::uint64_t retired, std::uint64_t cycles) {
        learner.observe(retired, cycles, instruction, data,
                        [&](RegionId region, RuntimeLearner::Decision decision) {
                            assert(region == 11);
                            decisions.push_back(decision);
                        });
    };

    learner.enter_region(11, hint, 0, 0, instruction, data);
    assert(instruction.knobs.destination_cap == 4);
    observe(99, 99);
    assert(instruction.knobs.enabled);
    observe(100, 100);
    assert(!instruction.knobs.enabled);

    // Repeated markers for the same loop do not interrupt a measurement.
    learner.enter_region(11, hint, 150, 125, instruction, data);
    observe(200, 150);
    assert(decisions.size() == 1 && decisions.back().accepted);
    assert(decisions.back().baseline_ipc == 1.0 && decisions.back().trial_ipc == 2.0);

    observe(300, 250);
    assert(instruction.knobs.confidence_threshold == 2);
    learner.enter_region(22, {}, 320, 270, instruction, data);
    assert(instruction.knobs.enabled);
    assert(data.knobs.max_requests_per_target == 16);
    learner.enter_region(11, hint, 350, 300, instruction, data);
    assert(!instruction.knobs.enabled);
    assert(instruction.knobs.confidence_threshold == 1);
    assert(data.knobs.max_requests_per_target == 8);

    // A partial trial is discarded. Ties and regressions restore the incumbent.
    for (unsigned knob = 1; knob < 6; ++knob) {
        const auto retired = 350 + 200 * knob;
        const auto cycles = 300 + 300 * knob;
        observe(retired - 100, cycles - 200);
        const std::array<bool, 6> changed{
            instruction.knobs.enabled, instruction.knobs.confidence_threshold != 1,
            instruction.knobs.destination_cap != 4, !data.knobs.enabled,
            data.knobs.max_requests_per_target != 8, data.knobs.l1_fill_threshold_percent != 50};
        for (unsigned i = 0; i < changed.size(); ++i) {
            assert(changed[i] == (i == knob));
        }
        observe(retired, cycles);
        assert(decisions.back().knob == knob && !decisions.back().accepted);
    }
    assert(decisions.size() == 6);
    assert(data.knobs.l1_fill_threshold_percent == 50);

    observe(1550, 2200);
    assert(instruction.knobs.enabled);
    learner.reset_measurement(1550, 2200, instruction, data);
    assert(!instruction.knobs.enabled);
}
