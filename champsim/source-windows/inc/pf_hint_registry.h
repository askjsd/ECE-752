#ifndef PF_HINT_REGISTRY_H
#define PF_HINT_REGISTRY_H

// Prefetch hints compiled into the program binary.
//
// A compiler pass (champsim/final_report/hint_pass.py) writes `nopl (0x50460000|kind<<12|cfg)(%rax)`
// markers into the assembly; the tracer (dr_trace/to_champsim.py) turns each one into a marker
// record (destination_registers[0] == REG_PF_MARKER). The trace reader drops marker records, so they
// cost nothing and the simulated instruction stream equals the unhinted program, and records what
// they say here. Prefetchers read this registry.
//
// Kinds:
//   EDP_LOAD    applies to the next instruction that reads memory: that load PC gets the setting
//   NLN_SET     every instruction from here on (in trace order) has its code line set to the setting
//   NLN_CLEAR   ends NLN_SET (the pass puts it before each return of a hinted function)
//   EDP_GLOBAL  the program's L1D (EDP) setting; placed at the trace's first instruction
//   NLN_GLOBAL  the program's L1I (next-N-line) setting; same place
// cfg 0 means "no hint here" (an unused slot), so every build of a program can keep the same slots
// and therefore the same code layout.

#include <array>
#include <cstdint>
#include <unordered_map>
#include <vector>

namespace pf_hints
{
enum Kind : uint8_t { NONE = 0, EDP_LOAD = 1, NLN_SET = 2, NLN_CLEAR = 3, EDP_GLOBAL = 4, NLN_GLOBAL = 5 };

inline constexpr uint32_t MAGIC = 0x50460000;
inline constexpr std::array<int, 8> EDP_CAPS{1, 2, 3, 4, 6, 8, 12, 16};
inline constexpr std::array<int, 4> EDP_FILLS{0, 25, 50, 100};
inline constexpr std::array<int, 8> NLN_DEGREES{0, 1, 2, 3, 4, 6, 8, 16};
inline constexpr std::array<int, 4> NLN_DISTANCES{1, 2, 4, 8};

struct EdpSetting {
  bool enabled;
  int max_requests;
  int l1_fill;
};
struct NlnSetting {
  int degree;
  int distance;
};

// cfg = 1 + (enabled << 5 | cap_index << 2 | fill_index)
inline EdpSetting decode_edp(uint16_t cfg)
{
  const unsigned v = cfg - 1u;
  return {((v >> 5) & 1u) != 0, EDP_CAPS[(v >> 2) & 7u], EDP_FILLS[v & 3u]};
}
// cfg = 1 + (degree_index << 2 | distance_index)
inline NlnSetting decode_nln(uint16_t cfg)
{
  const unsigned v = cfg - 1u;
  return {NLN_DEGREES[(v >> 2) & 7u], NLN_DISTANCES[v & 3u]};
}

struct Registry {
  std::unordered_map<uint64_t, uint16_t> load_cfg; // load PC -> EDP cfg
  std::unordered_map<uint64_t, uint16_t> line_cfg; // code line (PC >> 6) -> NLN cfg
  uint16_t edp_global = 0;
  uint16_t nln_global = 0;
  uint64_t load_version = 0; // bumped when load_cfg changes
  long markers = 0;

  // reader state (trace order)
  uint16_t pending_load = 0;
  uint16_t nln_mode = 0;

  void marker(uint8_t kind, uint16_t cfg)
  {
    ++markers;
    switch (kind) {
    case EDP_LOAD:
      pending_load = cfg;
      break;
    case NLN_SET:
      nln_mode = cfg;
      break;
    case NLN_CLEAR:
      nln_mode = 0;
      break;
    case EDP_GLOBAL:
      if (cfg != 0)
        edp_global = cfg;
      break;
    case NLN_GLOBAL:
      if (cfg != 0)
        nln_global = cfg;
      break;
    default:
      break;
    }
  }

  // Called for every real (non-marker) instruction, in trace order.
  void instruction(uint64_t ip, bool reads_memory)
  {
    if (nln_mode != 0) {
      line_cfg[ip >> 6] = nln_mode;
    }
    if (pending_load != 0 && reads_memory) {
      auto [it, added] = load_cfg.emplace(ip, pending_load);
      if (added || it->second != pending_load) {
        it->second = pending_load;
        ++load_version;
      }
      pending_load = 0;
    }
  }
};

inline Registry& registry(std::size_t cpu)
{
  static std::vector<Registry> regs;
  if (regs.size() <= cpu) {
    regs.resize(cpu + 1);
  }
  return regs[cpu];
}
} // namespace pf_hints

#endif
