#ifndef PREFETCHER_PC_HINTS_H
#define PREFETCHER_PC_HINTS_H

// Per-instruction (static) prefetcher hints and per-instruction miss counts,
// shared by EDP (L1D) and next_n_line (L1I).
//
// A hint file holds one line per instruction (or code chunk):
//     <pc> key=value key=value ...      # '#' starts a comment
// The keys are the prefetcher's own (EDP: enabled, max_requests, l1_fill;
// next_n_line: degree, distance). Unlisted keys keep the global setting.
//
// Keys are byte addresses shifted right by `shift`: 0 for EDP (one load
// instruction), log2 of the chunk size for next_n_line (a hint covers every
// fetch inside the chunk). An offline tuner picks the instructions; the
// simulator only applies what the file says, so a hint costs nothing at run
// time beyond a table lookup (like a hint bit carried in the instruction).
//
// Stats: with <PREFIX>_PC_STATS=N, the N keys with the most demand misses
// during the measured run (not warmup) are printed at the end as
//     [<cache> pc-stats] key <hex key << shift> accesses=A misses=M

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <unordered_map>
#include <vector>

#include "set_duel.h"

namespace pc_hints
{
template <typename Config>
struct Table {
    unsigned shift = 0;
    std::unordered_map<uint64_t, Config> by_key;

    bool empty() const { return by_key.empty(); }
    const Config*
    find(uint64_t byte_addr) const
    {
        if (by_key.empty())
            return nullptr;
        auto it = by_key.find(byte_addr >> shift);
        return it == by_key.end() ? nullptr : &it->second;
    }

    // parse(kv, base) -> Config: base is the global setting.
    template <typename Parse>
    void
    load(const char* env_var, const std::string& who, const Config& base, Parse parse)
    {
        by_key.clear();
        const char* path = std::getenv(env_var);
        if (path == nullptr || *path == '\0')
            return;
        std::ifstream in(path);
        if (!in) {
            std::fprintf(stderr, "[%s] cannot open %s file %s\n", who.c_str(), env_var, path);
            std::exit(1);
        }
        std::string line;
        while (std::getline(in, line)) {
            line = line.substr(0, line.find('#'));
            const auto start = line.find_first_not_of(" \t");
            if (start == std::string::npos)
                continue;
            const auto end = line.find_first_of(" \t", start);
            const std::string pc_text = line.substr(start, end - start);
            const uint64_t key = std::stoull(pc_text, nullptr, 0) >> shift;
            const auto kv = set_duel::parse_line(end == std::string::npos ? "" : line.substr(end));
            if (by_key.count(key)) {
                std::fprintf(stderr, "[%s] %s: %s listed twice\n", who.c_str(), path, pc_text.c_str());
                std::exit(1);
            }
            by_key.emplace(key, parse(kv, base));
        }
        std::printf("[%s] %zu static hints from %s (grain %u bytes)\n", who.c_str(), by_key.size(), path, 1u << shift);
    }
};

struct Stats {
    unsigned shift = 0;
    std::size_t top = 0;
    struct Count {
        uint64_t accesses = 0, misses = 0;
    };
    std::unordered_map<uint64_t, Count> by_key;

    void
    configure(const char* env_var)
    {
        const char* n = std::getenv(env_var);
        top = (n && *n) ? std::strtoull(n, nullptr, 10) : 0;
    }
    void
    record(uint64_t byte_addr, bool hit)
    {
        if (!top)
            return;
        auto& c = by_key[byte_addr >> shift];
        ++c.accesses;
        c.misses += !hit;
    }
    void reset() { by_key.clear(); }
    void
    print(const std::string& who) const
    {
        if (!top)
            return;
        std::vector<std::pair<uint64_t, Count>> v(by_key.begin(), by_key.end());
        const auto n = std::min(top, v.size());
        std::partial_sort(v.begin(), v.begin() + static_cast<std::ptrdiff_t>(n), v.end(), [](const auto& a, const auto& b) {
            return a.second.misses != b.second.misses ? a.second.misses > b.second.misses : a.first < b.first;
        });
        for (std::size_t i = 0; i < n; ++i)
            std::printf("[%s pc-stats] key %#llx accesses=%llu misses=%llu\n", who.c_str(),
                        static_cast<unsigned long long>(v[i].first << shift), static_cast<unsigned long long>(v[i].second.accesses),
                        static_cast<unsigned long long>(v[i].second.misses));
    }
};
} // namespace pc_hints

#endif
