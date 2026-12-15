// Standalone retrospective transfer analysis. Node 18+, no packages.
// Run from any directory inside a checkout with the pinned source commit:
//   node transfer.cjs > transfer.csv
// Output: one row per split on stdout. Summary JSON on stderr.
// These splits reuse measurements. They are not independent simulations.
// Selection maximizes geometric mean IPC relative to default on training
// traces only. Ties prefer default, then lexical mode order. The final
// column averages held-out log ratios over equally good training choices.
// Negative IPC change means slower. This evaluates *fixed* settings,
// not a learner initialized with a hint.
"use strict";
const pin = "69fa9105c9f6dc3967b77556628adedb98a683ba";
const file = "champsim/learning_module/hardware-only-prefetcher-tuning-results/results.csv";
const assert = require("node:assert/strict");
const read = require("node:child_process").execFileSync;
const raw = read("git", ["show", pin + ":" + file], {encoding:"utf8", maxBuffer:4000000});
const [header, ...lines] = raw.trim().split(/\r?\n/);
assert.equal(header, "pack,trace,mode,warmup,target,instructions,cycles,ipc,status");
const data = lines.map(line => {
  const a = line.split(",");
  assert.equal(a.length, 9);
  const [pack, trace, mode, warmup, target, instructions, cycles, ipc, status] = a;
  assert.equal(status, "ok");
  assert.ok(+cycles > 0 && +instructions >= +target && +instructions <= +target + 3);
  assert.equal(+instructions / +cycles, +ipc);
  return {pack, trace, mode, warmup, target, ipc:+ipc};
});
const pct = x => 100 * Math.expm1(x);
const mean = xs => xs.reduce((a,b) => a+b, 0) / xs.length;
console.log("pack,split,train,test,setting,ipc_change_pct,online_pct,ties,tie_average_pct");
for (const pack of ["pfbench", "icache"]) {
  const edp = pack === "pfbench";
  const tag = edp ? "edp-fixed-" : "nnl-fixed-";
  const online = edp ? "edp-cap-fill" : "nnl-degree-distance";
  const family = n => edp ? n.split("_")[0].replace("gather2","gather") : n.split("_")[1];
  const rows = new Map();
  for (const entry of data.filter(x => x.pack === pack)) {
    if (!rows.has(entry.trace)) rows.set(entry.trace, new Map());
    const m = rows.get(entry.trace);
    assert.ok(!m.has(entry.mode));
    m.set(entry.mode, entry);
  }
  const names = [...rows.keys()].sort();
  assert.equal(names.length, edp ? 58 : 16);
  const modes = ["default", ...[...rows.get(names[0]).keys()].filter(m => m.startsWith(tag)).sort()];
  assert.equal(modes.length, edp ? 25 : 20);
  const scores = {};
  for (const n of names) {
    const m = rows.get(n), base = m.get("default");
    assert.equal(m.size, 55);
    scores[n] = {};
    for (const key of [...modes, online]) {
      const r = m.get(key);
      assert.equal(r.warmup, base.warmup);
      assert.equal(r.target, base.target);
      scores[n][key] = Math.log(r.ipc / base.ipc);
    }
  }
  const stats = {};
  function test(split, train, held) {
    assert.ok(!train.includes(held) && new Set(train).size === train.length);
    const trainScores = modes.map(m => mean(train.map(n => scores[n][m])));
    const best = Math.max(...trainScores);
    const ties = modes.filter((m,i) => best - trainScores[i] <= 1e-14);
    const setting = ties[0], change = scores[held][setting];
    const average = mean(ties.map(m => scores[held][m]));
    const r = stats[split] ??= {n:0, win:0, tie:0, loss:0, total:0, avg:0, tiedTraining:0};
    r.n++;
    r[change > 0 ? "win" : change < 0 ? "loss" : "tie"]++;
    r.total += change;
    r.avg += average;
    if (ties.length > 1) r.tiedTraining++;
    console.log([pack, split, train.join("|"), held, setting, pct(change),
                 pct(scores[held][online]), ties.length, pct(average)].join(","));
  }
  for (const held of names) {
    const pool = names.filter(n => n !== held);
    for (let i=0; i<pool.length; i++) {
      test("one", [pool[i]], held);
      for (let j=i+1; j<pool.length; j++) test("two", [pool[i],pool[j]], held);
    }
    test("leaveTraceOut", pool, held);
    test("leaveFamilyOut", pool.filter(n => family(n) !== family(held)), held);
  }
  assert.equal(stats.one.n, edp ? 3306 : 240);
  assert.equal(stats.two.n, edp ? 92568 : 1680);
  for (const [split,r] of Object.entries(stats)) {
    const {total, avg, ...counts} = r;
    console.error(JSON.stringify({pack, split, ...counts,
      ipcPct:pct(total/r.n), tieAveragePct:pct(avg/r.n)}));
  }
}
