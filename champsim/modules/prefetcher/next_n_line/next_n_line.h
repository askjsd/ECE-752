#ifndef PREFETCHER_NEXT_N_LINE_H
#define PREFETCHER_NEXT_N_LINE_H

#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

#include "../pc_hints.h"
#include "pf_hint_registry.h"
#include "../set_duel.h"
#include "address.h"
#include "modules.h"

// Next-N-line prefetcher with two tunable knobs.
//
// On every access to cache line L it requests lines
//     L + distance, L + distance + 1, ..., L + distance + degree - 1
//
//   degree   : how many lines to prefetch per access, 0..16, default 1
//              (0 turns the prefetcher off)
//   distance : how far ahead the first prefetched line is, 1..64, default 1
//              (1 = the very next line)
//
// degree = 1, distance = 1 behaves exactly like the stock next_line
// prefetcher.
//
// The knobs can be changed while the program runs, by hints or the learning
// module:
//
//   // Look it up: nullptr if that cache has no next_n_line.
//   next_n_line *pf = next_n_line::find("cpu0_L1I");
//   // Read a knob.
//   int d = pf->get_degree();
//   // Write (degree, distance), clamped to the valid range.
//   pf->set_knobs(2, 1);
//
// find() works once the simulator has initialized the caches, i.e. from the
// start of warmup on, until the cache is destroyed. Don't use the pointer
// after that. A new value takes effect on the cache's next access.
// Starting values can be set without recompiling through the environment
// variables NNL_DEGREE and NNL_DISTANCE.
//
// Static hints (see ../pc_hints.h): NNL_PC_HINTS=<file> gives chosen code
// chunks their own degree/distance; NNL_PC_GRAIN is the chunk size in bytes
// (a power of two, default 64 = one line). NNL_PC_STATS=N prints the N chunks
// with the most L1I misses. A hinted chunk ignores the global knobs and set
// dueling.
//
// Set dueling (see ../set_duel.h): with DUEL_SCREEN_OUT or DUEL_CONFIGS set,
// each candidate line is prefetched only if the (degree, distance) config of
// the set it maps to would request it; set_knobs() then has no effect.
struct next_n_line : public champsim::modules::prefetcher
{
    // One (degree, distance) pair, as a set-dueling contestant.
    struct duel_config
    {
        int degree = 1;
        int distance = 1;
        static duel_config from(const set_duel::KeyValues &kv);
        std::string str() const;
        // learn mode: knob 0 = degree, 1 = distance, stepped through these
        // levels
        static constexpr int knob_count = 2;
        static bool
        global(int)
        {
            return false;
        } // both act on the lines they prefetch
        static const std::vector<int> &levels(int knob);
        int
        get(int knob) const
        {
            return knob == 0 ? degree : distance;
        }
        void
        set(int knob, int v)
        {
            (knob == 0 ? degree : distance) = v;
        }
        bool
        operator==(const duel_config &o) const
        {
            return degree == o.degree && distance == o.distance;
        }
    };

    constexpr static int MAX_DEGREE = 16;
    constexpr static int MAX_DISTANCE = 64;

    using prefetcher::prefetcher;
    ~next_n_line(); // makes find() forget this prefetcher
    next_n_line(next_n_line &&) = default;
    next_n_line &operator=(next_n_line &&) = default;

    // The next_n_line attached to the cache with this name (e.g. "cpu0_L1I"),
    // or nullptr.
    static next_n_line *find(std::string_view cache_name);

    int
    get_degree() const
    {
        return degree;
    }
    int
    get_distance() const
    {
        return distance;
    }

    // Change the knobs; values are clamped to the supported range.
    void set_knobs(int new_degree, int new_distance);

    void prefetcher_initialize();
    uint32_t prefetcher_cache_operate(champsim::address addr,
                                      champsim::address ip, uint8_t cache_hit,
                                      bool useful_prefetch, access_type type,
                                      uint32_t metadata_in);
    uint32_t prefetcher_cache_fill(champsim::address addr, long set, long way,
                                   uint8_t prefetch,
                                   champsim::address evicted_addr,
                                   uint32_t metadata_in);
    void prefetcher_final_stats();

  private:
    // Private so every change goes through set_knobs() and stays in range.
    int degree = 1;
    int distance = 1;
    set_duel::Duel<duel_config> duel;
    pc_hints::Table<duel_config> hints;
    pc_hints::Stats pc_stats;
    bool in_warmup = true;
};

#endif
