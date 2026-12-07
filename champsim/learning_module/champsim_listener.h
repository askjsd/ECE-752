#ifndef WARM_START_CHAMPSIM_LISTENER_H
#define WARM_START_CHAMPSIM_LISTENER_H

#include <cstdint>
#include <cstdlib>
#include <cstring>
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
            learner_ = make_learner();
            explicit_region_ = true;
        }
        learner_->enter_region(region, hint, retired, cycles, *instruction_, *data_);
    }

  private:
    // WARMSTART_MODE=single (default) | adaptive | multi; WARMSTART_SEED (multi).
    static std::unique_ptr<RuntimeLearner> make_learner()
    {
        SearchMode mode = SearchMode::single;
        const char* m = std::getenv("WARMSTART_MODE");
        if (m && !std::strcmp(m, "adaptive")) {
            mode = SearchMode::adaptive;
        } else if (m && !std::strcmp(m, "multi")) {
            mode = SearchMode::multi;
        } else if (m && std::strcmp(m, "single")) {
            fmt::print(stderr, "WarmStart: unknown WARMSTART_MODE={}, using single\n", m);
        }
        const char* seed = std::getenv("WARMSTART_SEED");
        const auto s = seed ? static_cast<std::uint32_t>(std::strtoul(seed, nullptr, 10)) : 1u;
        auto num = [](const char* name, double fallback) {
            const char* v = std::getenv(name);
            return v ? std::strtod(v, nullptr) : fallback;
        };
        LearnerOptions o;
        o.settle = static_cast<std::uint64_t>(num("WARMSTART_SETTLE", 0));
        o.repeat = static_cast<unsigned>(num("WARMSTART_REPEAT", 1));
        o.threshold = num("WARMSTART_THRESHOLD", 0);
        o.patience = static_cast<unsigned>(num("WARMSTART_PATIENCE", 0));
        o.never_accept = num("WARMSTART_NEVER_ACCEPT", 0) != 0;
        o.abort_drop = num("WARMSTART_ABORT", 0);
        o.abort_check = static_cast<std::uint64_t>(num("WARMSTART_ABORT_CHECK", 2000));
        o.no_switch = num("WARMSTART_NO_SWITCH", 0) != 0;
        o.noise_k = num("WARMSTART_NOISE", 0);
        o.confirm = num("WARMSTART_CONFIRM", 0) != 0;
        const char* order = std::getenv("WARMSTART_ORDER");
        o.abba = order && !std::strcmp(order, "abba");
        const auto window = static_cast<std::uint64_t>(num("WARMSTART_WINDOW", 10000));
        fmt::print("WarmStart search mode: {} window={} settle={} repeat={} threshold={} patience={} never_accept={} abort={} no_switch={} order={} noise={} confirm={}\n",
                   mode == SearchMode::single ? "single" : mode == SearchMode::adaptive ? "adaptive" : "multi",
                   window, o.settle, o.repeat, o.threshold, o.patience, o.never_accept, o.abort_drop, o.no_switch,
                   o.abba ? "abba" : "abab", o.noise_k, o.confirm);
        return std::make_unique<RuntimeLearner>(window, mode, s, o);
    }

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
            learner_ = make_learner();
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
            [this](RegionId region, RuntimeLearner::Decision decision) {
                fmt::print("WarmStart region={} knob={} changed={:#04x} baseline_ipc={:.6f} trial_ipc={:.6f} accepted={}\n",
                           region, decision.knob, decision.changed, decision.baseline_ipc,
                           decision.trial_ipc, decision.accepted);
                const auto* s = learner_->incumbent();
                fmt::print("WarmStart settings EIP_ENABLED={} EIP_CONFIDENCE_THRESHOLD={} EIP_DESTINATION_CAP={} "
                           "EDP_ENABLED={} EDP_MAX_REQUESTS_PER_TARGET={} EDP_L1_FILL_THRESHOLD_PERCENT={}{}\n",
                           int(s->instruction.enabled), s->instruction.confidence_threshold,
                           s->instruction.destination_cap, int(s->data.enabled),
                           s->data.max_requests_per_target, s->data.l1_fill_threshold_percent,
                           learner_->frozen() ? " (frozen)" : "");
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
