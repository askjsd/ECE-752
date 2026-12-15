/*
 * The Entangling Data Prefetcher (EDP)
 *
 * Submission #49
 *
 * 4 Data Prefetching Championship
 */
// Navarro-Torres, Singh, Panda, and Ros, DPC-4 (2026).
// Source: CMU-SAFARI/DPC4 commit 051684493c8439312b9c4c3af38fa25100834afa,
// submissions/EDP/edp. This port uses the team's ChampSim cache interface.
#include <numeric>
#include <queue>
#include <stdexcept>
#include <unordered_set>

#include "../entangling_controls.h"
#include "cache.h"
#include "edp.h"
#include "filter.h"

namespace
{

constexpr std::size_t max_cores = 16;

// Lat Addr
constexpr uint64_t lastAddrSet = 1;
constexpr uint64_t lastAddrWay = 32;

// Entangling table
constexpr int entanglingTableSet = 1;
constexpr int entanglingTableWay = 64;
constexpr int entanglingSize = 4;

// Delta Table
constexpr uint64_t deltaTableSets = 1;
constexpr uint64_t deltaTableWays = 512;

// Histories
constexpr int setDataHistory = 32;
constexpr int wayDataHistory = 32;
constexpr int sizeInstructionHistory = 32;

constexpr int numFindIPTriggers = 4;

// Masks
constexpr int addrMask = 0xFFF;
constexpr int cycleMask = 0xFFFF;
constexpr int ipTagMask = 0x3FFF;

// Size of delta
constexpr int maxStride = 128;

// Number of deltas
constexpr int numDeltas = 16;

int maxConf = 16;
int confL1D = 7;
int confL2C = 5;
int confL2R = 5;

std::array<long long, max_cores> previous_retired = {0};
std::array<long long, max_cores> cycles = {0};
std::array<long long, max_cores> average_instr = {0};
std::array<bool, max_cores> first_time = {0};
std::array<long long, max_cores> big_cycles = {0};

// Stats
class Stats
{
  public:
    uint64_t not_found_trigger = 0;
    uint64_t found_trigger = 0;

    // Num Issues IP
    uint64_t num_issues_per_IP = 0;
    uint64_t total_issues_per_IP = 0;

    // Entangling entries average use
    uint64_t entangling_total = 0;
    uint64_t entangling_num = 0;

    uint64_t entangling_full = 0;
    uint64_t entangling_add = 0;
    uint64_t entangling_merge = 0;

    // Level
    uint64_t to_L1D = 0;
    uint64_t to_L2C = 0;
    uint64_t to_L2C_bc_high_use = 0;
    uint64_t to_L2C_bc_low_use = 0;

    // Late
    uint64_t late = 0;
    uint64_t timely = 0;

    // Issues per trigger call
    uint64_t issues_per_trigger_total = 0;
    uint64_t issues_per_trigger_num = 0;

    std::unordered_map<int, uint64_t> histogram_strides;
};
Stats stats;

class DataHistoryEntry
{
  public:
    uint64_t tag = 0;
    uint64_t addr = 0;
    uint64_t cycle = 0;
    DataHistoryEntry() = default;
    DataHistoryEntry(uint64_t _tag, uint64_t _addr, uint64_t _cycle)
        : tag(_tag), addr(_addr), cycle(_cycle)
    {}
};

std::array<std::map<uint64_t, std::deque<DataHistoryEntry>>, max_cores>
    dataHistory;
std::array<BloomFilter, max_cores> bitMap;

// INFO: this is a virtual PQ for L1 and L2 prefetch requests
std::array<std::queue<uint64_t>, max_cores> edp_vpq_to_l1;
std::array<std::unordered_set<uint64_t>, max_cores> edp_vpq_to_l1_set;
std::array<std::queue<uint64_t>, max_cores> edp_vpq_to_l2;
std::array<std::unordered_set<uint64_t>, max_cores> edp_vpq_to_l2_set;
std::array<int, max_cores> numcores;
const int edp_vpq_size = 16;

class InstructionHistory
{
  public:
    class InstructionHistoryEntry
    {
      public:
        uint64_t ip = 0;
        uint64_t cycle = 0;

        bool
        operator==(uint64_t other)
        {
            return ip == other;
        }
        InstructionHistoryEntry() = default;
        InstructionHistoryEntry(uint64_t _ip, uint64_t _cycle)
            : ip(_ip), cycle(_cycle)
        {}
    };

    std::deque<InstructionHistoryEntry> entries;
    // This is to avoid a 128 associativity search
    InstructionHistory() = default;
};

std::array<InstructionHistory, max_cores> instructionHistory;

class DeltaEntry
{
  public:
    // I is just inserted
    enum GoToLevel
    {
        L1D = 1,
        L2,
        L2R,
        I,
        R
    };
    class DeltaInnerEntry
    {
      public:
        int delta = 0;
        uint8_t conf = 0;
        bool used = false;
        GoToLevel level = GoToLevel::R;
        uint64_t tag = 0; // Debug purpose

        // Placeholder to the address that we should trigger
        uint64_t pfaddr = 0;
        DeltaInnerEntry() : used(false), level(GoToLevel::R) {}
        DeltaInnerEntry(int _delta)
            : delta(_delta), used(true), level(GoToLevel::I)
        {}
        bool
        operator==(const DeltaInnerEntry &b)
        {
            return b.delta == delta && used;
        };
        bool
        operator==(const int b)
        {
            return b == delta && used;
        };
        bool
        operator<(const DeltaInnerEntry &b) const
        {
            if (b.level == level) {
                return abs(delta) < abs(b.delta);
            }
            // Levels are enum with numbers, higher means more changes to
            // remove so min
            return level < b.level;
        }
    };
    uint64_t tag = 0;
    uint8_t confGlobal = 0;
    uint8_t late = 0;
    uint8_t timely = 0;
    uint8_t skip = 0;
    std::array<DeltaInnerEntry, numDeltas> deltas;

    bool
    operator==(const DeltaEntry &b)
    {
        return b.tag == tag;
    };
    bool
    operator==(const uint64_t b)
    {
        return b == tag;
    };

    DeltaEntry() = default;
    DeltaEntry(uint64_t _tag) : tag(_tag) {}
};

std::array<Cache_Berti<DeltaEntry, deltaTableSets, deltaTableWays>, max_cores>
    deltaTable;

class LastAddrEntry
{
  public:
    // Allowing multiple lastAddr
    uint64_t lastAddr = 0;
    uint64_t tag = 0;
    int dir = 0; // 1 up, 0 equal, -1 down
    // Pointer to Delta Table
    uint64_t set = 0;
    uint64_t way = 0;
    LastAddrEntry() = default;
    LastAddrEntry(uint64_t _tag) : tag(_tag) {}
};
// Last addr table (L@T)
std::array<Cache_Berti<LastAddrEntry, lastAddrSet, lastAddrWay>, max_cores>
    lastAddrTable;

class EntanglingEntry
{
  public:
    uint64_t tag = 0;
    std::array<std::optional<std::pair<uint64_t, uint64_t>>, entanglingSize>
        entries;
    EntanglingEntry() = default;
    EntanglingEntry(uint64_t _tag) : tag(_tag) {}
};

std::array<
    Cache_Berti<EntanglingEntry, entanglingTableSet, entanglingTableWay>,
    max_cores>
    entanglingTable;

class CacheEntry
{
  public:
    uint64_t addr = 0;
    uint64_t lat = 0;
    bool pf = false;
    uint64_t ipTag = 0;

    CacheEntry() = default;
    CacheEntry(uint64_t _addr, uint64_t _lat, bool _pf)
        : addr(_addr), lat(_lat), pf(_pf)
    {}
    CacheEntry(uint64_t _addr, uint64_t _lat, bool _pf, uint64_t _ipTag)
        : addr(_addr), lat(_lat), pf(_pf), ipTag(_ipTag)
    {}
    CacheEntry(uint64_t _addr) : addr(_addr) {}
    bool
    operator==(const CacheEntry &b)
    {
        return b.addr == addr;
    }
};

// Tracking latencies, this structures should be part of the PQ/RQ/MSHR
std::array<std::unordered_map<uint64_t, uint64_t>, max_cores> trackLatency;
std::array<std::unordered_set<uint64_t>, max_cores> trackPF;
std::array<std::unordered_map<uint64_t, uint64_t>, max_cores> addrToIp;

// Cache
std::array<std::vector<std::vector<CacheEntry>>, max_cores> shadow_cache;
std::array<std::array<bool, 128>, max_cores> shadow_tlb;

///////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////
// Training process
// Find the trigger IP
std::array<uint64_t, numFindIPTriggers>
train_found_trigger_IP(uint64_t initCycle, uint64_t ipTag, uint32_t cpu)
{
    std::array<uint64_t, numFindIPTriggers> triggerIP{};
    int dx = 0;

    for (auto it = std::rbegin(instructionHistory[cpu].entries);
         it != std::rend(instructionHistory[cpu].entries); ++it) {
        if (initCycle < it->cycle) {
            continue;
        }
        triggerIP[dx] = it->ip;
        dx++;
        if (dx == numFindIPTriggers) {
            break;
        }
    }

    // There is no IP that can trigger this
    if (dx == 0) {
        stats.not_found_trigger++;
        // If we do not found trigger ip we choose as trigger the same IP
        triggerIP[dx] = ipTag;
    } else {
        stats.found_trigger++;
    }

    return triggerIP;
}

// Find deltas
int
train_found_deltas(uint64_t initCycle, uint64_t ipTag, uint64_t addrTag,
                   bool diff_ip, uint32_t cpu,
                   std::vector<std::optional<int>> &strides)
{
    uint64_t indexHistory = ipTag % setDataHistory;
    int numDeltasFound = 0;

    // Direction: 0 not found, 1 positive, -1 negative
    int dir = 0;
    // Get the latency
    for (auto it = std::rbegin(dataHistory[cpu][indexHistory]);
         it != std::rend(dataHistory[cpu][indexHistory]); ++it) {
        const auto &entry = *it;
        int stride = addrTag - entry.addr;

        if (ipTag != entry.tag) {
            continue;
        }

        if (initCycle < entry.cycle) {
            continue;
        }

        if (stride == 0 && diff_ip) {
            break;
        }

        if (abs(stride) > maxStride) {
            continue;
        }

        if (stride < 0 && dir == 0) {
            dir = -1;
        } else if (stride >= 0 && dir == 0) {
            dir = 1;
        }

        strides.emplace_back(stride);
        ++stats.histogram_strides[stride];

        // Maximum strides the number of deltas
        numDeltasFound++;
        if (numDeltasFound > numDeltas) {
            break;
        }

        if (stride == 0) {
            break;
        }
    }

    return dir;
}

// Train deltas and increase confidence
void
train_confidence_deltas(uint64_t ipTag, uint32_t cpu,
                        std::vector<std::optional<int>> &strides)
{
    auto entryDeltaC = deltaTable[cpu].get(ipTag);
    if (!entryDeltaC.has_value()) {
        deltaTable[cpu].insert(ipTag, new DeltaEntry(ipTag));
    }
    auto entryDelta = deltaTable[cpu].get(ipTag).value();

    // Fin the entry
    entryDelta->confGlobal++;

    // Select the delta
    std::for_each(std::begin(strides), std::end(strides),
                  [&entryDelta](const auto &stride) {
                      if (!stride.has_value()) {
                          return;
                      }

                      // Is this delta already there?
                      auto specificDelta = std::find(
                          std::begin(entryDelta->deltas),
                          std::end(entryDelta->deltas), stride.value());
                      if (specificDelta == std::end(entryDelta->deltas)) {
                          auto rpl = std::find_if(
                              std::begin(entryDelta->deltas),
                              std::end(entryDelta->deltas), [](const auto &i) {
                                  return i.level == DeltaEntry::GoToLevel::R ||
                                         i.level == DeltaEntry::GoToLevel::L2R;
                              });

                          if (rpl == std::end(entryDelta->deltas)) {
                              return;
                          }

                          // Replace delta
                          rpl->delta = stride.value();
                          rpl->conf = 1;
                          rpl->used = true;
                          rpl->level = DeltaEntry::GoToLevel::I;
                          return;
                      } else {
                          specificDelta->conf++;
                          if (specificDelta->conf > maxConf) {
                              specificDelta->conf = maxConf;
                          }
                      }
                  });

    // Max confidence, set confidence
    if (entryDelta->confGlobal == maxConf) {
        std::for_each(std::begin(entryDelta->deltas),
                      std::end(entryDelta->deltas), [ipTag](auto &entry) {
                          if (entry.conf >= confL1D) {
                              entry.level = DeltaEntry::GoToLevel::L1D;
                          } else if (entry.conf >= confL2C) {
                              entry.level = DeltaEntry::GoToLevel::L2;
                          } else if (entry.conf >= confL2R) {
                              entry.level = DeltaEntry::GoToLevel::L2R;
                          } else {
                              entry.level = DeltaEntry::GoToLevel::R;
                          }
                          entry.conf = 0;
                      });
        entryDelta->confGlobal = 0;
    }

    return;
}

void
train_last_addr_table(uint64_t ipTag, uint64_t set, uint64_t way,
                      uint64_t blockAddr, uint32_t cpu, int dir)
{
    // Set the last address seeing by this ip
    auto lastAddrEntryC = lastAddrTable[cpu].get(ipTag);
    if (!lastAddrEntryC.has_value()) {
        lastAddrTable[cpu].insert(ipTag, new LastAddrEntry(ipTag));
    }
    lastAddrEntryC = lastAddrTable[cpu].get(ipTag);
    auto lastAddrEntry = lastAddrEntryC.value();

    // If not we should update addr and pointer, now only addr since we save
    // all options
    lastAddrEntry->tag = ipTag;
    // Check address to update @
    if (lastAddrEntry->dir == dir) {
        lastAddrEntry->lastAddr = blockAddr;
    } else {
        lastAddrEntry->dir = dir;
    }
    if (lastAddrEntry->lastAddr == 0) {
        lastAddrEntry->lastAddr = blockAddr;
        lastAddrEntry->dir = dir;
    }

    lastAddrEntry->set = set;
    lastAddrEntry->way = way;

    return;
}

void
train_entangling_table(uint64_t triggerIP, uint64_t ipTag, uint32_t cpu,
                       uint64_t set, uint64_t way)
{
    // Set the entangling prefetcher
    auto entanglingEntryC = entanglingTable[cpu].get(triggerIP);
    if (!entanglingEntryC.has_value()) {
        entanglingTable[cpu].insert(triggerIP, new EntanglingEntry(triggerIP));
    }
    entanglingEntryC = entanglingTable[cpu].get(triggerIP);
    auto entanglingEntry = entanglingEntryC.value();

    // Find if the entry is already there
    auto entry = std::find_if(
        std::begin(entanglingEntry->entries),
        std::end(entanglingEntry->entries), [ipTag, cpu](const auto &i) {
            return i.has_value() &&
                   lastAddrTable[cpu]
                           .get(std::get<0>(i.value()), std::get<1>(i.value()))
                           ->tag == ipTag;
        });

    if (entry == std::end(entanglingEntry->entries)) {
        // Find the first element that is null to add it
        entry = std::find_if(std::begin(entanglingEntry->entries),
                             std::end(entanglingEntry->entries),
                             [](const auto &i) { return !i.has_value(); });

        if (entry != std::end(entanglingEntry->entries)) {
            // Set the value
            entry->emplace(std::pair<uint64_t, uint64_t>(set, way));
            stats.entangling_add++;
        } else {
            stats.entangling_full++;
        }
    } else {
        stats.entangling_merge++;
    }
}

void
train(uint64_t blockAddr, uint64_t initCycle, uint64_t ipTag, uint64_t addrTag,
      uint64_t current_cycle, edp *cache, int32_t cpu)
{
    auto endOfTrain = [cpu, ipTag, addrTag, current_cycle](auto indexHistory) {
        // Add into the history
        dataHistory[cpu][indexHistory].emplace_back(ipTag, addrTag,
                                                    current_cycle);
        // Remove last element if necessary
        if (std::size(dataHistory[cpu][indexHistory]) > wayDataHistory) {
            dataHistory[cpu][indexHistory].pop_front();
        }
    };

    uint64_t indexHistory = ipTag % setDataHistory;

    // Remove the element
    trackLatency[cpu].erase(blockAddr);
    addrToIp[cpu].erase(blockAddr);

    // There is no ip, is a translation
    if (ipTag == 0) {
        return;
    }

    auto triggerIPs = train_found_trigger_IP(initCycle, ipTag, cpu);

    // Find strides
    std::vector<std::optional<int>> strides(wayDataHistory, std::nullopt);
    bool endTrain = true;
    int dir = 0;
    bool diff_ip = false;
    for (auto triggerIP : triggerIPs) {
        if (triggerIP == 0) {
            continue;
        }
        if (triggerIP != ipTag) {
            diff_ip = true;
        }
    }

    dir = train_found_deltas(initCycle, ipTag, addrTag, diff_ip, cpu, strides);
    if (dir != 0) {
        endTrain = false;
    }

    // Not stride found
    if (endTrain) {
        endOfTrain(indexHistory);
        return;
    }

    // Train deltas
    train_confidence_deltas(ipTag, cpu, strides);

    auto [set, way] = deltaTable[cpu].getSetWay(ipTag);

    // Train last addr table
    train_last_addr_table(ipTag, set, way, blockAddr, cpu, dir);

    auto [set_, way_] = lastAddrTable[cpu].getSetWay(ipTag);

    // Train entangling table
    for (auto triggerIP : triggerIPs) {
        if (triggerIP == 0) {
            continue;
        }
        train_entangling_table(triggerIP, ipTag, cpu, set_, way_);
    }
    // Add into the history
    endOfTrain(indexHistory);
}
///////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////

///////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////
// Training process
/*
 * Return the number of prefetch that we should issue per every ip
 */
int
trigger_Issues_per_ip(uint64_t triggerIP, edp *cache, int32_t cpu)
{
    // Get occupancy and max. size of the PQ
    int total = 0;

    auto entanglingEntryC = entanglingTable[cpu].get(triggerIP);
    if (!entanglingEntryC.has_value()) {
        return 0;
    }
    auto entanglingEntry = entanglingEntryC.value();

    for (auto &j : entanglingEntry->entries) {
        if (!j.has_value()) {
            break;
        }
        ++total;
    }

    // Add stats
    stats.entangling_total += total;
    stats.entangling_num++;

    if (total == 0) {
        return 0;
    }

    // Add to stats
    stats.num_issues_per_IP++;

    return numDeltas;
}

int
trigger_get_deltas_and_addr_from_entangling(
    uint64_t triggerIP,
    std::array<std::array<DeltaEntry::DeltaInnerEntry, numDeltas>,
               entanglingSize> &pfRequest_Matrix,
    uint32_t cpu, int max_requests_per_target, const edp *cache)
{
    // Avoid duplicate address
    std::set<uint64_t> savedPF;

    int indexPfIp = 0;

    auto entanglingEntryC = entanglingTable[cpu].get(triggerIP);
    if (!entanglingEntryC.has_value()) {
        return 0;
    }
    auto entanglingEntry = entanglingEntryC.value();

    for (auto &j : entanglingEntry->entries) {
        // This entry has value
        if (!j.has_value()) {
            continue;
        }

        auto pair = j.value();
        auto entry =
            lastAddrTable[cpu].get(std::get<0>(pair), std::get<1>(pair));
        // std::cout << std::hex << entry->tag << std::endl;

        // Iterate over all base addr
        uint64_t baseAddr = entry->lastAddr;
        auto deltaEntry = deltaTable[cpu].get(entry->set, entry->way);

        // Sorted to insert by priority
        std::sort(std::begin(deltaEntry->deltas),
                  std::end(deltaEntry->deltas));

        uint64_t pfRequestIP = 0;
        // A static hint on the target load decides its cap, alone.
        const edp::knobs* hint = cache->hint_for_tag(deltaEntry->tag);
        std::vector<uint64_t> per_config; // duel mode: requests counted per config
        int indexPfRequest = 0;
        for (const auto delta : deltaEntry->deltas) {
            uint64_t pfaddr = (baseAddr + delta.delta) << LOG2_BLOCK_SIZE;
            uint64_t pfBlock = pfaddr >> LOG2_BLOCK_SIZE;
            if (delta.level == DeltaEntry::GoToLevel::R ||
                delta.level == DeltaEntry::GoToLevel::I) {
                continue;
            }

            // Do not save duplicate ones
            if (savedPF.count(pfaddr)) {
                continue;
            }

            if (hint != nullptr) {
                if (!hint->enabled ||
                    pfRequestIP >= static_cast<uint64_t>(hint->max_requests_per_target)) {
                    break;
                }
            } else if (cache->duel_active()) {
                // Count requests per config, as if each config ran alone: a request
                // is the n-th of config c if c would have issued n-1 before it. The
                // config of the set the line lands in decides, so a minority of sets
                // gets exactly what its config would issue on its own.
                const auto& cfgs = cache->duel_configs();
                if (per_config.size() != cfgs.size()) {
                    per_config.assign(cfgs.size(), 0);
                }
                const int mine = cache->duel_index_for(pfaddr);
                bool take = false, any_left = false;
                for (std::size_t c = 0; c < cfgs.size(); ++c) {
                    const auto &k = cfgs[c].k;
                    if (k.enabled &&
                        per_config[c] <
                            static_cast<uint64_t>(k.max_requests_per_target)) {
                        ++per_config[c];
                        take |= static_cast<int>(c) == mine;
                        any_left = true;
                    }
                }
                if (!any_left) {
                    break;
                }
                if (!take) {
                    continue;
                }
            } else if (pfRequestIP >=
                       static_cast<uint64_t>(max_requests_per_target)) {
                break;
            }

            addrToIp[cpu][pfBlock] = deltaEntry->tag;

            pfRequest_Matrix[indexPfIp][indexPfRequest] = delta;
            pfRequest_Matrix[indexPfIp][indexPfRequest].pfaddr = pfaddr;
            pfRequest_Matrix[indexPfIp][indexPfRequest].tag = deltaEntry->tag;
            savedPF.insert(pfaddr);
            ++indexPfRequest;
            ++pfRequestIP;
        }
        // Sort elements
        std::sort(std::begin(pfRequest_Matrix[indexPfIp]),
                  std::end(pfRequest_Matrix[indexPfIp]));

        j = std::nullopt;
        indexPfIp++;
    }
    return indexPfIp;
}

void
trigger_interleave_pf_requests(
    std::array<DeltaEntry::DeltaInnerEntry, numDeltas * entanglingSize>
        &pfRequest,
    std::array<std::array<DeltaEntry::DeltaInnerEntry, numDeltas>,
               entanglingSize> &pfRequest_Matrix,
    int indexPfIp, uint64_t num_issues_per_IP)
{
    auto level = DeltaEntry::L1D;
    int pfRequestDx = 0;

    while (true) {
        for (uint64_t i = 0; i < num_issues_per_IP; i++) {
            for (int j = 0; j < indexPfIp; j++) {
                // Add into the list of the prefetchers that will be issued
                if (pfRequest_Matrix[j][i].level == level) {
                    pfRequest[pfRequestDx] = pfRequest_Matrix[j][i];
                    pfRequestDx++;
                }
            }
        }
        if (level == DeltaEntry::L1D) {
            level = DeltaEntry::L2;
        } else if (level == DeltaEntry::L2) {
            level = DeltaEntry::L2R;
        } else if (level == DeltaEntry::L2R) {
            break;
        }
    }
}
// Trigger prefetch request
void
trigger(edp *cache, uint64_t ipTag, uint64_t current_cycle, int32_t cpu,
        int max_requests_per_target)
{
    auto entanglingEntryC = entanglingTable[cpu].get(ipTag);
    if (!entanglingEntryC.has_value()) {
        return;
    }

    // How many Pf should we issue
    int num_issues_per_IP = trigger_Issues_per_ip(ipTag, cache, cpu);

    auto pfRequest_Matrix =
        std::array<std::array<DeltaEntry::DeltaInnerEntry, numDeltas>,
                   entanglingSize>();
    int indexPfIp = trigger_get_deltas_and_addr_from_entangling(
        ipTag, pfRequest_Matrix, cpu, max_requests_per_target, cache);

    // We interleave prefetch request, so firt all prefeetch that goes to L1D
    // are prefetched, then all that goes to L2
    auto pfRequest =
        std::array<DeltaEntry::DeltaInnerEntry, numDeltas * entanglingSize>();
    trigger_interleave_pf_requests(pfRequest, pfRequest_Matrix, indexPfIp,
                                   num_issues_per_IP);

    for (auto delta : pfRequest) {
        bool fillThisLevel = delta.level == DeltaEntry::L1D;

        if (delta.pfaddr == 0) {
            continue;
        }

        if (delta.level == DeltaEntry::R || delta.level == DeltaEntry::I) {
            continue;
        }

        uint64_t pfBlock = (delta.pfaddr >> LOG2_BLOCK_SIZE);

        // Inserts into the virtual pq, from now unlimited size
        if (fillThisLevel) {
            if (!edp_vpq_to_l1_set[cpu].count(pfBlock)) {
                if (std::size(edp_vpq_to_l1[cpu]) == edp_vpq_size) {
                    const uint64_t old = edp_vpq_to_l1[cpu].front() >> LOG2_BLOCK_SIZE;
                    edp_vpq_to_l1_set[cpu].erase(old);
                    cache->hint_fill.erase(old);
                    edp_vpq_to_l1[cpu].pop();
                }
                edp_vpq_to_l1[cpu].push(delta.pfaddr);
                edp_vpq_to_l1_set[cpu].insert(pfBlock);
                if (const auto* h = cache->hint_for_tag(delta.tag)) {
                    cache->hint_fill[pfBlock] = h->l1_fill_threshold_percent;
                }
            }
        } else {
            if (!edp_vpq_to_l2_set[cpu].count(pfBlock) &&
                !edp_vpq_to_l1_set[cpu].count(pfBlock)) {
                if (std::size(edp_vpq_to_l2[cpu]) == edp_vpq_size) {
                    edp_vpq_to_l2_set[cpu].erase(edp_vpq_to_l2[cpu].front() >>
                                                 LOG2_BLOCK_SIZE);
                    edp_vpq_to_l2[cpu].pop();
                }
                edp_vpq_to_l2[cpu].push(delta.pfaddr);
                edp_vpq_to_l2_set[cpu].insert(pfBlock);
            }
        }
    }
}
///////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////////

} // namespace

edp::~edp()
{
    entangling_controls::unregister_instance(this);
}

edp *
edp::find(std::string_view cache_name)
{
    return entangling_controls::find<edp>(cache_name);
}

edp::knobs
edp::get_knobs() const
{
    return settings;
}

void
edp::set_knobs(knobs values)
{
    if (initialized && settings.enabled && !values.enabled) {
        const auto cpu = intern_->cpu;
        edp_vpq_to_l1[cpu] = {};
        edp_vpq_to_l2[cpu] = {};
        edp_vpq_to_l1_set[cpu].clear();
        edp_vpq_to_l2_set[cpu].clear();
    }
    settings = {values.enabled,
                std::clamp(values.max_requests_per_target, 1, 16),
                std::clamp(values.l1_fill_threshold_percent, 0, 100)};
}

void
edp::enter_duel_region(uint64_t region, knobs hint)
{
    hint.max_requests_per_target =
        std::clamp(hint.max_requests_per_target, 1, 16);
    hint.l1_fill_threshold_percent =
        std::clamp(hint.l1_fill_threshold_percent, 0, 100);
    if (duel.enter_region(region, duel_config{hint}) && learn_cap_and_fill) {
        fill_turn = false;
        fill_trial_active = false;
        fill_window_start = -1;
        fill_candidate_index = 0;
        cap_window_start = -1;
    }
}

int
edp::duel_index_for(uint64_t byte_addr) const
{
    return duel.index_for_set(
        set_duel::set_of(*intern_, champsim::address{byte_addr}));
}

const edp::knobs &
edp::knobs_for(uint64_t byte_addr) const
{
    if (!duel_active()) {
        return settings;
    }
    return duel
        .for_set(set_duel::set_of(*intern_, champsim::address{byte_addr}))
        .k;
}

edp::duel_config
edp::duel_config::from(const set_duel::KeyValues &kv)
{
    duel_config c;
    c.k.enabled = set_duel::get_int(kv, "enabled", 1) != 0;
    c.k.max_requests_per_target =
        std::clamp(set_duel::get_int(kv, "max_requests", 16), 1, 16);
    c.k.l1_fill_threshold_percent =
        std::clamp(set_duel::get_int(kv, "l1_fill", 50), 0, 100);
    if (!c.k.enabled) { // the other knobs mean nothing when off
        c.k.max_requests_per_target = 16;
        c.k.l1_fill_threshold_percent = 50;
    }
    return c;
}

const std::vector<int> &
edp::duel_config::levels(int knob)
{
    static const std::vector<int> enabled_levels{0, 1};
    static const std::vector<int> request_levels{1, 2, 4, 8, 16};
    static const std::vector<int> fill_levels{0, 25, 50, 75, 100};
    return knob == 0   ? enabled_levels
           : knob == 1 ? request_levels
                       : fill_levels;
}

std::string
edp::duel_config::str() const
{
    return "enabled=" + std::to_string(k.enabled) +
           " max_requests=" + std::to_string(k.max_requests_per_target) +
           " l1_fill=" + std::to_string(k.l1_fill_threshold_percent);
}

void
edp::prefetcher_initialize()
{
    const auto cpu = intern_->cpu;
    if (cpu >= max_cores || !intern_->virtual_prefetch || BLOCK_SIZE != 64) {
        throw std::invalid_argument(
            "EDP requires virtual_prefetch=true, 64-byte lines, and a core "
            "index below 16");
    }

    using entangling_controls::env_int;
    set_knobs({env_int("EDP_ENABLED", settings.enabled) != 0,
               env_int("EDP_MAX_REQUESTS_PER_TARGET",
                       settings.max_requests_per_target),
               env_int("EDP_L1_FILL_THRESHOLD_PERCENT",
                       settings.l1_fill_threshold_percent)});
    // A global setting compiled into the program (pf_hint_registry.h) wins over the environment.
    if (const auto g = pf_hints::registry(intern_->cpu).edp_global; g != 0) {
        const auto e = pf_hints::decode_edp(g);
        set_knobs({e.enabled, e.max_requests, e.l1_fill});
        fmt::print("[{}] compiled global setting: enabled={} max_requests={} l1_fill={}\n",
                   intern_->NAME, e.enabled, e.max_requests, e.l1_fill);
    }
    entangling_controls::instances<edp>()[intern_->NAME] = this;
    initialized = true;

    // Static per-instruction hints, keyed by full PC in the file and by the
    // same hashed tag EDP itself uses for the load at run time.
    pc_hints::Table<knobs> table;
    table.load("EDP_PC_HINTS", intern_->NAME, settings,
               [](const set_duel::KeyValues& kv, knobs base) {
                   base.enabled = set_duel::get_int(kv, "enabled", base.enabled) != 0;
                   base.max_requests_per_target = std::clamp(
                       set_duel::get_int(kv, "max_requests", base.max_requests_per_target), 1, 16);
                   base.l1_fill_threshold_percent = std::clamp(
                       set_duel::get_int(kv, "l1_fill", base.l1_fill_threshold_percent), 0, 100);
                   return base;
               });
    hint_by_tag.clear();
    for (const auto& [pc, k] : table.by_key) {
        const uint64_t tag = (pc ^ (pc >> 2) ^ (pc >> 5)) & ipTagMask;
        if (!hint_by_tag.emplace(tag, k).second) {
            std::cout << intern_->NAME << " EDP_PC_HINTS: two hinted loads share tag "
                      << std::hex << tag << std::dec << "; keeping the first" << std::endl;
        }
    }
    pc_stats.configure("EDP_PC_STATS");

    // Screening pool: off, plus every cap in {1, 2, 4, 8, 16} with the L1 fill
    // cutoff at 0 (all to L2), 50 (the default) or 100 (16 configs, so every
    // set of a 64-set L1D is used).
    std::vector<duel_config> pool;
    pool.push_back({knobs{false, 16, 50}});
    for (int cap : {1, 2, 4, 8, 16}) {
        for (int fill : {0, 50, 100}) {
            pool.push_back({knobs{true, cap, fill}});
        }
    }
    duel.init(intern_->NAME, intern_->NUM_SET, pool, duel_config{settings});
    learn_fill = env_int("EDP_LEARN_FILL", 0) != 0;
    learn_cap_and_fill =
        env_int("EDP_LEARN_CAP_AND_FILL",
                duel.mode() == set_duel::Mode::learn && settings.enabled) != 0;
    if (learn_fill && (duel.active() || !settings.enabled ||
                       intern_->retired_instruction_counter == nullptr)) {
        throw std::invalid_argument(
            "EDP_LEARN_FILL requires enabled EDP, a retirement counter, and "
            "set dueling disabled");
    }
    if (learn_cap_and_fill &&
        (learn_fill || duel.mode() != set_duel::Mode::learn ||
         !settings.enabled ||
         intern_->retired_instruction_counter == nullptr)) {
        throw std::invalid_argument(
            "EDP_LEARN_CAP_AND_FILL requires enabled EDP, DUEL_LEARN, a "
            "retirement counter, and EDP_LEARN_FILL disabled");
    }
    std::string _NAME = "EDP";
    // std::cout << _NAME << " BitMAP Mask: " << std::hex << bitMapEdpMask <<
    // std::dec << std::endl;
    std::cout << _NAME << " Max Conf: " << maxConf
              << " Conf to L1D: " << confL1D << " Conf to L2: " << confL2C
              << std::endl;
    std::cout << _NAME << " Num Deltas: " << numDeltas
              << " Max. Stride: " << maxStride << std::endl;
    std::cout << _NAME << " Masks IP_Tag: " << std::hex << ipTagMask
              << " Cycle: " << cycleMask << " Addr: " << addrMask << std::dec
              << std::endl;
    std::cout << _NAME
              << " Sizes Instruction History: " << sizeInstructionHistory
              << std::endl;
    std::cout << _NAME << " Way Data History: " << wayDataHistory
              << " Set Data History: " << setDataHistory << std::endl;
    std::cout << _NAME << " Entangling Table Inner: " << entanglingSize
              << " Entangling Set: " << entanglingTableSet
              << " Entangling Ways: " << entanglingTableWay << std::endl;
    std::cout << _NAME << " Last Addr Table Set: " << lastAddrSet
              << " Last Addr Table Way: " << lastAddrWay << std::endl;
    std::cout << _NAME << " Delta Table Size: " << deltaTableSets
              << " Ways: " << deltaTableWays << std::endl;
    shadow_cache[cpu].assign(intern_->NUM_SET,
                             std::vector<CacheEntry>(intern_->NUM_WAY));
    numcores[cpu] = 1;
}

uint32_t
edp::prefetcher_cache_operate(champsim::address addr, champsim::address ip,
                              uint8_t cache_hit, bool useful_prefetch,
                              access_type type, uint32_t metadata_in)
{
    sync_compiled_hints();
    uint64_t address = addr.to<uint64_t>();
    uint64_t ip_ = ip.to<uint64_t>();
    auto current_cycle =
        intern_->current_time.time_since_epoch() / intern_->clock_period;
    int32_t cpu = intern_->cpu;

    uint64_t blockAddr = (address >> LOG2_BLOCK_SIZE);
    uint64_t ipTag = ip_ ^ (ip_ >> 2) ^ (ip_ >> 5);
    ipTag = ipTag & ipTagMask;
    uint64_t addrTag = blockAddr & addrMask;
    uint64_t cycle = current_cycle & cycleMask;

    // bitMap[cpu][blockAddr & bitMapEdpMask] = true;
    bitMap[cpu].bloomSet(blockAddr);

    auto lastAddrEntryC = lastAddrTable[cpu].get(ipTag);
    if (lastAddrEntryC.has_value()) {
        lastAddrEntryC.value()->lastAddr = blockAddr;
    }

    // Usful prefetch, we have to train
    if (useful_prefetch && cache_hit) {

        uint64_t set = addr.slice(champsim::dynamic_extent{
                                      intern_->OFFSET_BITS,
                                      champsim::lg2(intern_->NUM_SET)})
                           .to<long>();
        auto entry =
            std::find(std::begin(shadow_cache[cpu][set]),
                      std::end(shadow_cache[cpu][set]), CacheEntry(blockAddr));
        if (entry == std::end(shadow_cache[cpu][set])) {
            return metadata_in;
        }

        // This is late prefetch
        if (!entry->pf) {
            return metadata_in;
        }

        uint64_t latency = entry->lat;
        entry->pf = false;
        if (latency < cycle) {
            train(blockAddr, cycle - latency, ipTag, addrTag, cycle, this,
                  cpu);
        }
        // trigger(this, ipTag, cycle, cpu);

        auto deltaEntry = deltaTable[cpu].get(ipTag);
        if (deltaEntry.has_value()) {
            deltaEntry.value()->timely++;
        }
        stats.timely++;
    }

    if (in_warmup && !intern_->warmup) {
        in_warmup = false;
        duel.reset_stats();
        pc_stats.reset();
    }
    if (type == access_type::LOAD || type == access_type::RFO) {
        pc_stats.record(ip_, cache_hit);
    }
    if (duel_active()) {
        if (type == access_type::LOAD || type == access_type::RFO) {
            duel.on_demand(set_duel::set_of(*intern_, addr), blockAddr,
                           cache_hit, useful_prefetch, ip_,
                           intern_->retired_instruction_counter);
        }
        trigger(this, ipTag, cycle, cpu, 16);
    } else if (settings.enabled) {
        trigger(this, ipTag, cycle, cpu, settings.max_requests_per_target);
    } else if (has_hints()) {
        trigger(this, ipTag, cycle, cpu, 0); // only hinted loads prefetch
    }

    if (cache_hit) {
        return metadata_in;
    }

    // Check if this is a colascending
    if (trackLatency[cpu].count(blockAddr) != 0) {
        // V3_1
        if (trackPF[cpu].count(blockAddr)) {
            addrToIp[cpu][blockAddr] = ipTag;
            trackPF[cpu].erase(blockAddr);
        }
        // END V3_1
        return metadata_in; // This is a coalescending miss
    }

    // Track the latency of the miss
    trackLatency[cpu][blockAddr] = cycle;
    addrToIp[cpu][blockAddr] = ipTag;

    // Add previous ip if is not in the history
    instructionHistory[cpu].entries.emplace_back(ipTag, cycle);
    if (std::size(instructionHistory[cpu].entries) > sizeInstructionHistory) {
        instructionHistory[cpu].entries.pop_front();
    }

    assert(std::size(instructionHistory[cpu].entries) <=
           sizeInstructionHistory);

    return metadata_in;
}

uint32_t
edp::prefetcher_cache_fill(champsim::address addr, long set, long way,
                           uint8_t prefetch, champsim::address evicted_addr,
                           uint32_t metadata_in)
{
    uint64_t address = addr.to<uint64_t>();
    uint64_t evicted_address = evicted_addr.to<uint64_t>();
    auto current_cycle =
        intern_->current_time.time_since_epoch() / intern_->clock_period;
    int32_t cpu = intern_->cpu;

    if (set < 0 || static_cast<std::size_t>(set) >= intern_->NUM_SET ||
        way < 0 || static_cast<std::size_t>(way) >= intern_->NUM_WAY) {
        return metadata_in;
    }

    uint64_t block_evicted_address = (evicted_address >> LOG2_BLOCK_SIZE);
    bitMap[cpu].bloomClear(block_evicted_address);

    uint64_t blockAddr = (address >> LOG2_BLOCK_SIZE);
    // Calculate latency
    uint64_t cycle = current_cycle & cycleMask;
    uint64_t latency = 0;
    if (trackLatency[cpu][blockAddr] < cycle) {
        latency = cycle - trackLatency[cpu][blockAddr];
    }
    uint64_t initCycle = trackLatency[cpu][blockAddr] - latency;
    // Get the ipTag
    uint64_t addrTag = blockAddr;
    uint64_t ipTag = addrToIp[cpu][blockAddr];

    // Remove block
    trackLatency[cpu].erase(blockAddr);
    prefetch = trackPF[cpu].count(blockAddr) != 0;

    if (prefetch) {
        trackPF[cpu].erase(blockAddr);
    }
    if (deltaTable[cpu].get(ipTag).has_value() && prefetch) {
        shadow_cache[cpu][set][way] =
            CacheEntry(blockAddr, latency, prefetch, ipTag);
    } else {
        shadow_cache[cpu][set][way] = CacheEntry(blockAddr, latency, prefetch);
    }

    if (prefetch) {
        return metadata_in;
    }

    if (latency != 0 && !prefetch) {
        train(blockAddr, initCycle, ipTag, addrTag, cycle, this, cpu);
    }

    return metadata_in;
}

void
edp::prefetcher_final_stats()
{
    duel.finish();
    pc_stats.print(intern_->NAME);
    std::string _NAME = "Entangling Berti";
    std::cout << std::endl;
    std::cout << std::endl;

    std::cout << _NAME << " Not_Found_Trigger: " << stats.not_found_trigger
              << " Found_ | 7Trigger: " << stats.found_trigger << std::endl;

    std::cout << _NAME << " Avg. Num Issues Per IP: "
              << static_cast<double>(stats.total_issues_per_IP) /
                     static_cast<double>(stats.num_issues_per_IP)
              << std::endl;

    std::cout << _NAME << " Avg. Num Entangling: "
              << static_cast<double>(stats.entangling_total) /
                     static_cast<double>(stats.entangling_num)
              << std::endl;
    std::cout << _NAME << " Entangling Add: " << stats.entangling_add
              << " Entangling Full: " << stats.entangling_full
              << " Entangling Merge: " << stats.entangling_merge << std::endl;

    std::cout << _NAME << " Avg. Issues per trigger: "
              << static_cast<double>(stats.issues_per_trigger_total) /
                     static_cast<double>(stats.issues_per_trigger_num)
              << std::endl;

    std::cout << _NAME << " To L1D: " << stats.to_L1D
              << " To L2 Bc High MSHR Use: " << stats.to_L2C_bc_high_use
              << " To L2 Bc Low MSHR Use: " << stats.to_L2C_bc_low_use
              << " To L2: " << stats.to_L2C << std::endl;

    std::cout << _NAME << " Skip_AVG: "
              << static_cast<double>(stats.total_issues_per_IP) /
                     static_cast<double>(stats.num_issues_per_IP)
              << std::endl;

    for (const auto &[key, value] : stats.histogram_strides) {
        std::cout << key << ": " << value << " | ";
    }

    std::cout << std::endl;
}

bool
edp::tune_fill_threshold()
{
    constexpr long long window_instructions = 50000;
    const auto retired = *intern_->retired_instruction_counter;
    const auto now = intern_->current_time;
    bool completed = false;
    if (fill_window_start < 0) {
        fill_incumbent = settings.l1_fill_threshold_percent;
    } else if (retired - fill_window_start < window_instructions) {
        return false;
    } else {
        const auto elapsed = (now - fill_window_time) * window_instructions /
                             (retired - fill_window_start);
        if (fill_trial_active) {
            const bool accepted =
                elapsed.count() < 0.98 * fill_baseline_time.count();
            fmt::print("[edp fill] retired={} baseline={} candidate={} "
                       "accepted={}\n",
                       retired, fill_incumbent,
                       settings.l1_fill_threshold_percent, accepted);
            if (accepted) {
                fill_incumbent = settings.l1_fill_threshold_percent;
            }
            settings.l1_fill_threshold_percent = fill_incumbent;
            completed = true;
        } else {
            const auto &levels = duel_config::levels(2);
            fill_baseline_time = elapsed;
            if (levels[fill_candidate_index] == fill_incumbent) {
                fill_candidate_index =
                    (fill_candidate_index + 1) % levels.size();
            }
            settings.l1_fill_threshold_percent = levels[fill_candidate_index];
            fill_candidate_index = (fill_candidate_index + 1) % levels.size();
        }
        fill_trial_active = !fill_trial_active;
    }
    fill_window_start = retired;
    fill_window_time = now;
    return completed;
}

void
edp::tune_cap_and_fill()
{
    constexpr long long cap_budget_instructions = 200000;
    const auto retired = *intern_->retired_instruction_counter;
    if (fill_turn) {
        if (tune_fill_threshold()) {
            duel.restart_learning(duel_config{settings});
            cap_window_start = retired;
            cap_trials_at_start = duel.completed_trials();
            fill_turn = false;
            fmt::print("[edp cap+fill] retired={} cap turn {}\n", retired,
                       duel.confirmed_config().str());
        }
        return;
    }
    if (cap_window_start < 0) {
        duel.restart_learning(duel.confirmed_config());
        cap_window_start = retired;
        cap_trials_at_start = duel.completed_trials();
        return;
    }
    const bool completed = duel.completed_trials() != cap_trials_at_start;
    if (!completed && retired - cap_window_start < cap_budget_instructions) {
        return;
    }
    settings = duel.confirmed_config().k;
    fill_turn = true;
    fill_window_start = -1;
    fmt::print("[edp cap+fill] retired={} fill turn {} reason={}\n", retired,
               duel.confirmed_config().str(),
               completed ? "cap trial complete" : "cap budget expired");
    tune_fill_threshold();
}

// Per-load hints compiled into the program arrive as the trace is read; map new ones to EDP's
// load tag. They win over EDP_PC_HINTS file hints for the same load.
void
edp::sync_compiled_hints()
{
    const auto& reg = pf_hints::registry(intern_->cpu);
    if (reg.load_version == compiled_hints_seen) {
        return;
    }
    compiled_hints_seen = reg.load_version;
    for (const auto& [pc, cfg] : reg.load_cfg) {
        const auto e = pf_hints::decode_edp(cfg);
        const uint64_t tag = (pc ^ (pc >> 2) ^ (pc >> 5)) & ipTagMask;
        hint_by_tag[tag] = knobs{e.enabled, e.max_requests, e.l1_fill};
    }
}

void
edp::prefetcher_cycle_operate()
{
    if (!intern_->warmup) {
        if (learn_cap_and_fill) {
            tune_cap_and_fill();
        } else if (learn_fill) {
            tune_fill_threshold();
        }
    }
    if (!settings.enabled && !duel_active() && !has_hints()) {
        return;
    }

    const auto pq = intern_->get_pq_occupancy();
    const auto rq = intern_->get_rq_occupancy();
    const auto occupancy = std::accumulate(pq.begin(), pq.end(), 0);
    const auto rq_occupancy = std::accumulate(rq.begin(), rq.end(), 0);
    const auto current_cycle =
        intern_->current_time.time_since_epoch() / intern_->clock_period;
    const auto cpu = intern_->cpu;
    const double mshr_percent = intern_->get_mshr_occupancy_ratio() * 100;
    bool l1_queue =
        true; // the first queue below goes to L1D, the second to L2

    int insert = rq_occupancy;
    if ((occupancy + rq_occupancy) < (int)intern_->MAX_TAG) {
        // Iterate over virtual pq and extract them
        for (auto &ref_vpq : {
                 std::make_tuple(std::ref(edp_vpq_to_l1[cpu]),
                                 std::ref(edp_vpq_to_l1_set[cpu])),
                 std::make_tuple(std::ref(edp_vpq_to_l2[cpu]),
                                 std::ref(edp_vpq_to_l2_set[cpu])),
             }) {
            auto &vpq = std::get<0>(ref_vpq);
            auto &set = std::get<1>(ref_vpq);

            while (insert < (int)intern_->MAX_TAG) {

                if (std::size(vpq) == 0) {
                    break;
                }
                // With dueling, the fill cutoff of the target line's set.
                // A hinted load's own cutoff wins.
                int cutoff = knobs_for(vpq.front()).l1_fill_threshold_percent;
                if (l1_queue && !hint_fill.empty()) {
                    auto hf = hint_fill.find(vpq.front() >> LOG2_BLOCK_SIZE);
                    if (hf != hint_fill.end()) {
                        cutoff = hf->second;
                        hint_fill.erase(hf);
                    }
                }
                const bool fillThisLevel = l1_queue && mshr_percent < cutoff;

                if (bitMap[cpu].shouldPf(vpq.front() >> LOG2_BLOCK_SIZE)) {
                    if (!prefetch_line(champsim::address{vpq.front()},
                                       fillThisLevel, 0)) {
                        set.erase(vpq.front() >> LOG2_BLOCK_SIZE);
                        vpq.pop();
                        break;
                    }

                    // Only add if the block will return
                    uint64_t pfBlock = vpq.front() >> LOG2_BLOCK_SIZE;
                    if (duel_active()) {
                        duel.on_prefetch(
                            set_duel::set_of(*intern_,
                                             champsim::address{vpq.front()}),
                            pfBlock);
                    }
                    if (trackLatency[cpu].count(pfBlock) == 0 &&
                        fillThisLevel) {
                        int set =
                            pfBlock &
                            champsim::bitmask(champsim::lg2(intern_->NUM_SET));
                        auto entry_ =
                            std::find(std::begin(shadow_cache[cpu][set]),
                                      std::end(shadow_cache[cpu][set]),
                                      CacheEntry(pfBlock));
                        if (entry_ == std::end(shadow_cache[cpu][set])) {
                            trackLatency[cpu][pfBlock] = current_cycle;
                            trackPF[cpu].insert(pfBlock);
                        }
                    }

                    // No prefetch
                    bitMap[cpu].bloomSet(vpq.front() >> LOG2_BLOCK_SIZE);
                    insert++;
                }

                set.erase(vpq.front() >> LOG2_BLOCK_SIZE);
                vpq.pop();
            }
            // Never fill this level for L2 VPQ
            l1_queue = false;
        }
    }
}
