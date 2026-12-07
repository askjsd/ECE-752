#ifndef WARM_START_CHAMPSIM_LISTENER_H
#define WARM_START_CHAMPSIM_LISTENER_H

#include <cstdint>
#include <iterator>
#include <memory>
#include <fmt/core.h>

#include "events.h"
#include "../../knobbed_modules/prefetcher/edp/edp.h"
#include "../../knobbed_modules/prefetcher/entangling/entangling.h"
#include "runtime_learner.h"

namespace warm_start
{
class ChampSimListener
{
  public:
    static constexpr auto cli_key = "WarmStart";

    template <Event event, typename... Args>
    void handle_event(Args&&... args)
    {
        if constexpr (event == Event::BEGIN_PHASE) {
            begin_phase(args...);
        } else if constexpr (event == Event::RETIRE) {
            retire(args...);
        }
    }

    // Compiler hint decoder calls this on the simulation thread. Counters
    // are absolute, in the same units as the core's retirement event.
    void enter_region(std::uint32_t cpu, RegionId region, const RegionEntry &hint,
                      std::uint64_t retired, std::uint64_t cycles)
    {
        if (cpu != 0 || !bind_prefetchers()) {
            return;
        }

        if (!explicit_region_) {
            learner_ = std::make_unique<RuntimeLearner>();
            explicit_region_ = true;
        }
        learner_->enter_region(region, hint, retired, cycles, *instruction_, *data_);
    }

  private:
    void begin_phase(bool warmup)
    {
        if (warmup) {
            learner_.reset();
            instruction_ = nullptr;
            data_ = nullptr;
            checked_modules_ = false;
            explicit_region_ = false;
            retired_ = 0;
        }
        warmup_ = warmup;
        new_window_ = true;
    }

    bool bind_prefetchers()
    {
        if (!checked_modules_) {
            checked_modules_ = true;
            instruction_ = entangling::find("cpu0_L1I");
            data_ = edp::find("cpu0_L1D");
            if (instruction_ == nullptr || data_ == nullptr) {
                fmt::print(stderr, "WarmStart requires Entangling at cpu0_L1I and EDP at cpu0_L1D\n");
            }
        }
        return instruction_ != nullptr && data_ != nullptr;
    }

    template <typename Iterator>
    void retire(std::uint32_t cpu, Iterator begin, Iterator end, std::uint64_t cycles)
    {
        if (cpu != 0) {
            return;
        }
        retired_ += static_cast<std::uint64_t>(std::distance(begin, end));
        if (warmup_ || !bind_prefetchers()) {
            return;
        }

        if (!learner_) {
            learner_ = std::make_unique<RuntimeLearner>();
            const auto i = instruction_->get_knobs();
            const auto d = data_->get_knobs();
            RegionEntry initial;
            initial.instruction = {i.enabled, i.confidence_threshold, i.destination_cap};
            initial.data = {d.enabled, d.max_requests_per_target, d.l1_fill_threshold_percent};
            learner_->enter_region(0, initial, retired_, cycles, *instruction_, *data_);
        }

        if (new_window_) {
            new_window_ = false;
            learner_->reset_measurement(retired_, cycles, *instruction_, *data_);
        }
        learner_->observe(retired_, cycles, *instruction_, *data_,
            [](RegionId region, RuntimeLearner::Decision decision) {
                fmt::print("WarmStart region={} knob={} baseline_ipc={:.6f} trial_ipc={:.6f} accepted={}\n",
                           region, decision.knob, decision.baseline_ipc, decision.trial_ipc,
                           decision.accepted);
            });
    }

    std::unique_ptr<RuntimeLearner> learner_;
    entangling *instruction_ = nullptr;
    edp *data_ = nullptr;
    std::uint64_t retired_ = 0;
    bool checked_modules_ = false;
    bool explicit_region_ = false;
    bool warmup_ = true;
    bool new_window_ = true;
};
} // namespace warm_start

#endif
