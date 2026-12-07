#ifndef WARM_START_RUNTIME_LEARNER_H
#define WARM_START_RUNTIME_LEARNER_H

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <random>
#include <stdexcept>
#include <vector>

#include "apply_region_settings.h"

namespace warm_start
{
// How a trial's candidate settings are chosen. Every mode measures the same way:
// one window with the incumbent settings, then one with the candidate; the
// candidate is kept if its IPC is higher.
//
//   single    one knob, one step: the knobs in turn, first up then down (the
//             original learner).
//   adaptive  one knob at a time, in turn, with a learned step per knob: a step that
//             helped doubles and keeps its direction, one that did not halves and
//             reverses (like Rprop). On/off knobs are toggled.
//   multi     several knobs at once, CARBS-style: each knob changes with
//             probability 1/3 (at least one per trial), to a value drawn from that
//             knob's probability over its options. After the trial, with reward
//             R = relative IPC change, each changed knob's chosen option gains
//             step*R and its other options lose step*R/(M-1).
enum class SearchMode { single, adaptive, multi };

// How trials are measured and when learning stops. The defaults reproduce the
// original learner exactly.
//   settle     instructions run after every settings change before measuring, so a
//              window does not still see the previous settings' prefetches
//   repeat     current/candidate window pairs per trial (A B A B ...); the decision
//              compares the pooled IPC of all A windows with all B windows
//   threshold  relative IPC gain the candidate needs to be kept (0.02 = 2%)
//   patience   after this many rejections in a row, stop trying (0 = never stop)
//   never_accept  diagnostic: always keep the current settings (measures what the
//              trials alone cost)
//   abort_drop / abort_check, no_switch: see the fields below
struct LearnerOptions
{
    std::uint64_t settle = 0;
    unsigned repeat = 1;
    double threshold = 0;
    unsigned patience = 0;
    bool never_accept = false;
    // early abort: once `abort_check` instructions of a candidate window have run,
    // give the trial up if its IPC is already more than `abort_drop` below the
    // current settings' (0 = off). Bounds what a very bad trial can cost.
    double abort_drop = 0;
    std::uint64_t abort_check = 2000;
    // never try the on/off knobs (instruction and data prefetcher enabled)
    bool no_switch = false;
    // with repeat > 1: order the windows A B B A (B A A B ...) instead of A B A B,
    // which cancels a steady drift in IPC instead of favouring the later setting
    bool abba = false;
    // noise check (with repeat > 1): the gain must also exceed noise_k times the
    // spread between the windows of the same setting ((max-min)/mean); 0 = off
    double noise_k = 0;
    // a tentatively accepted candidate is tested in a second trial and kept only if
    // it wins again
    bool confirm = false;
};

class RuntimeLearner
{
  public:
    struct Decision
    {
        unsigned knob;     // single/adaptive: the knob tried; multi: the lowest changed knob
        double baseline_ipc;
        double trial_ipc;
        bool accepted;
        unsigned changed = 0; // bit i set: knob i changed in this trial
    };

    static constexpr unsigned knob_count = 6;

    explicit RuntimeLearner(std::uint64_t window_instructions = 10000,
                            SearchMode mode = SearchMode::single,
                            std::uint32_t seed = 1, LearnerOptions options = {})
        : window_instructions_(window_instructions), mode_(mode), rng_(seed), opt_(options)
    {
        if (window_instructions_ == 0) {
            throw std::invalid_argument("Warm Start requires a nonzero instruction window");
        }
        opt_.repeat = std::max(1u, opt_.repeat);
    }

    // The settings in use for the current region (nullptr before the first one).
    const RegionEntry* incumbent() const { return active_; }
    bool frozen() const { return frozen_; }

    RuntimeLearner(const RuntimeLearner &) = delete;
    RuntimeLearner &operator=(const RuntimeLearner &) = delete;

    SearchMode mode() const { return mode_; }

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
        if (active_ == nullptr || frozen_) {
            return;
        }
        if (settle_until_) { // settling after a change: measure from its end
            if (retired >= settle_until_) {
                settle_until_ = 0;
            }
            start_retired_ = retired;
            start_cycles_ = cycles;
            return;
        }
        if (opt_.abort_drop > 0 && trial_active_ && on_candidate_ && base_cycles_ > 0 &&
            retired - start_retired_ >= opt_.abort_check && cycles > start_cycles_ &&
            retired - start_retired_ < window_instructions_) {
            const double part = static_cast<double>(retired - start_retired_) /
                                static_cast<double>(cycles - start_cycles_);
            const double base = static_cast<double>(base_instr_) / static_cast<double>(base_cycles_);
            if (part < base * (1 - opt_.abort_drop)) { // clearly losing: stop now
                start_retired_ = retired;
                start_cycles_ = cycles;
                baseline_ipc_ = base;
                ++aborted_;
                confirming_ = false;
                conclude(part, false, retired, instruction, data, report);
                return;
            }
        }
        if (retired - start_retired_ < window_instructions_ || cycles <= start_cycles_) {
            return;
        }

        const auto win_instr = retired - start_retired_;
        const auto win_cycles = cycles - start_cycles_;
        start_retired_ = retired;
        start_cycles_ = cycles;
        auto settle = [&] {
            if (opt_.settle) {
                settle_until_ = retired + opt_.settle;
            }
        };

        if (!trial_active_) { // this window ran the current settings: a new trial's first A
            begin_trial();
            candidate_ = *active_;
            changed_ = propose(candidate_);
            trial_active_ = true;
        }
        record(candidate_window(window_), win_instr, win_cycles);
        if (++window_ < 2 * opt_.repeat) { // more windows: switch settings if the next differs
            const bool next = candidate_window(window_);
            if (next != on_candidate_) {
                apply_prefetcher_settings(next ? candidate_ : *active_, instruction, data);
                on_candidate_ = next;
                settle();
            }
            return;
        }

        baseline_ipc_ = static_cast<double>(base_instr_) / static_cast<double>(base_cycles_);
        const double ipc = static_cast<double>(trial_instr_) / static_cast<double>(trial_cycles_);
        double need = opt_.threshold;
        if (opt_.noise_k > 0) {
            need = std::max(need, opt_.noise_k * std::max(spread(base_ipcs_), spread(trial_ipcs_)));
        }
        const bool passed = !opt_.never_accept && ipc > baseline_ipc_ * (1 + need);
        if (passed && opt_.confirm && !confirming_) { // test the same candidate once more
            confirming_ = true;
            begin_trial();
            if (on_candidate_) {
                apply_prefetcher_settings(*active_, instruction, data);
                on_candidate_ = false;
                settle();
            }
            return;
        }
        confirming_ = false;
        conclude(ipc, passed, retired, instruction, data, report);
    }

    std::uint64_t aborted() const { return aborted_; }

  private:
    template <typename InstructionPrefetcher, typename DataPrefetcher, typename Report>
    void conclude(double ipc, bool accepted, std::uint64_t retired,
                  InstructionPrefetcher &instruction, DataPrefetcher &data, Report &report)
    {
        learn(*active_, ipc, accepted);
        if (accepted) {
            const auto search = active_->search;
            const auto next = active_->next_trial;
            *active_ = candidate_;
            active_->search = search; // the learned state, not the candidate's copy
            active_->next_trial = next;
            if (!on_candidate_) { // ABBA ends on the old settings
                apply_prefetcher_settings(*active_, instruction, data);
                if (opt_.settle) {
                    settle_until_ = retired + opt_.settle;
                }
            }
        } else {
            apply_prefetcher_settings(*active_, instruction, data);
            if (opt_.settle && on_candidate_) {
                settle_until_ = retired + opt_.settle;
            }
        }
        on_candidate_ = false;
        rejections_ = accepted ? 0 : rejections_ + 1;
        if (opt_.patience && rejections_ >= opt_.patience) {
            frozen_ = true; // keep the current settings for the rest of the region
        }
        unsigned lowest = 0;
        while (lowest < knob_count && !(changed_ & (1u << lowest))) {
            ++lowest;
        }
        report(region_, Decision{mode_ == SearchMode::multi ? lowest : active_->next_trial % knob_count,
                                 baseline_ipc_, ipc, accepted, changed_});
        active_->next_trial = mode_ == SearchMode::single
                                  ? (active_->next_trial + 1) % (2 * knob_count)
                                  : (active_->next_trial + 1) % knob_count;
        trial_active_ = false;
    }

    // ---- knob access: index -> value, and each knob's range and option values ----
    static int get(const RegionEntry &s, unsigned k)
    {
        switch (k) {
        case 0: return s.instruction.enabled;
        case 1: return s.instruction.confidence_threshold;
        case 2: return s.instruction.destination_cap;
        case 3: return s.data.enabled;
        case 4: return s.data.max_requests_per_target;
        default: return s.data.l1_fill_threshold_percent;
        }
    }
    static void set(RegionEntry &s, unsigned k, int v)
    {
        switch (k) {
        case 0: s.instruction.enabled = v != 0; break;
        case 1: s.instruction.confidence_threshold = v; break;
        case 2: s.instruction.destination_cap = v; break;
        case 3: s.data.enabled = v != 0; break;
        case 4: s.data.max_requests_per_target = v; break;
        default: s.data.l1_fill_threshold_percent = v; break;
        }
    }
    static constexpr int lo[knob_count] = {0, 1, 1, 0, 1, 0};
    static constexpr int hi[knob_count] = {1, 3, 6, 1, 16, 100};
    static constexpr int min_step[knob_count] = {1, 1, 1, 1, 1, 5};
    // multi mode: the values each knob can take (count, then values)
    static constexpr int option_count[knob_count] = {2, 3, 6, 2, 5, 5};
    static constexpr int options[knob_count][6] = {
        {0, 1}, {1, 2, 3}, {1, 2, 3, 4, 5, 6}, {0, 1}, {1, 2, 4, 8, 16}, {0, 25, 50, 75, 100}};
    static constexpr double multi_change_probability = 1.0 / 3.0;
    static constexpr double multi_step = 2.0;     // probability moved per unit of reward
    static constexpr double multi_max_reward = 0.1;
    static constexpr double multi_floor = 0.02;   // no option's probability falls below this

    static bool is_switch(unsigned k) { return k == 0 || k == 3; }

    // Fills `candidate` with this trial's settings; returns which knobs changed.
    unsigned propose(RegionEntry &candidate)
    {
        switch (mode_) {
        case SearchMode::single: {
            while (opt_.no_switch && is_switch(candidate.next_trial % knob_count)) {
                candidate.next_trial = (candidate.next_trial + 1) % (2 * knob_count);
                active_->next_trial = candidate.next_trial;
            }
            const unsigned k = candidate.next_trial % knob_count;
            const int direction = candidate.next_trial < knob_count ? 1 : -1;
            change_by(candidate, k, direction * (k == 5 ? 10 : 1));
            return 1u << k;
        }
        case SearchMode::adaptive: {
            while (opt_.no_switch && is_switch(candidate.next_trial % knob_count)) {
                candidate.next_trial = (candidate.next_trial + 1) % knob_count;
                active_->next_trial = candidate.next_trial;
            }
            const unsigned k = candidate.next_trial % knob_count;
            auto &st = active_->search;
            if (is_switch(k)) {
                set(candidate, k, !get(candidate, k));
            } else {
                const int step = std::max(min_step[k], static_cast<int>(std::lround(st.step[k])));
                if (!change_by(candidate, k, st.direction[k] * step, false)) {
                    st.direction[k] = -st.direction[k]; // at the edge: go the other way
                    change_by(candidate, k, st.direction[k] * step);
                }
            }
            return 1u << k;
        }
        case SearchMode::multi: {
            auto &st = active_->search;
            if (!st.prob_ready) {
                for (unsigned k = 0; k < knob_count; ++k) {
                    for (int j = 0; j < option_count[k]; ++j) {
                        st.prob[k][j] = 1.0 / option_count[k];
                    }
                }
                st.prob_ready = true;
            }
            std::uniform_real_distribution<double> u(0, 1);
            unsigned changed = 0;
            for (unsigned k = 0; k < knob_count; ++k) {
                if (!(opt_.no_switch && is_switch(k)) && u(rng_) < multi_change_probability) {
                    changed |= 1u << k;
                }
            }
            while (changed == 0) {
                const unsigned k = std::uniform_int_distribution<unsigned>(0, knob_count - 1)(rng_);
                if (!(opt_.no_switch && is_switch(k))) {
                    changed = 1u << k;
                }
            }
            for (unsigned k = 0; k < knob_count; ++k) {
                if (!(changed & (1u << k))) {
                    continue;
                }
                const int current = get(candidate, k);
                double total = 0;
                for (int j = 0; j < option_count[k]; ++j) {
                    total += options[k][j] == current ? 0 : st.prob[k][j];
                }
                double pick = u(rng_) * total;
                int value = current;
                for (int j = 0; j < option_count[k]; ++j) {
                    if (options[k][j] == current) {
                        continue;
                    }
                    value = options[k][j];
                    if ((pick -= st.prob[k][j]) <= 0) {
                        break;
                    }
                }
                set(candidate, k, value);
            }
            return changed;
        }
        }
        return 0;
    }

    // Moves knob k by delta within its range. Without `bounce`, returns false when
    // the knob is already at that edge (nothing changed).
    static bool change_by(RegionEntry &s, unsigned k, int delta, bool bounce = true)
    {
        const int value = get(s, k);
        if (is_switch(k)) {
            set(s, k, !value);
            return true;
        }
        int next = std::clamp(value + delta, lo[k], hi[k]);
        if (next == value) {
            if (!bounce) {
                return false;
            }
            next = std::clamp(value - delta, lo[k], hi[k]);
        }
        set(s, k, next);
        return next != value;
    }

    // Update the search state from the trial's outcome.
    void learn(RegionEntry &incumbent, double trial_ipc, bool accepted)
    {
        auto &st = incumbent.search;
        if (mode_ == SearchMode::adaptive) {
            const unsigned k = incumbent.next_trial % knob_count;
            if (!is_switch(k)) {
                if (accepted) {
                    st.step[k] = std::min(st.step[k] * 2, (hi[k] - lo[k]) / 2.0);
                } else {
                    st.step[k] = std::max<double>(min_step[k], st.step[k] / 2);
                    st.direction[k] = -st.direction[k];
                }
            }
        } else if (mode_ == SearchMode::multi && baseline_ipc_ > 0) {
            const double reward = std::clamp((trial_ipc - baseline_ipc_) / baseline_ipc_,
                                             -multi_max_reward, multi_max_reward);
            for (unsigned k = 0; k < knob_count; ++k) {
                if (!(changed_ & (1u << k))) {
                    continue;
                }
                const int chosen = get(candidate_, k);
                const int m = option_count[k];
                double total = 0;
                for (int j = 0; j < m; ++j) {
                    const double delta = multi_step * reward;
                    st.prob[k][j] += options[k][j] == chosen ? delta : -delta / (m - 1);
                    st.prob[k][j] = std::max(st.prob[k][j], multi_floor);
                    total += st.prob[k][j];
                }
                for (int j = 0; j < m; ++j) {
                    st.prob[k][j] /= total;
                }
            }
        }
    }

    void restart_window(std::uint64_t retired, std::uint64_t cycles)
    {
        start_retired_ = retired;
        start_cycles_ = cycles;
        trial_active_ = false;
        settle_until_ = 0;
        on_candidate_ = false;
        confirming_ = false;
    }

    // Window w of a trial runs the candidate? A B A B ..., or A B B A B A A B ... (abba).
    bool candidate_window(unsigned w) const
    {
        const bool flip = opt_.abba && (w / 2) % 2 == 1;
        return (w % 2 == 1) != flip;
    }

    void begin_trial()
    {
        base_instr_ = base_cycles_ = trial_instr_ = trial_cycles_ = 0;
        base_ipcs_.clear();
        trial_ipcs_.clear();
        window_ = 0;
        trial_active_ = true;
    }

    void record(bool candidate, std::uint64_t instr, std::uint64_t cyc)
    {
        const double ipc = static_cast<double>(instr) / static_cast<double>(cyc);
        if (candidate) {
            trial_instr_ += instr;
            trial_cycles_ += cyc;
            trial_ipcs_.push_back(ipc);
        } else {
            base_instr_ += instr;
            base_cycles_ += cyc;
            base_ipcs_.push_back(ipc);
        }
    }

    // (max - min) / mean of one setting's window IPCs; 0 with fewer than two
    static double spread(const std::vector<double>& v)
    {
        if (v.size() < 2) {
            return 0;
        }
        const auto [lo_it, hi_it] = std::minmax_element(v.begin(), v.end());
        double mean = 0;
        for (double x : v) {
            mean += x;
        }
        mean /= static_cast<double>(v.size());
        return mean > 0 ? (*hi_it - *lo_it) / mean : 0;
    }

    RegionLookupTable table_;
    // References to unordered_map entries survive insertion and rehashing.
    RegionEntry *active_ = nullptr;
    RegionId region_ = 0;
    RegionEntry candidate_{};
    unsigned changed_ = 0;
    std::uint64_t window_instructions_;
    SearchMode mode_;
    std::mt19937 rng_;
    std::uint64_t start_retired_ = 0;
    std::uint64_t start_cycles_ = 0;
    double baseline_ipc_ = 0;
    bool trial_active_ = false;
    LearnerOptions opt_;
    std::uint64_t settle_until_ = 0;
    std::uint64_t base_instr_ = 0, base_cycles_ = 0, trial_instr_ = 0, trial_cycles_ = 0;
    unsigned window_ = 0;
    unsigned rejections_ = 0;
    bool frozen_ = false;
    std::uint64_t aborted_ = 0;
    bool on_candidate_ = false; // the candidate's settings are applied right now
    bool confirming_ = false;   // this trial re-tests an accepted candidate
    std::vector<double> base_ipcs_, trial_ipcs_;
};
} // namespace warm_start

#endif
