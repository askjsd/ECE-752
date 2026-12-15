#include "next_n_line.h"

#include <algorithm>
#include <cstdlib>
#include <fmt/core.h>
#include <functional>
#include <limits>
#include <map>
#include <string>

#include "cache.h"

namespace
{
// Every next_n_line in the simulation, keyed by the name of the cache it is
// attached to. Filled in prefetcher_initialize(); used by next_n_line::find().
std::map<std::string, next_n_line *, std::less<>> &
instances()
{
    static std::map<std::string, next_n_line *, std::less<>> by_cache_name;
    return by_cache_name;
}

// Read an integer knob from the environment. Returns `fallback` if the
// variable is unset or is not a whole number.
int
knob_from_env(const char *name, int fallback)
{
    const char *text = std::getenv(name);
    if (text == nullptr || *text == '\0') {
        return fallback;
    }

    char *end = nullptr;
    long value = std::strtol(text, &end, 10);
    if (*end != '\0') {
        fmt::print("[next_n_line] ignoring {}={} (not a whole number)\n", name,
                   text);
        return fallback;
    }
    // Limit huge values to what an int can hold, so the conversion can't turn
    // them into a different number. set_knobs() then applies the knob's range.
    value = std::clamp<long>(value, std::numeric_limits<int>::min(),
                             std::numeric_limits<int>::max());
    return static_cast<int>(value);
}
} // namespace

next_n_line::~next_n_line()
{
    // Remove only this object's own entry, because a newer cache may have
    // reused the name. Compare pointers instead of looking up the name: the
    // cache may already be partly destroyed, so don't touch intern_ here.
    auto &by_name = instances();
    for (auto entry = by_name.begin(); entry != by_name.end(); ++entry) {
        if (entry->second == this) {
            by_name.erase(entry);
            break;
        }
    }
}

next_n_line *
next_n_line::find(std::string_view cache_name)
{
    auto &by_name = instances();
    auto found = by_name.find(cache_name);
    return found == by_name.end() ? nullptr : found->second;
}

void
next_n_line::set_knobs(int new_degree, int new_distance)
{
    degree = std::clamp(new_degree, 0, MAX_DEGREE);
    distance = std::clamp(new_distance, 1, MAX_DISTANCE);
}

void
next_n_line::prefetcher_initialize()
{
    // Registered here rather than in the constructor: by now the cache has
    // been built in its final place, so `this` and intern_ stay valid for the
    // whole run.
    instances()[intern_->NAME] = this;

    set_knobs(knob_from_env("NNL_DEGREE", degree),
              knob_from_env("NNL_DISTANCE", distance));
    // A global setting compiled into the program (pf_hint_registry.h) wins over the environment.
    if (const auto g = pf_hints::registry(intern_->cpu).nln_global; g != 0) {
        const auto n = pf_hints::decode_nln(g);
        set_knobs(n.degree, n.distance);
        fmt::print("{} next_n_line: compiled global setting\n", intern_->NAME);
    }
    fmt::print("{} next_n_line: degree {} distance {}\n", intern_->NAME,
               degree, distance);

    // Screening pool: off, the stock next line, and a spread of degrees and
    // distances (16 configs, so every set of a 64-set L1I is used).
    std::vector<duel_config> pool;
    for (auto [deg, dist] : {std::pair{0, 1},
                             {1, 1},
                             {2, 1},
                             {4, 1},
                             {8, 1},
                             {16, 1},
                             {1, 2},
                             {2, 2},
                             {4, 2},
                             {8, 2},
                             {2, 4},
                             {4, 4},
                             {8, 4},
                             {16, 4},
                             {4, 8},
                             {8, 8}}) {
        pool.push_back({deg, dist});
    }
    duel.init(intern_->NAME, intern_->NUM_SET, pool, duel_config{degree, distance});

    const int grain = knob_from_env("NNL_PC_GRAIN", 64);
    if (grain < 1 || (grain & (grain - 1)) != 0) {
        fmt::print(stderr, "[next_n_line] NNL_PC_GRAIN={} is not a power of two\n", grain);
        std::exit(1);
    }
    const unsigned shift = static_cast<unsigned>(champsim::lg2(static_cast<uint64_t>(grain)));
    hints.shift = shift;
    pc_stats.shift = shift;
    hints.load("NNL_PC_HINTS", intern_->NAME, duel_config{degree, distance},
               [](const set_duel::KeyValues& kv, duel_config base) {
                   base.degree = std::clamp(set_duel::get_int(kv, "degree", base.degree), 0, MAX_DEGREE);
                   base.distance = std::clamp(set_duel::get_int(kv, "distance", base.distance), 1, MAX_DISTANCE);
                   return base;
               });
    pc_stats.configure("NNL_PC_STATS");
}

next_n_line::duel_config
next_n_line::duel_config::from(const set_duel::KeyValues &kv)
{
    return {std::clamp(set_duel::get_int(kv, "degree", 1), 0, MAX_DEGREE),
            std::clamp(set_duel::get_int(kv, "distance", 1), 1, MAX_DISTANCE)};
}

const std::vector<int> &
next_n_line::duel_config::levels(int knob)
{
    static const std::vector<int> degree_levels{0, 1, 2, 4, 8, 16};
    static const std::vector<int> distance_levels{1, 2, 4, 8};
    return knob == 0 ? degree_levels : distance_levels;
}

std::string
next_n_line::duel_config::str() const
{
    return fmt::format("degree={} distance={}", degree, distance);
}

uint32_t
next_n_line::prefetcher_cache_operate(champsim::address addr,
                                      champsim::address ip, uint8_t cache_hit,
                                      bool useful_prefetch, access_type type,
                                      uint32_t metadata_in)
{
    champsim::block_number line{addr}; // byte address -> cache-line number

    if (in_warmup && !intern_->warmup) {
        in_warmup = false;
        duel.reset_stats();
        pc_stats.reset();
    }
    if (type == access_type::LOAD) {
        pc_stats.record(addr.to<uint64_t>(), cache_hit);
    }

    // Per-function hints compiled into the program: the setting of this code line.
    {
        const auto& lines = pf_hints::registry(intern_->cpu).line_cfg;
        if (!lines.empty()) {
            if (auto it = lines.find(addr.to<uint64_t>() >> 6); it != lines.end()) {
                const auto n = pf_hints::decode_nln(it->second);
                for (int i = 0; i < n.degree; ++i) {
                    if (!prefetch_line(champsim::address{line + (n.distance + i)}, true, metadata_in)) {
                        break;
                    }
                }
                return metadata_in;
            }
        }
    }

    if (const auto* h = hints.find(addr.to<uint64_t>())) {
        for (int i = 0; i < h->degree; ++i) {
            if (!prefetch_line(champsim::address{line + (h->distance + i)}, true, metadata_in)) {
                break;
            }
        }
        return metadata_in;
    }

    if (duel.active()) {
        if (type == access_type::LOAD) {
            duel.on_demand(set_duel::set_of(*intern_, addr),
                           line.to<uint64_t>(), cache_hit, useful_prefetch,
                           ip.to<uint64_t>(),
                           intern_->retired_instruction_counter);
        }
        // Union of every config's candidates; each one is kept only if the
        // config of the set it lands in would request it.
        int reach = 0;
        for (const auto &c : duel.configs()) {
            reach = std::max(reach, c.degree ? c.distance + c.degree - 1 : 0);
        }
        for (int j = 1; j <= reach; ++j) {
            champsim::address target{line + j};
            const long set = set_duel::set_of(*intern_, target);
            const auto &c = duel.for_set(set);
            if (j < c.distance || j >= c.distance + c.degree) {
                continue;
            }
            if (!prefetch_line(target, true, metadata_in)) {
                break;
            }
            duel.on_prefetch(set, (line + j).to<uint64_t>());
        }
        return metadata_in;
    }

    for (int i = 0; i < degree; ++i) {
        // prefetch_line returns false when the prefetch queue is full; the
        // remaining requests for this access would be dropped too, so stop.
        if (!prefetch_line(champsim::address{line + (distance + i)}, true,
                           metadata_in)) {
            break;
        }
    }

    return metadata_in;
}

uint32_t
next_n_line::prefetcher_cache_fill(champsim::address /*addr*/, long /*set*/,
                                   long /*way*/, uint8_t /*prefetch*/,
                                   champsim::address /*evicted_addr*/,
                                   uint32_t metadata_in)
{
    return metadata_in;
}

void
next_n_line::prefetcher_final_stats()
{
    fmt::print("{} next_n_line final knobs: degree {} distance {}\n",
               intern_->NAME, degree, distance);
    duel.finish();
    pc_stats.print(intern_->NAME);
}
