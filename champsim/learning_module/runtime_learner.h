#ifndef WARM_START_RUNTIME_LEARNER_H
#define WARM_START_RUNTIME_LEARNER_H

#include <algorithm>
#include <cstdint>
#include <stdexcept>

#include "apply_region_settings.h"

namespace warm_start
{
class RuntimeLearner
{
  public:
    struct Decision
    {
        unsigned knob;
        double baseline_ipc;
        double trial_ipc;
        bool accepted;
    };

    explicit RuntimeLearner(std::uint64_t window_instructions = 10000)
        : window_instructions_(window_instructions)
    {
        if (window_instructions_ == 0) {
            throw std::invalid_argument("Warm Start requires a nonzero instruction window");
        }
    }

    RuntimeLearner(const RuntimeLearner &) = delete;
    RuntimeLearner &operator=(const RuntimeLearner &) = delete;

    template <typename InstructionPrefetcher, typename DataPrefetcher>
    void enter_region(RegionId region, const RegionEntry &initial,
                      std::uint64_t retired, std::uint64_t cycles,
                      InstructionPrefetcher &instruction, DataPrefetcher &data)
    {
        if (active_ != nullptr && region == region_) {
            return;
        }

        active_ = &table_.enter_region(region, initial);
        region_ = region;
        apply_prefetcher_settings(*active_, instruction, data);
        const auto i = instruction.get_knobs();
        const auto d = data.get_knobs();
        active_->instruction = {i.enabled, i.confidence_threshold, i.destination_cap};
        active_->data = {d.enabled, d.max_requests_per_target, d.l1_fill_threshold_percent};
        restart_window(retired, cycles);
    }

    template <typename InstructionPrefetcher, typename DataPrefetcher>
    void reset_measurement(std::uint64_t retired, std::uint64_t cycles,
                           InstructionPrefetcher &instruction, DataPrefetcher &data)
    {
        if (trial_active_) {
            apply_prefetcher_settings(*active_, instruction, data);
        }
        restart_window(retired, cycles);
    }

    template <typename InstructionPrefetcher, typename DataPrefetcher, typename Report>
    void observe(std::uint64_t retired, std::uint64_t cycles,
                 InstructionPrefetcher &instruction, DataPrefetcher &data, Report report)
    {
        if (active_ == nullptr || retired - start_retired_ < window_instructions_ ||
            cycles <= start_cycles_) {
            return;
        }

        const double ipc = static_cast<double>(retired - start_retired_) /
                           static_cast<double>(cycles - start_cycles_);
        start_retired_ = retired;
        start_cycles_ = cycles;

        if (!trial_active_) {
            baseline_ipc_ = ipc;
            candidate_ = *active_;
            change_knob(candidate_);
            apply_prefetcher_settings(candidate_, instruction, data);
            trial_active_ = true;
            return;
        }

        const bool accepted = ipc > baseline_ipc_;
        if (accepted) {
            *active_ = candidate_;
        } else {
            apply_prefetcher_settings(*active_, instruction, data);
        }
        report(region_, Decision{active_->next_trial % knob_count, baseline_ipc_, ipc, accepted});
        active_->next_trial = (active_->next_trial + 1) % (2 * knob_count);
        trial_active_ = false;
    }

  private:
    static constexpr unsigned knob_count = 6;

    static void change_knob(RegionEntry &settings)
    {
        const int direction = settings.next_trial < knob_count ? 1 : -1;
        const auto step = [direction](int value, int minimum, int maximum, int increment = 1) {
            const int next = std::clamp(value + direction * increment, minimum, maximum);
            return next == value ? std::clamp(value - direction * increment, minimum, maximum) : next;
        };
        switch (settings.next_trial % knob_count) {
        case 0: settings.instruction.enabled = !settings.instruction.enabled; break;
        case 1: settings.instruction.confidence_threshold = step(settings.instruction.confidence_threshold, 1, 3); break;
        case 2: settings.instruction.destination_cap = step(settings.instruction.destination_cap, 1, 6); break;
        case 3: settings.data.enabled = !settings.data.enabled; break;
        case 4: settings.data.max_requests_per_target = step(settings.data.max_requests_per_target, 1, 16); break;
        case 5: settings.data.l1_fill_threshold_percent = step(settings.data.l1_fill_threshold_percent, 0, 100, 10); break;
        }
    }

    void restart_window(std::uint64_t retired, std::uint64_t cycles)
    {
        start_retired_ = retired;
        start_cycles_ = cycles;
        trial_active_ = false;
    }

    RegionLookupTable table_;
    // References to unordered_map entries survive insertion and rehashing.
    RegionEntry *active_ = nullptr;
    RegionId region_ = 0;
    RegionEntry candidate_{};
    std::uint64_t window_instructions_;
    std::uint64_t start_retired_ = 0;
    std::uint64_t start_cycles_ = 0;
    double baseline_ipc_ = 0;
    bool trial_active_ = false;
};
} // namespace warm_start

#endif
