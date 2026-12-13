// Unit test for modules/prefetcher/set_duel.h (no simulator needed).
// Build and run: bash champsim/tests/run_set_duel_test.sh <champsim build dir>
#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <vector>

#include "../modules/prefetcher/set_duel.h"

struct Cfg
{
    int v = 0;
    static constexpr int knob_count = 1;
    static bool
    global(int)
    {
        return false;
    }
    static const std::vector<int> &
    levels(int)
    {
        static const std::vector<int> L{0, 1, 2, 3};
        return L;
    }
    int
    get(int) const
    {
        return v;
    }
    void
    set(int, int x)
    {
        v = x;
    }
    static Cfg
    from(const set_duel::KeyValues &kv)
    {
        return {set_duel::get_int(kv, "v", 0)};
    }
    std::string
    str() const
    {
        return "v=" + std::to_string(v);
    }
    bool
    operator==(const Cfg &o) const
    {
        return v == o.v;
    }
};

static std::vector<Cfg>
pool(int n)
{
    std::vector<Cfg> p;
    for (int i = 0; i < n; ++i) {
        p.push_back({i});
    }
    return p;
}

static void
clear_env()
{
    for (const char *k : {"DUEL_SCREEN_OUT", "DUEL_CONFIGS", "DUEL_N",
                          "DUEL_POOL", "DUEL_EPOCH", "DUEL_PC_STATS"}) {
        unsetenv(k);
    }
}

int
main()
{
    const std::string prefix = "/tmp/test_set_duel_list";
    const long sets = 64;

    // off: inactive without environment variables
    clear_env();
    {
        set_duel::Duel<Cfg> d;
        d.init("C", sets, pool(4));
        assert(!d.active());
    }

    // screen: every set is a leader, 4 per config; reshuffled each epoch; the
    // config whose sets miss least is written first
    clear_env();
    setenv("DUEL_SCREEN_OUT", prefix.c_str(), 1);
    setenv("DUEL_EPOCH", "64", 1);
    {
        set_duel::Duel<Cfg> d;
        d.init("C", sets, pool(16));
        assert(d.active() && d.mode() == set_duel::Mode::screen);
        std::vector<int> owners0;
        for (long s = 0; s < sets; ++s) {
            owners0.push_back(d.for_set(s).v);
        }
        std::vector<int> count(16, 0);
        for (int o : owners0) {
            ++count[o];
        }
        for (int c : count) {
            assert(c == 4);
        }
        // every set gets a prefetch each round; config 5's are used (timely
        // hit), everyone else's are never touched and age out of the history
        // (useless)
        uint64_t block = 1;
        for (int e = 0; e < 50; ++e) {
            for (long s = 0; s < sets; ++s) {
                const bool good = d.for_set(s).v == 5;
                d.on_prefetch(s, block);
                if (good) {
                    d.on_demand(s, block, true, true, 0);
                } else {
                    d.on_demand(s, 1u << 30, true, false,
                                0); // an unrelated access
                }
                ++block;
            }
        }
        bool reshuffled = false;
        for (long s = 0; s < sets; ++s) {
            reshuffled |=
                d.for_set(s).v != owners0[static_cast<std::size_t>(s)];
        }
        assert(reshuffled);
        d.finish();
        std::ifstream in(prefix + ".C");
        std::string header, first;
        std::getline(in, header);
        std::getline(in, first);
        assert(first.rfind("v=5 ", 0) == 0);
    }

    // duel: the first DUEL_N configs of the list; 4 leader sets each, the
    // other 48 follow the config whose leaders missed least
    clear_env();
    {
        std::ofstream out(prefix + ".D");
        out << "# comment\nv=7 misses=1\nv=3 misses=2\nv=7 "
               "misses=9\nv=9\nv=1\nv=2\n";
    }
    setenv("DUEL_CONFIGS", prefix.c_str(), 1);
    setenv("DUEL_EPOCH", "64", 1);
    {
        set_duel::Duel<Cfg> d;
        d.init("D", sets, pool(16));
        assert(d.mode() == set_duel::Mode::duel);
        assert(d.configs().size() == 4); // duplicates skipped: 7, 3, 9, 1
        assert(d.configs()[0].v == 7 && d.configs()[3].v == 1);
        // count leaders by marking each config's sets
        std::vector<int> leaders(4, 0);
        long followers = 0;
        // before any epoch the winner is config 0 (v=7); a set owned by
        // another config shows that config
        for (long s = 0; s < sets; ++s) {
            const int v = d.for_set(s).v;
            if (v == 3) {
                ++leaders[1];
            } else if (v == 9) {
                ++leaders[2];
            } else if (v == 1) {
                ++leaders[3];
            } else {
                ++followers; // v=7 leaders + followers
            }
        }
        assert(leaders[1] == 4 && leaders[2] == 4 && leaders[3] == 4 &&
               followers == 52);
        // v=9's prefetches are used, v=3's arrive late, the others are useless
        uint64_t block = 1;
        for (int e = 0; e < 40; ++e) {
            for (long s = 0; s < sets; ++s) {
                const int v = d.for_set(s).v;
                d.on_prefetch(s, block);
                if (v == 9) {
                    d.on_demand(s, block, true, true, 0);
                } else if (v == 3) {
                    d.on_demand(s, block, false, false, 0);
                } else {
                    d.on_demand(s, 1u << 30, true, false, 0);
                }
                ++block;
            }
        }
        long now9 = 0;
        for (long s = 0; s < sets; ++s) {
            now9 += d.for_set(s).v == 9;
        }
        assert(now9 == 52); // 4 leaders + 48 followers
        d.finish();
    }

    // a demand hit on a line that was already cached (no prefetch mark) is a
    // redundant prefetch: neither credited nor penalised, so the score stays 0
    // and the one config remains the winner
    clear_env();
    setenv("DUEL_CONFIGS", prefix.c_str(), 1);
    setenv("DUEL_N", "1", 1);
    {
        set_duel::Duel<Cfg> d;
        d.init("D", sets, pool(16));
        for (long s = 0; s < sets; ++s) {
            d.on_prefetch(s, 7); // tracked only when s is a leader set
            d.on_demand(s, 7, true, false, 0);
        }
        assert(d.for_set(0).v == 7);
        d.finish(); // the log shows redundant=4 (its 4 leader sets), score=0.0
    }
    // learn: start at v=0; every level up halves a set's misses, so the
    // learner should climb 0 -> 1 -> 2 -> 3 and stay (trying 2 again and
    // keeping 3)
    clear_env();
    setenv("DUEL_LEARN", "1", 1);
    setenv("DUEL_EPOCH", "256", 1);
    {
        set_duel::Duel<Cfg> d;
        d.init("L", sets, pool(4), Cfg{0});
        assert(d.mode() == set_duel::Mode::learn);
        d.enter_region(10, Cfg{1});
        assert(d.configs()[0].v == 1);
        d.enter_region(10, Cfg{0});
        assert(d.configs()[0].v == 1);
        uint64_t x = 1;
        for (int i = 0; i < 40000; ++i) {
            const long s = static_cast<long>(i % sets);
            const int v = d.for_set(s).v;
            x = x * 6364136223846793005ULL + 1442695040888963407ULL;
            const bool miss =
                (x >> 33) % 16 <
                static_cast<uint64_t>(8 >> v); // 50%, 25%, 12.5%, 6% misses
            d.on_demand(s, static_cast<uint64_t>(i), !miss, false, 0);
        }
        assert(d.configs()[0].v == 3);
        // followers (non-leader sets) run the incumbent
        int followers3 = 0;
        for (long s = 0; s < sets; ++s) {
            followers3 += d.for_set(s).v == 3;
        }
        assert(followers3 >= sets - 16);
        d.finish();
        d.enter_region(20, Cfg{0});
        assert(d.configs()[0].v == 0);
        d.enter_region(10, Cfg{1});
        assert(d.configs()[0].v == 3);
    }
    std::remove((prefix + ".C").c_str());
    std::remove((prefix + ".D").c_str());
    std::puts("test_set_duel: all checks passed");
    return 0;
}
