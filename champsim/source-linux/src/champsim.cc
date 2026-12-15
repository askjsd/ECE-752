/*
 *    Copyright 2023 The ChampSim Contributors
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include "champsim.h"

#include <algorithm>
#include <map>
#include <deque>
#include <chrono>
#include <cstdlib>
#include <numeric>
#include <sstream>
#include <vector>
#include <fmt/chrono.h>
#include <fmt/core.h>

#include "environment.h"
#include "event_listeners.h"
#include "ooo_cpu.h"
#include "operable.h"
#include "phase_info.h"
#include "tracereader.h"

constexpr int DEADLOCK_CYCLE{500};

const auto start_time = std::chrono::steady_clock::now();

std::chrono::seconds elapsed_time() { return std::chrono::duration_cast<std::chrono::seconds>(std::chrono::steady_clock::now() - start_time); }

namespace champsim
{
// Switch one core's clock domain (the core and the caches named cpu<N>_*) to a new period.
void set_core_clock_period(environment& env, uint32_t cpu_idx, champsim::chrono::picoseconds p)
{
  const std::string prefix = "cpu" + std::to_string(cpu_idx) + "_";
  for (O3_CPU& cpu : env.cpu_view())
    if (cpu.cpu == cpu_idx)
      cpu.set_clock_period(p);
  for (CACHE& c : env.cache_view())
    if (c.NAME.rfind(prefix, 0) == 0)
      c.set_clock_period(p);
}

// Instructions read before the components initialize (see main), handed to the core at the
// normal time so that timing does not change.
std::map<std::size_t, std::deque<ooo_model_instr>>& primed_instrs()
{
  static std::map<std::size_t, std::deque<ooo_model_instr>> m;
  return m;
}

long do_cycle(environment& env, std::vector<tracereader>& traces, std::vector<std::size_t> trace_index, champsim::chrono::clock& global_clock)
{
  auto operables = env.operable_view();
  std::sort(std::begin(operables), std::end(operables),
            [](const champsim::operable& lhs, const champsim::operable& rhs) { return lhs.current_time < rhs.current_time; });

  // Operate
  long progress{0};
  for (champsim::operable& op : operables) {
    progress += op.operate_on(global_clock);
  }

  // DVFS test hook: CHAMPSIM_FREQ_SCHEDULE="instr:period_ps,instr:period_ps,..." (instr = retired count)
  {
    static const auto schedule = [] {
      std::vector<std::pair<long long, long>> v;
      if (const char* e = std::getenv("CHAMPSIM_FREQ_SCHEDULE")) {
        std::stringstream ss{e};
        std::string item;
        while (std::getline(ss, item, ','))
          v.emplace_back(std::stoll(item.substr(0, item.find(':'))), std::stol(item.substr(item.find(':') + 1)));
      }
      return v;
    }();
    static std::size_t next_step = 0;
    for (O3_CPU& cpu : env.cpu_view()) {
      while (next_step < schedule.size() && (long long)cpu.num_retired >= schedule[next_step].first) {
        champsim::set_core_clock_period(env, cpu.cpu, champsim::chrono::picoseconds{schedule[next_step].second});
        ++next_step;
      }
    }
  }

  // Apply DVFS hints that retired this cycle
  for (O3_CPU& cpu : env.cpu_view()) {
    if (cpu.pending_period) {
      if (*cpu.pending_period == cpu.clock_period) {
        cpu.pending_period.reset(); // request already satisfied (e.g. a short region's boost+restore cancelled out)
      } else if (cpu.current_time - cpu.last_period_change >= cpu.dvfs_min_dwell) {
        champsim::set_core_clock_period(env, cpu.cpu, *cpu.pending_period);
        cpu.pending_period.reset();
      } // else: held by the dwell governor; a later request may replace it
    }
  }

  // Read from trace
  for (O3_CPU& cpu : env.cpu_view()) {
    auto& trace = traces.at(trace_index.at(cpu.cpu));
    auto& primed = primed_instrs()[cpu.cpu];
    for (auto pkt_count = cpu.IN_QUEUE_SIZE - static_cast<long>(std::size(cpu.input_queue)); (!primed.empty() || !trace.eof()) && pkt_count > 0;
         --pkt_count) {
      if (!primed.empty()) {
        cpu.input_queue.push_back(primed.front());
        primed.pop_front();
      } else {
        cpu.input_queue.push_back(trace());
      }
    }
  }

  return progress;
}

phase_stats do_phase(const phase_info& phase, environment& env, std::vector<tracereader>& traces, champsim::chrono::clock& global_clock)
{
  auto operables = env.operable_view();
  auto [phase_name, is_warmup, length, trace_index, trace_names] = phase;

  // Initialize phase
  for (champsim::operable& op : operables) {
    op.warmup = is_warmup;
    op.begin_phase();
  }

  auto current_quantum = [&] {
    return std::accumulate(std::cbegin(operables), std::cend(operables), champsim::chrono::clock::duration::max(),
                           [](const auto acc, const operable& y) { return std::min(acc, y.clock_period); });
  };

  bool livelock_trigger{false};
  uint64_t livelock_period{10000000};
  uint64_t livelock_timer{0};
  //                                   die | critical | warning
  std::vector<double> livelock_threshold{0.01, 0.02, 0.05};
  std::vector<uint64_t> livelock_instr(std::size(env.cpu_view()), 0);

  // Perform phase
  int stalled_cycle{0};
  std::vector<bool> phase_complete(std::size(env.cpu_view()), false);
  while (!std::accumulate(std::begin(phase_complete), std::end(phase_complete), true, std::logical_and{})) {
    auto next_phase_complete = phase_complete;
    global_clock.tick(current_quantum()); // recomputed: core period can change (DVFS)

    auto progress = do_cycle(env, traces, trace_index, global_clock);

    bool in_dvfs_stall = false;
    for (O3_CPU& cpu : env.cpu_view())
      in_dvfs_stall = in_dvfs_stall || cpu.current_time < cpu.dvfs_stall_until;

    if (progress == 0 && !in_dvfs_stall) {
      ++stalled_cycle;
    } else {
      stalled_cycle = 0;
    }

    // Livelock detect, every livelock_period cycles, check progress and alert the user
    livelock_timer++;
    if (livelock_timer >= livelock_period) {
      // for each cpu
      for (O3_CPU& cpu : env.cpu_view()) {
        // for each threshold
        for (auto thres = std::begin(livelock_threshold); thres != std::end(livelock_threshold); thres++) {
          double livelock_ipc = std::ceil(cpu.sim_instr() - livelock_instr[cpu.cpu]) / std::ceil(livelock_period);
          if (livelock_ipc <= *thres) {
            if (std::distance(std::begin(livelock_threshold), thres) == 0) {
              livelock_trigger = true;
              fmt::print("{} CPU {} panic: IPC {:.5g} < {:.5g}\n", phase_name, cpu.cpu, livelock_ipc, *thres);
            } else if (std::distance(std::begin(livelock_threshold), thres) == 1)
              fmt::print("{} CPU {} critical: IPC {:.5g} < {:.5g}\n", phase_name, cpu.cpu, livelock_ipc, *thres);
            else
              fmt::print("{} CPU {} warning: IPC {:.5g} < {:.5g}\n", phase_name, cpu.cpu, livelock_ipc, *thres);

            break;
          }
        }
        livelock_instr[cpu.cpu] = cpu.sim_instr();
      }
      livelock_timer = 0;
    }

    if (stalled_cycle >= DEADLOCK_CYCLE || livelock_trigger) {
      std::for_each(std::begin(operables), std::end(operables), [](champsim::operable& c) { c.print_deadlock(); });
      abort();
    }

    // If any trace reaches EOF, terminate all phases
    if (std::any_of(std::begin(traces), std::end(traces), [](const auto& tr) { return tr.eof(); })) {
      std::fill(std::begin(next_phase_complete), std::end(next_phase_complete), true);
    }

    // Check for phase finish
    for (O3_CPU& cpu : env.cpu_view()) {
      // Phase complete
      next_phase_complete[cpu.cpu] = next_phase_complete[cpu.cpu] || (cpu.sim_instr() >= length);
    }

    for (O3_CPU& cpu : env.cpu_view()) {
      if (next_phase_complete[cpu.cpu] != phase_complete[cpu.cpu]) {
        for (champsim::operable& op : operables) {
          op.end_phase(cpu.cpu);
        }

        fmt::print("{} finished CPU {} instructions: {} cycles: {} cumulative IPC: {:.4g} (Simulation time: {:%H hr %M min %S sec})\n", phase_name, cpu.cpu,
                   cpu.sim_instr(), cpu.sim_cycle(), std::ceil(cpu.sim_instr()) / std::ceil(cpu.sim_cycle()), elapsed_time());
        if (!is_warmup)
          fmt::print("{}\n", cpu.dvfs_summary());
      }
    }

    phase_complete = next_phase_complete;
  }

  for (O3_CPU& cpu : env.cpu_view()) {
    fmt::print("{} complete CPU {} instructions: {} cycles: {} cumulative IPC: {:.4g} (Simulation time: {:%H hr %M min %S sec})\n", phase_name, cpu.cpu,
               cpu.sim_instr(), cpu.sim_cycle(), std::ceil(cpu.sim_instr()) / std::ceil(cpu.sim_cycle()), elapsed_time());
  }

  phase_stats stats;
  stats.name = phase.name;

  for (std::size_t i = 0; i < std::size(trace_index); ++i) {
    stats.trace_names.push_back(trace_names.at(trace_index.at(i)));
  }

  auto cpus = env.cpu_view();
  std::transform(std::begin(cpus), std::end(cpus), std::back_inserter(stats.sim_cpu_stats), [](const O3_CPU& cpu) { return cpu.sim_stats; });
  std::transform(std::begin(cpus), std::end(cpus), std::back_inserter(stats.roi_cpu_stats), [](const O3_CPU& cpu) { return cpu.roi_stats; });

  auto caches = env.cache_view();
  std::transform(std::begin(caches), std::end(caches), std::back_inserter(stats.sim_cache_stats), [](const CACHE& cache) { return cache.sim_stats; });
  std::transform(std::begin(caches), std::end(caches), std::back_inserter(stats.roi_cache_stats), [](const CACHE& cache) { return cache.roi_stats; });

  auto dram = env.dram_view();
  std::transform(std::begin(dram.channels), std::end(dram.channels), std::back_inserter(stats.sim_dram_stats),
                 [](const DRAM_CHANNEL& chan) { return chan.sim_stats; });
  std::transform(std::begin(dram.channels), std::end(dram.channels), std::back_inserter(stats.roi_dram_stats),
                 [](const DRAM_CHANNEL& chan) { return chan.roi_stats; });

  return stats;
}

// simulation entry point
std::vector<phase_stats> main(environment& env, std::vector<phase_info>& phases, std::vector<tracereader>& traces)
{
  for (O3_CPU& cpu : env.cpu_view()) {
    for (CACHE& cache : env.cache_view()) {
      if (std::any_of(cache.upper_levels.begin(), cache.upper_levels.end(), [&cpu](const auto* channel) { return cpu.uses_l1_channel(channel); })) {
        cache.retired_instruction_counter = &cpu.num_retired;
      }
    }
  }

  // Read each core's first trace records before the components initialize: a program's
  // compiled-in global prefetch settings (pf_hint_registry.h) sit at its first instruction,
  // and the prefetchers start from them.
  if (!std::empty(phases)) {
    for (O3_CPU& cpu : env.cpu_view()) {
      auto& trace = traces.at(phases.front().trace_index.at(cpu.cpu));
      if (!trace.eof()) {
        primed_instrs()[cpu.cpu].push_back(trace());
      }
    }
  }

  for (champsim::operable& op : env.operable_view()) {
    op.initialize();
  }

  champsim::chrono::clock global_clock;
  std::vector<phase_stats> results;
  for (auto phase : phases) {
    // call event listeners
    handle_event<Event::BEGIN_PHASE>(phase.is_warmup);
    // handle_begin_phase(0, phase.is_warmup);

    auto stats = do_phase(phase, env, traces, global_clock);
    if (!phase.is_warmup) {
      results.push_back(stats);
    }
  }

  return results;
}
} // namespace champsim
