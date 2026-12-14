"""Recompute hardware-only IPC comparisons on the archived traces, without simulation."""
import csv
import io
import math
import re
from pathlib import Path
from statistics import geometric_mean
import subprocess
import sys

REVISION = '69fa9105c9f6dc3967b77556628adedb98a683ba'
ROOT = 'champsim/learning_module/hardware-only-prefetcher-tuning-results'


def rows(name):
    data = subprocess.check_output(['git', 'show', f'{REVISION}:{ROOT}/{name}.csv'], text=True)
    for row in csv.DictReader(io.StringIO(data)):
        ipc = int(row['instructions']) / int(row['cycles'])
        if row.get('status', 'ok') != 'ok' or not math.isclose(ipc, float(row['ipc']), rel_tol=1e-8):
            raise ValueError(f'Invalid measurement in {name} / {row["mode"]}')
        yield row, ipc


def independent(pack, prefix, learner, expected, count):
    traces = {}
    for row, ipc in rows('results'):
        if row['pack'] != pack:
            continue
        name, mode = row['trace'], row['mode']
        group = traces.setdefault(name, {})
        if mode in group:
            raise ValueError('Duplicate result for '+name+' '+mode)
        group[mode] = ipc
    if len(traces) != expected:
        raise ValueError('Unexpected trace count')
    comparisons = []
    for name, group in sorted(traces.items()):
        fixed = [v for k,v in group.items() if k.startswith(prefix+'-fixed-') or k=='default']
        if len(fixed) != count:
            raise ValueError('Incomplete sweep for '+name)
        comparisons.append((name, group[learner]/group['default'], max(fixed)/group['default']))
    if len(sys.argv) > 1:
        dest = Path(sys.argv[1])
        dest.mkdir(exist_ok=True, parents=True)
        with (dest/(pack+'-ratios.csv')).open('w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(('trace','online_over_default','best_enabled_fixed_over_default'))
            writer.writerows(comparisons)
    online, best = [geometric_mean(r[i] for r in comparisons) for i in (1,2)]
    print(f'{prefix} | {len(traces)} inputs | {100*(online-1):+.5f}% learner | {100*(best-1):+.5f}% best enabled fixed')
    if prefix == 'edp':
        for mode in ('edp-cap-only','edp-fill-only','edp-off'):
            value = geometric_mean(g[mode]/g['default'] for g in traces.values())
            print(f'{mode} {100*(value-1):+.5f}%')
        fill_decisions(traces)


def fill_decisions(traces):
    """Cross-check each paired learner row against its own .log file."""
    names = sorted(traces)
    requests = ''.join(f'{REVISION}:{ROOT}/pfbench/{n}/edp-cap-fill.log\n' for n in names)
    data = io.BytesIO(subprocess.check_output(['git', 'cat-file', '--batch'],input=requests.encode()))
    details = []
    for name in names:
        header = data.readline().split()
        if len(header) != 3 or header[1] != b'blob':
            raise ValueError('Missing archived log for '+name)
        log = data.read(int(header[2])).decode()
        if data.read(1) != b'\n':
            raise ValueError('Truncated output')
        warmup = int(re.search(r'Warmup complete CPU 0 instructions: (\d+)',log)[1])
        end = re.search(r'Simulation complete CPU 0 instructions: (\d+) cycles: (\d+)',log)
        measured, cycles = map(int, end.groups())
        if not math.isclose(measured/cycles,traces[name]['edp-cap-fill'],rel_tol=1e-10):
            raise ValueError('Log disagrees with CSV for '+name)
        turns = [int(v)-warmup for v in re.findall(r'\[edp cap\+fill\] retired=(\d+) fill turn',log)]
        choices = re.findall(r'\[edp fill\] retired=(\d+) .*?accepted=(true|false)',log)
        if len(choices) != log.count('[edp fill]') or len(choices)>len(turns):
            raise ValueError('Unexpected fill event format for '+name)
        for turn, (when, _) in zip(turns,choices):
            if not 0 <= turn <= int(when)-warmup-100000 <= measured-100000:
                raise ValueError('Invalid fill trial timing for '+name)
        details.append((name,measured,turns[0] if turns else '',
                        int(choices[0][0])-warmup if choices else '',
                        len(choices),sum(flag=='true' for _,flag in choices)))
    print('EDP measured regions below 100k',sum(x[1]<100000 for x in details))
    for i,label in ((2,'started fill'),(4,'completed a fill decision'),(5,'accepted a fill change')):
        print(label, sum(bool(x[i]) for x in details), 'of',len(names))
    if len(sys.argv)>1:
        with (Path(sys.argv[1])/'fill-decisions.csv').open('w',newline='') as f:
            writer=csv.writer(f)
            writer.writerow(('trace','roi_instructions','first_fill_turn_roi','first_fill_decision_roi',
                             'decisions','accepted'))
            writer.writerows(details)


def mixed(kind):
    group = {r['mode']:ipc for r,ipc in rows('mixed-'+kind+'-results')}
    nnl = group['nnl-learn' if kind=='data-heavy' else 'nnl-only']
    both = group['both-learn']
    print(f"{kind} | both vs defaults {both/group['default']-1:+.4%} | both vs NNL learning {both/nnl-1:+.4%}")
    if 'no-prefetch' in group:
        for mode, value in group.items():
            print(f"  {mode:18} {value/group['no-prefetch']:.6f}x")


if __name__ == '__main__':
    independent('icache','nnl','nnl-degree-distance',16,20)
    independent('pfbench','edp','edp-cap-fill',58,25)
    mixed('data-heavy')
    mixed('balanced')
