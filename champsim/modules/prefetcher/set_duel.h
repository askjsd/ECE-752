#ifndef SET_DUEL_H
#define SET_DUEL_H

// Set dueling between prefetcher knob configurations, shared by the prefetchers
// that support it (next_n_line in L1I, edp in L1D).
//
// A configuration ("config") is one full set of a prefetcher's knob values. Every
// cache set is either a leader of one config or a follower:
//
//   * A prefetch candidate is kept or dropped (and its fill level chosen) by the
//     config of the set its *target* line maps to, so a leader set only ever
//     receives its own config's prefetches.
//   * Each config is scored on the prefetches it issued into its leader sets,
//     block by block (below). Followers use the config with the best recent score.
//
// Per-block scoring. Every block a config prefetches into one of its leader sets
// is remembered until HISTORY (fixed, 512) more prefetches into leader sets have
// been issued. Its outcome:
//
//   timely   a demand access hits the line and the cache marks it as brought in
//            by a prefetch and not yet used                          +1
//   late     a demand access misses on it: the prefetch was still in flight, or
//            it filled only the next level (EDP's L2 requests)        +1/2
//   useless  no demand access to it before it leaves the history      -1
//
// A demand hit on a block that was already in the cache (the prefetch was
// redundant) counts for nothing. score = timely + late/2 - useless, higher is
// better; a config that issues nothing scores 0, so a harmful one ranks below
// "off". Demand misses are still counted and printed, but do not decide.
//
// Modes (chosen from the environment when the prefetcher initializes):
//
//   screen  DUEL_SCREEN_OUT=<prefix>. The learning run. Every set is a leader;
//           a pool of candidate configs (built in, or DUEL_POOL=<prefix>) shares
//           the sets, and the assignment is reshuffled every epoch so no config
//           keeps an unlucky set. At the end the configs are written, best score
//           first, to <prefix>.<cache name>.
//   duel    DUEL_CONFIGS=<prefix>. Reads the first DUEL_N (default 4) configs of
//           <prefix>.<cache name>. Each gets num_sets/16 leader sets (at least 1);
//           the rest follow the config with the best score (halved every epoch,
//           then that epoch's outcomes added).
//   off     neither variable set: the prefetcher behaves as before.
//
// DUEL_EPOCH sets the epoch length in demand accesses to the cache (default 8192).
// DUEL_PC_STATS=K also prints the K instructions with the most demand misses.
//
// File format: one config per line, "key=value key=value ...", '#' starts a comment.
// Extra keys (such as score=) are ignored when reading.

#include <algorithm>
#include <cstdint>
#include <cstdlib>
#include <deque>
#include <fstream>
#include <map>
#include <sstream>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

#include <fmt/core.h>

#include "address.h"
#include "util/bits.h"

namespace set_duel
{
// Prefetched blocks remembered per cache: 512 = the line capacity of the 32 KiB
// L1D and L1I. A prefetch not used by then has most likely been evicted unused.
constexpr std::size_t HISTORY = 512;
constexpr double LATE_CREDIT = 0.5;
constexpr double USELESS_PENALTY = 1.0;

// The set an address maps to in `cache` (same as CACHE::get_set_index, which is
// private).
template <typename Cache, typename Address>
long
set_of(const Cache& cache, Address a)
{
    return static_cast<long>(
        a.slice(champsim::dynamic_extent{cache.OFFSET_BITS, champsim::lg2(cache.NUM_SET)})
            .template to<uint64_t>());
}

enum class Mode { off, screen, duel };

using KeyValues = std::map<std::string, std::string>;

inline KeyValues
parse_line(const std::string& raw)
{
    KeyValues kv;
    std::stringstream ss(raw.substr(0, raw.find('#')));
    std::string item;
    while (ss >> item) {
        const auto eq = item.find('=');
        if (eq != std::string::npos)
            kv[item.substr(0, eq)] = item.substr(eq + 1);
    }
    return kv;
}

inline int
get_int(const KeyValues& kv, const char* key, int fallback)
{
    auto it = kv.find(key);
    if (it == kv.end())
        return fallback;
    try {
        return std::stoi(it->second);
    } catch (...) {
        fmt::print(stderr, "[set_duel] bad value {}={}\n", key, it->second);
        std::exit(1);
    }
}

// Outcome counts of one config's prefetches.
struct Outcomes {
    uint64_t issued = 0, timely = 0, late = 0, useless = 0, redundant = 0, misses = 0, accesses = 0;
    double score() const
    {
        return static_cast<double>(timely) + LATE_CREDIT * static_cast<double>(late) -
               USELESS_PENALTY * static_cast<double>(useless);
    }
};

// Config must provide:
//   static Config from(const KeyValues&);   std::string str() const;
//   bool operator==(const Config&) const;
template <typename Config>
class Duel
{
  public:
    // Read the mode from the environment. `pool` is the built-in screening pool.
    void
    init(const std::string& cache_name, long num_sets,
         const std::vector<Config>& pool)
    {
        name_ = cache_name;
        num_sets_ = num_sets;
        if (const char* e = std::getenv("DUEL_EPOCH"))
            epoch_accesses_ = std::max<uint64_t>(1, std::strtoull(e, nullptr, 10));
        if (const char* k = std::getenv("DUEL_PC_STATS"))
            pc_top_ = std::strtoull(k, nullptr, 10);
        const char* screen = std::getenv("DUEL_SCREEN_OUT");
        const char* duel = std::getenv("DUEL_CONFIGS");
        if (screen && duel) {
            fmt::print(stderr, "[set_duel] set DUEL_SCREEN_OUT or DUEL_CONFIGS, not both\n");
            std::exit(1);
        }
        if (screen) {
            mode_ = Mode::screen;
            out_path_ = std::string(screen) + "." + name_;
            configs_ = pool;
            if (const char* p = std::getenv("DUEL_POOL"))
                configs_ = read(std::string(p) + "." + name_, 0);
        } else if (duel) {
            mode_ = Mode::duel;
            long n = 4;
            if (const char* e = std::getenv("DUEL_N"))
                n = std::max(1L, std::strtol(e, nullptr, 10));
            configs_ = read(std::string(duel) + "." + name_, static_cast<std::size_t>(n));
        } else {
            return;
        }
        if (configs_.empty()) {
            fmt::print(stderr, "[set_duel] {}: no configs\n", name_);
            std::exit(1);
        }
        const auto n = static_cast<long>(configs_.size());
        if (mode_ == Mode::screen && n > num_sets_) {
            fmt::print(stderr, "[set_duel] {}: {} configs but only {} sets\n", name_, n, num_sets_);
            std::exit(1);
        }
        leaders_per_config_ = mode_ == Mode::screen ? num_sets_ / n : std::max(1L, num_sets_ / 16);
        if (mode_ == Mode::duel && leaders_per_config_ * n > num_sets_) {
            fmt::print(stderr, "[set_duel] {}: {} configs need more leader sets than {} sets\n", name_, n, num_sets_);
            std::exit(1);
        }
        bits_ = 0;
        while ((1L << bits_) < num_sets_)
            ++bits_;
        epoch_.assign(configs_.size(), Outcomes{});
        total_.assign(configs_.size(), Outcomes{});
        score_.assign(configs_.size(), 0.0);
        winner_epochs_.assign(configs_.size(), 0);
        reassign();
        fmt::print("[set_duel {}] mode {} with {} configs, {} leader sets each, epoch {} accesses, history {} blocks\n",
                   name_, mode_ == Mode::screen ? "screen" : "duel", n, leaders_per_config_,
                   epoch_accesses_, HISTORY);
        for (std::size_t i = 0; i < configs_.size(); ++i)
            fmt::print("[set_duel {}]   config {}: {}\n", name_, i, configs_[i].str());
    }

    bool active() const { return mode_ != Mode::off; }
    Mode mode() const { return mode_; }

    // The config that governs prefetches into `set`.
    const Config&
    for_set(long set) const
    {
        const int owner = owner_[static_cast<std::size_t>(set)];
        return configs_[static_cast<std::size_t>(owner >= 0 ? owner : winner_)];
    }

    // Every config, so a prefetcher can generate the union of their candidates.
    const std::vector<Config>& configs() const { return configs_; }

    // A prefetch for `block` (a cache-line number) mapping to `set` was issued.
    void
    on_prefetch(long set, uint64_t block)
    {
        if (mode_ == Mode::off)
            return;
        const int owner = owner_[static_cast<std::size_t>(set)];
        if (owner < 0 || tracked_.count(block))
            return; // followers are not scored; a block already tracked keeps its first entry
        ++epoch_[static_cast<std::size_t>(owner)].issued;
        ++total_[static_cast<std::size_t>(owner)].issued;
        tracked_[block] = {owner, ++seq_};
        order_.emplace_back(block, seq_);
        while (order_.size() > HISTORY) {
            const auto [old, s] = order_.front();
            order_.pop_front();
            auto it = tracked_.find(old);
            if (it != tracked_.end() && it->second.second == s) { // never used: useless
                ++epoch_[static_cast<std::size_t>(it->second.first)].useless;
                ++total_[static_cast<std::size_t>(it->second.first)].useless;
                tracked_.erase(it);
            }
        }
    }

    // One demand access to `block` in `set`. useful_prefetch: the cache found the
    // line marked as prefetched and not yet used. Ends the epoch when due.
    void
    on_demand(long set, uint64_t block, bool hit, bool useful_prefetch, uint64_t pc)
    {
        if (mode_ == Mode::off)
            return;
        if (pc_top_) {
            auto& st = pc_stats_[pc];
            ++st.first;
            st.second += !hit;
        }
        const int owner = owner_[static_cast<std::size_t>(set)];
        if (owner >= 0) {
            ++epoch_[static_cast<std::size_t>(owner)].accesses;
            ++total_[static_cast<std::size_t>(owner)].accesses;
            if (!hit) {
                ++epoch_[static_cast<std::size_t>(owner)].misses;
                ++total_[static_cast<std::size_t>(owner)].misses;
            }
        }
        if (auto it = tracked_.find(block); it != tracked_.end()) {
            const auto i = static_cast<std::size_t>(it->second.first);
            if (hit && useful_prefetch) {
                ++epoch_[i].timely;
                ++total_[i].timely;
            } else if (!hit) {
                ++epoch_[i].late;
                ++total_[i].late;
            } else {
                ++epoch_[i].redundant;
                ++total_[i].redundant;
            }
            tracked_.erase(it); // its order_ entry is skipped when it ages out
        }
        if (++accesses_ % epoch_accesses_ == 0)
            end_epoch();
    }

    // Statistics are reset at the end of warmup, like ChampSim's own.
    void
    reset_stats()
    {
        std::fill(total_.begin(), total_.end(), Outcomes{});
        std::fill(winner_epochs_.begin(), winner_epochs_.end(), 0);
        pc_stats_.clear();
    }

    // Print results; in screen mode also write the ranked list.
    void
    finish()
    {
        if (mode_ == Mode::off)
            return;
        std::vector<std::size_t> order(configs_.size());
        for (std::size_t i = 0; i < order.size(); ++i)
            order[i] = i;
        std::stable_sort(order.begin(), order.end(), [&](auto a, auto b) {
            return total_[a].score() > total_[b].score();
        });
        auto stats = [&](std::size_t i) {
            const auto& t = total_[i];
            return fmt::format("score={:.1f} issued={} timely={} late={} useless={} redundant={} misses={} accesses={}",
                               t.score(), t.issued, t.timely, t.late, t.useless, t.redundant, t.misses, t.accesses);
        };
        for (auto i : order)
            fmt::print("[set_duel {}] config {} {} {} won_epochs={}\n", name_, i, configs_[i].str(), stats(i),
                       winner_epochs_[i]);
        if (mode_ == Mode::duel)
            fmt::print("[set_duel {}] final winner: config {} {}\n", name_, winner_, configs_[static_cast<std::size_t>(winner_)].str());
        if (mode_ == Mode::screen) {
            std::ofstream out(out_path_);
            if (!out) {
                fmt::print(stderr, "[set_duel] cannot write {}\n", out_path_);
                std::exit(1);
            }
            out << "# " << name_ << " screening: best prefetch score first (timely + late/2 - useless)\n";
            for (auto i : order)
                out << configs_[i].str() << " " << stats(i) << "\n";
            fmt::print("[set_duel {}] wrote {}\n", name_, out_path_);
        }
        if (pc_top_) {
            std::vector<std::pair<uint64_t, std::pair<uint64_t, uint64_t>>> top(pc_stats_.begin(), pc_stats_.end());
            const auto n = std::min<std::size_t>(pc_top_, top.size());
            std::partial_sort(top.begin(), top.begin() + static_cast<std::ptrdiff_t>(n), top.end(), [](const auto& a, const auto& b) {
                return a.second.second != b.second.second ? a.second.second > b.second.second : a.first < b.first;
            });
            for (std::size_t i = 0; i < n; ++i)
                fmt::print("[set_duel {}] pc {:#x} accesses={} misses={}\n", name_, top[i].first,
                           top[i].second.first, top[i].second.second);
        }
    }

  private:
    // A bijection on [0, 2^bits) keyed by `key`, to spread leaders over the sets.
    long
    perm(long s, uint64_t key) const
    {
        const uint64_t m = (1ULL << bits_) - 1;
        uint64_t x = (static_cast<uint64_t>(s) + key) & m;
        x = (x * 0x9E3779B97F4A7C15ULL) & m;
        x ^= x >> (bits_ / 2 + 1);
        x = (x * 0xBF58476D1CE4E5B9ULL) & m;
        x ^= x >> (bits_ / 2 + 1);
        return static_cast<long>(x);
    }

    void
    reassign()
    {
        owner_.assign(static_cast<std::size_t>(num_sets_), -1);
        const long n = static_cast<long>(configs_.size());
        const uint64_t key = mode_ == Mode::screen ? epoch_count_ * 0xD1B54A32D192ED03ULL : 0x5eedULL;
        for (long s = 0; s < num_sets_; ++s) {
            const long p = perm(s, key);
            if (p < n * leaders_per_config_)
                owner_[static_cast<std::size_t>(s)] = static_cast<int>(p % n);
        }
    }

    void
    end_epoch()
    {
        for (std::size_t i = 0; i < configs_.size(); ++i) {
            score_[i] = score_[i] / 2 + epoch_[i].score();
            epoch_[i] = Outcomes{};
        }
        winner_ = static_cast<int>(std::max_element(score_.begin(), score_.end()) - score_.begin());
        ++winner_epochs_[static_cast<std::size_t>(winner_)];
        ++epoch_count_;
        if (mode_ == Mode::screen)
            reassign(); // a fresh, independent assignment of sets to configs
    }

    std::vector<Config>
    read(const std::string& path, std::size_t limit) const
    {
        std::ifstream in(path);
        if (!in) {
            fmt::print(stderr, "[set_duel] cannot open {}\n", path);
            std::exit(1);
        }
        std::vector<Config> out;
        std::string line;
        while (std::getline(in, line) && (limit == 0 || out.size() < limit)) {
            const auto kv = parse_line(line);
            if (kv.empty())
                continue;
            const auto c = Config::from(kv);
            if (std::find(out.begin(), out.end(), c) == out.end())
                out.push_back(c);
        }
        return out;
    }

    Mode mode_ = Mode::off;
    std::string name_, out_path_;
    long num_sets_ = 0;
    int bits_ = 0;
    long leaders_per_config_ = 0;
    uint64_t epoch_accesses_ = 8192;
    uint64_t accesses_ = 0, epoch_count_ = 0, seq_ = 0;
    std::vector<Config> configs_;
    std::vector<int> owner_; // per set: leader of config i, or -1 (follower)
    std::vector<Outcomes> epoch_, total_;
    std::vector<uint64_t> winner_epochs_;
    std::vector<double> score_;
    int winner_ = 0;
    // prefetched block -> (config, sequence number); order_ holds them oldest first
    std::unordered_map<uint64_t, std::pair<int, uint64_t>> tracked_;
    std::deque<std::pair<uint64_t, uint64_t>> order_;
    std::size_t pc_top_ = 0;
    std::unordered_map<uint64_t, std::pair<uint64_t, uint64_t>> pc_stats_;
};
} // namespace set_duel

#endif
