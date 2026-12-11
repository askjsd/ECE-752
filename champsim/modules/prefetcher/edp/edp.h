/*
 * The Entangling Data Prefetcher (EDP)
 *
 * Submission #49
 *
 * 4 Data Prefetching Championship
 */
#ifndef EDP_NO_H
#define EDP_NO_H

#include <algorithm>
#include <cassert>
#include <cstdint>
#include <iostream>
#include <map>
#include <optional>
#include <set>
#include <string_view>
#include <vector>

#include "../set_duel.h"
#include "cacheStruct.hh"
#include "champsim.h"
#include "modules.h"
class edp : public champsim::modules::prefetcher
{
  public:
    using prefetcher::prefetcher;
    ~edp();
    edp(edp &&) noexcept = default;
    edp &operator=(edp &&) noexcept = default;

    struct knobs
    {
        bool enabled = true;
        int max_requests_per_target = 16;
        int l1_fill_threshold_percent = 50;
    };

    // Set dueling (see ../set_duel.h): with DUEL_SCREEN_OUT or DUEL_CONFIGS
    // set, each candidate request is kept, capped and given its fill cutoff by
    // the knobs of the set its target line maps to; set_knobs() is then
    // unused.
    struct duel_config
    {
        knobs k;
        static duel_config from(const set_duel::KeyValues &kv);
        std::string str() const;
        // learn mode: knob 0 = enabled, 1 = max requests, 2 = L1 fill cutoff
        static constexpr int knob_count = 3;
        // on/off and the fill cutoff cost MSHRs and bandwidth for the whole
        // cache, which a few leader sets cannot measure, so the learner leaves
        // them alone
        static bool
        global(int knob)
        {
            return knob != 1;
        }
        static const std::vector<int> &levels(int knob);
        int
        get(int knob) const
        {
            return knob == 0   ? k.enabled
                   : knob == 1 ? k.max_requests_per_target
                               : k.l1_fill_threshold_percent;
        }
        void
        set(int knob, int v)
        {
            if (knob == 0) {
                k.enabled = v != 0;
            } else if (knob == 1) {
                k.max_requests_per_target = v;
            } else {
                k.l1_fill_threshold_percent = v;
            }
        }
        bool
        operator==(const duel_config &o) const
        {
            return k.enabled == o.k.enabled &&
                   k.max_requests_per_target == o.k.max_requests_per_target &&
                   k.l1_fill_threshold_percent ==
                       o.k.l1_fill_threshold_percent;
        }
    };
    bool
    duel_active() const
    {
        return duel.active() && !fill_turn;
    }
    // the duelling configs, and which one governs this byte address
    const std::vector<duel_config> &
    duel_configs() const
    {
        return duel.configs();
    }
    int duel_index_for(uint64_t byte_addr) const;
    // The knobs that govern a request for this byte address.
    [[nodiscard]] const knobs &knobs_for(uint64_t byte_addr) const;

    // The default single-core configuration uses cpu0_L1D.
    static edp *find(std::string_view cache_name);
    [[nodiscard]] knobs get_knobs() const;
    void set_knobs(knobs values);
    void enter_duel_region(uint64_t region, knobs hint);

    void prefetcher_initialize();
    // void prefetcher_branch_operate(champsim::address ip, uint8_t
    // branch_type, champsim::address branch_target) {}
    uint32_t prefetcher_cache_operate(champsim::address addr,
                                      champsim::address ip, uint8_t cache_hit,
                                      bool useful_prefetch, access_type type,
                                      uint32_t metadata_in);
    uint32_t prefetcher_cache_fill(champsim::address addr, long set, long way,
                                   uint8_t prefetch,
                                   champsim::address evicted_addr,
                                   uint32_t metadata_in);
    void prefetcher_cycle_operate();
    void prefetcher_final_stats();

  private:
    bool tune_fill_threshold();
    void tune_cap_and_fill();
    bool learn_fill = false;
    bool learn_cap_and_fill = false;
    bool fill_turn = false;
    long long cap_window_start = -1;
    uint64_t cap_trials_at_start = 0;
    long long fill_window_start = -1;
    champsim::chrono::clock::time_point fill_window_time{};
    champsim::chrono::picoseconds fill_baseline_time{};
    int fill_incumbent = 50;
    std::size_t fill_candidate_index = 0;
    bool fill_trial_active = false;
    knobs settings;
    bool initialized = false;
    set_duel::Duel<duel_config> duel;
    bool in_warmup = true;
};

#endif
