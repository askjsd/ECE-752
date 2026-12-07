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
//   learn   DUEL_LEARN=1 (both caches) or part of a cache name (L1D, L1I).
//           An online learner. It starts from the prefetcher's own
//           settings (its defaults, or its environment variables) as the
//           "incumbent" and duels it against one "candidate" at a time:
//           DUEL_LEADERS sets each (default num_sets/8), re-drawn every epoch so
//           neither keeps lucky sets; every other set runs the incumbent. When an
//           epoch ends with enough evidence (DUEL_MIN_EVIDENCE leader-set misses,
//           default 64), the candidate replaces the incumbent if it scored
//           DUEL_MARGIN better (default 0.02 = 2%). Candidates change one knob by
//           one coarse level (Config::levels); a knob keeps its direction while it
//           wins and reverses after a loss, and the next knob is tried. It never
//           stops: a trial only costs its leader sets. Score: DUEL_SCORE=misses
//           (default: demand misses in the leader sets, fewer is better) or blocks
//           (the per-block prefetch score above). Epoch length: DUEL_EPOCH demand
//           accesses, or DUEL_EPOCH_MISSES leader-set misses if set (decide on
//           every N misses). A win is confirmed by swapping roles for one more
//           decision (the old setting becomes the candidate) and undone if the old
//           setting wins back (DUEL_CONFIRM=0 turns this off). DUEL_VERBOSE=1 prints
//           every decision. DUEL_CANDIDATES=k duels k one-knob candidates at once
//           (each with DUEL_LEADERS sets). Knobs whose cost is shared by the whole
//           cache (Config::global, e.g. the data prefetcher's on/off and fill
//           cutoff) are not duelled by sets; they stay at the start unless
//           DUEL_TIME_EVERY is set (experimental: in tests it kept choosing "off",
//           because cycles per access is skewed by missed accesses that retry their
//           tag check and count again): then every DUEL_TIME_EVERY decisions the
//           whole cache runs incumbent and candidate in turn, A B B A, for
//           DUEL_TIME_WINDOW demand accesses each, and the one with fewer cycles
//           wins (a candidate window DUEL_TIME_ABORT slower after a quarter is cut
//           short). After each switch DUEL_TIME_SETTLE accesses (default one
//           window) are not measured, so the old setting's prefetches can drain. DUEL_KNOBS_L1D=1,2 (or DUEL_KNOBS for every cache)
//           limits learning to those knob indices; the others stay at the start.
//           Config must also provide: static bool global(int knob); static constexpr int knob_count; static const
//           std::vector<int>& levels(int knob); int get(int) const; void set(int, int).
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
#include <functional>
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

enum class Mode { off, screen, duel, learn };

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
         const std::vector<Config>& pool, const Config& start = Config{})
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
        } else if (const char* l = std::getenv("DUEL_LEARN");
                   l && std::string(l) != "0" && (std::string(l) == "1" || name_.find(l) != std::string::npos)) {
            mode_ = Mode::learn;
            init_learn(start);
            return;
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

    // Which config (index into configs()) governs prefetches into `set`.
    int
    index_for_set(long set) const
    {
        if (time_trial_)
            return time_candidate_window() ? 1 : 0;
        const int owner = owner_[static_cast<std::size_t>(set)];
        return owner >= 0 ? owner : winner_;
    }

    // The config that governs prefetches into `set`.
    const Config&
    for_set(long set) const
    {
        if (time_trial_) // the whole cache runs one setting during a time trial
            return configs_[time_candidate_window() ? 1 : 0];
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
        if (mode_ == Mode::learn) {
            if (time_trial_) {
                time_trial_access();
                return;
            }
            if (owner >= 0 && !hit)
                ++epoch_misses_seen_;
            ++accesses_;
            const bool due = epoch_misses_ ? epoch_misses_seen_ >= epoch_misses_ : accesses_ % epoch_accesses_ == 0;
            if (due)
                end_learn_epoch();
            return;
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
        if (mode_ == Mode::learn) {
            fmt::print("[set_duel {}] learn: {} decisions, {} accepted, {} not confirmed, {} epochs without enough evidence, "
                       "{} time trials ({} accepted); final {}\n",
                       name_, decisions_, accepted_, reverted_, deferred_, time_trials_, time_accepted_, configs_[0].str());
            return;
        }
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
    init_learn(const Config& start)
    {
        auto env = [](const char* k, double d) { const char* v = std::getenv(k); return v ? std::strtod(v, nullptr) : d; };
        candidates_ = std::max(1, static_cast<int>(env("DUEL_CANDIDATES", 1)));
        leaders_per_config_ = std::max(1L, static_cast<long>(env("DUEL_LEADERS", static_cast<double>(std::max(1L, num_sets_ / 8)))));
        if ((candidates_ + 1) * leaders_per_config_ > num_sets_) {
            fmt::print(stderr, "[set_duel] {}: {} candidates x {} leader sets do not fit in {} sets\n", name_, candidates_,
                       leaders_per_config_, num_sets_);
            std::exit(1);
        }
        epoch_misses_ = static_cast<uint64_t>(env("DUEL_EPOCH_MISSES", 0));
        min_evidence_ = static_cast<uint64_t>(env("DUEL_MIN_EVIDENCE", 64));
        margin_ = env("DUEL_MARGIN", 0.02);
        verbose_ = env("DUEL_VERBOSE", 0) != 0;
        confirm_ = env("DUEL_CONFIRM", 1) != 0;
        time_window_ = static_cast<uint64_t>(env("DUEL_TIME_WINDOW", 4096));
        time_every_ = static_cast<int>(env("DUEL_TIME_EVERY", 0)); // 0: global knobs stay at the start
        time_abort_ = env("DUEL_TIME_ABORT", 0.25);
        time_settle_ = static_cast<uint64_t>(env("DUEL_TIME_SETTLE", static_cast<double>(time_window_)));
        const char* sc = std::getenv("DUEL_SCORE");
        score_blocks_ = sc && std::string(sc) == "blocks";
        bits_ = 0;
        while ((1L << bits_) < num_sets_)
            ++bits_;
        dir_.assign(Config::knob_count, 1);
        learnable_.assign(Config::knob_count, true);
        // DUEL_KNOBS_<cache suffix>=0,1 or DUEL_KNOBS=... : only these knobs are learned
        const std::string suffix = name_.substr(name_.find('_') + 1); // cpu0_L1D -> L1D
        const char* kn = std::getenv(("DUEL_KNOBS_" + suffix).c_str());
        if (!kn)
            kn = std::getenv("DUEL_KNOBS");
        if (kn) {
            std::fill(learnable_.begin(), learnable_.end(), false);
            std::stringstream ks(kn);
            std::string item;
            while (std::getline(ks, item, ','))
                if (!item.empty() && std::stoi(item) >= 0 && std::stoi(item) < Config::knob_count)
                    learnable_[static_cast<std::size_t>(std::stoi(item))] = true;
        }
        configs_ = {start};
        propose();
        winner_ = 0;
        reassign();
        fmt::print("[set_duel {}] mode learn: start {}, {} candidate(s), {} leader sets each, score {}, epoch {} {}, "
                   "min evidence {} misses, margin {}, global knobs by time trial every {} decisions ({} accesses per window)\n",
                   name_, start.str(), candidates_, leaders_per_config_, score_blocks_ ? "blocks" : "misses",
                   epoch_misses_ ? epoch_misses_ : epoch_accesses_, epoch_misses_ ? "leader misses" : "accesses",
                   min_evidence_, margin_, time_every_, time_window_);
    }

    // Index of v in a knob's levels, or of the nearest level.
    static int level_of(int knob, int v)
    {
        const auto& L = Config::levels(knob);
        int best = 0;
        for (int i = 0; i < static_cast<int>(L.size()); ++i)
            if (std::abs(L[static_cast<std::size_t>(i)] - v) < std::abs(L[static_cast<std::size_t>(best)] - v))
                best = i;
        return best;
    }

    // The incumbent with `knob` moved one level in direction `d`, if that exists.
    bool step(int knob, int d, Config& out) const
    {
        const auto& L = Config::levels(knob);
        const int next = level_of(knob, configs_[0].get(knob)) + d;
        if (next < 0 || next >= static_cast<int>(L.size()))
            return false;
        out = configs_[0];
        out.set(knob, L[static_cast<std::size_t>(next)]);
        return !(out == configs_[0]);
    }

    // Set-local candidates: one knob, one level each. The last winning move comes
    // first (momentum), then the knobs in turn, each knob's preferred direction first.
    void
    propose()
    {
        configs_.resize(1);
        moves_.clear();
        auto add = [&](int k, int d) {
            Config c;
            if (static_cast<int>(moves_.size()) >= candidates_ || !learnable_[static_cast<std::size_t>(k)] ||
                Config::global(k) || !step(k, d, c))
                return;
            for (const auto& m : moves_)
                if (m.first == k && m.second == d)
                    return;
            configs_.push_back(c);
            moves_.emplace_back(k, d);
        };
        if (momentum_.first >= 0)
            add(momentum_.first, momentum_.second);
        for (int i = 0; i < Config::knob_count && static_cast<int>(moves_.size()) < candidates_; ++i) {
            const int k = (knob_ + i) % Config::knob_count;
            add(k, dir_[static_cast<std::size_t>(k)]);
            add(k, -dir_[static_cast<std::size_t>(k)]);
        }
        knob_ = (knob_ + 1) % Config::knob_count;
        learn_acc_.assign(configs_.size(), Outcomes{});
        epoch_.assign(configs_.size(), Outcomes{});
        total_.assign(configs_.size(), Outcomes{});
        score_.assign(configs_.size(), 0.0);
        winner_epochs_.assign(configs_.size(), 0);
    }

    double learn_score(const Outcomes& o) const
    {
        return score_blocks_ ? o.score() : -static_cast<double>(o.misses);
    }

    bool beats(const Outcomes& cand, const Outcomes& inc) const
    {
        if (score_blocks_)
            return cand.score() > inc.score() + margin_ * std::max(std::abs(inc.score()), 1.0);
        return static_cast<double>(cand.misses) < static_cast<double>(inc.misses) * (1 - margin_);
    }

    void
    end_learn_epoch()
    {
        ++epoch_count_;
        epoch_misses_seen_ = 0;
        uint64_t evidence = 0;
        for (std::size_t i = 0; i < configs_.size(); ++i) {
            auto& acc = learn_acc_[i];
            const auto& e = epoch_[i];
            acc.misses += e.misses;
            acc.accesses += e.accesses;
            acc.timely += e.timely;
            acc.late += e.late;
            acc.useless += e.useless;
            acc.issued += e.issued;
            epoch_[i] = Outcomes{};
            evidence += acc.misses;
        }
        reassign(); // new random leader sets for the next epoch either way
        if (configs_.size() < 2) { // nothing set-local to try: maybe a time trial
            if (time_every_ > 0 && ++since_time_ >= time_every_)
                start_time_trial();
            else
                propose();
            reassign();
            return;
        }
        if (evidence < min_evidence_) {
            ++deferred_; // too little to judge: keep collecting
            return;
        }
        std::size_t best = 1;
        for (std::size_t i = 2; i < configs_.size(); ++i)
            if (learn_score(learn_acc_[i]) > learn_score(learn_acc_[best]))
                best = i;
        bool wins = beats(learn_acc_[best], learn_acc_[0]);
        ++decisions_;
        if (verbose_) {
            fmt::print("[set_duel {}] epoch {}: {} misses={}", name_, epoch_count_, configs_[0].str(), learn_acc_[0].misses);
            for (std::size_t i = 1; i < configs_.size(); ++i)
                fmt::print(" | {} misses={}", configs_[i].str(), learn_acc_[i].misses);
            fmt::print(" -> {}\n", confirming_ ? (wins ? "old setting wins back" : "confirmed") : (wins ? "switch" : "keep"));
        }
        tracked_.clear(); // outcomes of old prefetches would credit the wrong config
        order_.clear();
        if (confirm_ && !confirming_ && wins) {
            // Swap roles: the winner runs everywhere, the old setting gets the leader
            // sets. A minority of leader sets can look better just for being the
            // minority; if the old setting now wins back, it was that, not a real gain.
            pending_move_ = moves_[best - 1];
            configs_ = {configs_[best], configs_[0]};
            learn_acc_.assign(2, Outcomes{});
            epoch_.assign(2, Outcomes{});
            confirming_ = true;
            reassign();
            return;
        }
        const bool was_confirming = confirming_;
        const std::pair<int, int> move = was_confirming ? pending_move_ : moves_[best - 1];
        if (was_confirming) {
            confirming_ = false;
            if (wins) { // the old setting won back: not a real gain, undo
                configs_[0] = configs_[1];
                ++reverted_;
            }
            wins = !wins;
        } else if (wins) {
            configs_[0] = configs_[best];
        }
        if (wins) {
            ++accepted_;
            momentum_ = move; // try the same knob, same direction again
            dir_[static_cast<std::size_t>(move.first)] = move.second;
        } else {
            momentum_ = {-1, 0};
            if (was_confirming)
                dir_[static_cast<std::size_t>(move.first)] = -move.second;
            else
                for (const auto& m : moves_)
                    dir_[static_cast<std::size_t>(m.first)] = -m.second; // the other way next time
        }
        if (time_every_ > 0 && ++since_time_ >= time_every_)
            start_time_trial();
        else
            propose();
        reassign();
    }

    // ---- time trials, for knobs whose cost is shared by the whole cache ----------
    // The whole cache alternates incumbent (A) and candidate (B) in windows of
    // time_window_ demand accesses, A B B A, and the candidate wins if its windows
    // take fewer cycles. A candidate window already much slower is cut short.
    void
    start_time_trial()
    {
        since_time_ = 0;
        configs_.resize(1);
        Config c;
        if (clock_) {
            for (int i = 0; i < Config::knob_count; ++i) {
                const int k = (time_knob_ + i) % Config::knob_count;
                if (!Config::global(k) || !learnable_[static_cast<std::size_t>(k)])
                    continue;
                const int d = dir_[static_cast<std::size_t>(k)];
                const int use = step(k, d, c) ? d : (step(k, -d, c) ? -d : 0);
                if (use == 0)
                    continue;
                step(k, use, c);
                time_knob_ = (k + 1) % Config::knob_count;
                time_move_ = {k, use};
                configs_ = {configs_[0], c};
                time_trial_ = true;
                owner_.assign(static_cast<std::size_t>(num_sets_), -1); // no leader sets during a time trial
                epoch_.assign(2, Outcomes{});
                time_window_idx_ = 0;
                time_cycles_[0] = time_cycles_[1] = 0;
                time_accesses_ = 0;
                time_start_ = clock_();
                return;
            }
        }
        propose(); // no global knob to try
    }

    // Window w of a time trial runs the candidate? A B B A.
    bool time_candidate_window() const { return time_window_idx_ == 1 || time_window_idx_ == 2; }

    void
    time_trial_access()
    {
        const uint64_t now = clock_();
        if (time_settling_ > 0) { // just switched: let the old setting's prefetches drain
            --time_settling_;
            time_start_ = now;
            return;
        }
        ++time_accesses_;
        const bool cand = time_candidate_window();
        if (cand && time_accesses_ == time_window_ / 4 && time_cycles_[0] > 0) {
            const double a_rate = static_cast<double>(time_cycles_[0]) / static_cast<double>(time_window_);
            const double b_rate = static_cast<double>(now - time_start_) / static_cast<double>(time_accesses_);
            if (b_rate > a_rate * (1 + time_abort_)) {
                end_time_trial(false, a_rate, b_rate);
                return;
            }
        }
        if (time_accesses_ < time_window_)
            return;
        time_cycles_[cand ? 1 : 0] += now - time_start_;
        time_start_ = now;
        time_accesses_ = 0;
        if (++time_window_idx_ < 4) {
            if (time_window_idx_ == 1 || time_window_idx_ == 3) // A->B or B->A: settle first
                time_settling_ = time_settle_;
            return;
        }
        const double a = static_cast<double>(time_cycles_[0]), b = static_cast<double>(time_cycles_[1]);
        end_time_trial(b < a * (1 - margin_), a / (2.0 * static_cast<double>(time_window_)),
                       b / (2.0 * static_cast<double>(time_window_)));
    }

    void
    end_time_trial(bool wins, double a_rate, double b_rate)
    {
        time_trial_ = false;
        ++time_trials_;
        if (verbose_)
            fmt::print("[set_duel {}] time trial: {} {:.2f} cycles/access vs {} {:.2f} -> {}\n", name_, configs_[0].str(), a_rate,
                       configs_[1].str(), b_rate, wins ? "switch" : "keep");
        if (wins) {
            configs_[0] = configs_[1];
            ++time_accepted_;
            dir_[static_cast<std::size_t>(time_move_.first)] = time_move_.second;
        } else {
            dir_[static_cast<std::size_t>(time_move_.first)] = -time_move_.second;
        }
        tracked_.clear();
        order_.clear();
        propose();
        reassign();
    }

    void
    reassign()
    {
        if (mode_ == Mode::learn) { // incumbent and candidate leaders, re-drawn every epoch
            owner_.assign(static_cast<std::size_t>(num_sets_), -1);
            const uint64_t key = (epoch_count_ + 1) * 0xD1B54A32D192ED03ULL;
            for (long s = 0; s < num_sets_; ++s) {
                const long p = perm(s, key);
                const long n = static_cast<long>(configs_.size());
                if (n > 1 && p < n * leaders_per_config_)
                    owner_[static_cast<std::size_t>(s)] = static_cast<int>(p % n);
            }
            return;
        }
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
    // learn mode
    std::vector<int> dir_;
    std::vector<bool> learnable_;
    int knob_ = 0, candidates_ = 1;
    uint64_t epoch_misses_ = 0, epoch_misses_seen_ = 0, min_evidence_ = 64;
    double margin_ = 0.02;
    bool verbose_ = false, score_blocks_ = false;
    std::vector<Outcomes> learn_acc_;
    std::vector<std::pair<int, int>> moves_; // (knob, direction) of each candidate
    std::pair<int, int> momentum_{-1, 0}, pending_move_{-1, 0};
    uint64_t decisions_ = 0, accepted_ = 0, deferred_ = 0, reverted_ = 0;
    bool confirm_ = true, confirming_ = false;
    // time trials
    std::function<uint64_t()> clock_;
    bool time_trial_ = false;
    int time_every_ = 0, since_time_ = 0, time_knob_ = 0, time_window_idx_ = 0;
    std::pair<int, int> time_move_{-1, 0};
    uint64_t time_window_ = 4096, time_accesses_ = 0, time_start_ = 0, time_cycles_[2] = {0, 0};
    uint64_t time_trials_ = 0, time_accepted_ = 0;
    double time_abort_ = 0.25;
    uint64_t time_settle_ = 4096, time_settling_ = 0;

  public:
    // A cycle counter, for time trials (without one, global knobs are not learned).
    void set_clock(std::function<uint64_t()> c) { clock_ = std::move(c); }
};
} // namespace set_duel

#endif
