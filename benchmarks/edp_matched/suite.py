#!/usr/bin/env python3
import os,sys,subprocess as sp,re,hashlib,struct,csv,json,shutil,concurrent.futures as cf
from pathlib import Path as P
sys.path.insert(0, str(P(__file__).resolve().parents[1]))
from clock_roi_check.compare_roi import parse
kernels=['stream','gather','phase']
pool=[(16,50),(16,0),(16,100),(4,50),(1,0),(4,100)]
def sha(p):return hashlib.sha256(P(p).read_bytes()).hexdigest()
def run(args,log=None,env=None):
    print(' '.join(map(str,args)),flush=True)
    with open(log or os.devnull,'w') as f:sp.run(args,stdout=f,stderr=sp.STDOUT,check=True,env=env)
def many(f,tasks,j=4):
    with cf.ThreadPoolExecutor(j) as ex:return list(ex.map(lambda t:f(*t),tasks))
def compile_pf():
    p=P('benchmarks/pfbench')
    P('driver.c').write_text(''.join(x for x in (p/'main.c').read_text().splitlines(True) if not x.strip().startswith('{"') or any('{"'+k+'"' in x for k in kernels)))
    run(['gcc','-O2','-g','-std=gnu11','-DPFB_NO_SWPF','-fno-tree-vectorize','-fno-tree-loop-distribute-patterns','-fno-unroll-loops','-fno-pie','-fno-omit-frame-pointer','-I',p,'-c','driver.c',*[p/f for f in ['pfb_common.c','k_stream.c','k_indirect.c','k_mix.c']]],'logs/gcc.log')
    link('train')
    td=P(os.environ['TRACER'])
    shutil.copy(td/'to_champsim.py','to_champsim.py')
    P('trace.sh').write_text((td/'trace_dr.sh').read_text().replace('$1; exit}', '$1}'))
def link(split):
    run(['gcc','-static','-no-pie','-Wl,--build-id=none','driver.o','pfb_common.o','k_stream.o','k_indirect.o','k_mix.o',*(['hints.o'] if split=='test' else []),'-lm','-o',split],'logs/'+split+'.link')
    run(['nm','-S','--defined-only',split],split+'.nm')
def trace(k,split):
    train=split=='train'
    args={'stream':['--region-lines='+('8192' if train else '16384'),'--step-bytes=64','--passes=20'],
          'phase':['--phase-accesses=2048','--phases=40','--region-lines=8192','--rand-run-lines=2'],
          'gather':['--a-lines=8192','--n=8192','--reps=32','--dist=0']}[k]
    name=split+'-'+k
    n=230000 if train else 635000
    out=P(name+'.champsim')
    run(['bash','trace.sh','-S','pfb_roi_begin','-W',('4500000' if train else '7000000'),'-t',str(n),'-o',out,'--','./'+split,k,'--perf=off','--seed='+('11' if train else '37'),*args],'logs/'+name+'.trace')
    assert out.stat().st_size==64*n
# Retired counts include warm-up. Force a clock change and a return to base
# on the same unmodified trace. This is a controlled schedule, not a compiler hint.
SCHEDULE = '102050:250,402050:500'
CLOCK_ENV = dict(CHAMPSIM_FREQ_SCHEDULE=SCHEDULE,
                 CHAMPSIM_DVFS_PENALTY_NS='2000',
                 CHAMPSIM_DVFS_MIN_DWELL_NS='0')

def check_clock(raw, r, scheduled):
    phase = raw.split('=== Simulation ===')[0].rsplit('Warmup complete CPU 0', 1)[-1]
    records = re.findall(r'^CPU 0 DVFS transitions: (\d+) time_at_period_ps: (.*)$', phase, re.M)
    if len(records) != 1:
        raise ValueError('missing or duplicate measured DVFS summary')
    count, text = records[0]
    pairs = [tuple(map(int, token.split('='))) for token in text.split()]
    buckets = dict(pairs)
    expected = {250, 500} if scheduled else {500}
    if (int(count) != (2 if scheduled else 0) or set(buckets) != expected
            or len(buckets) != len(pairs) or min(buckets.values()) <= 0
            or sum(buckets.values()) != r['time_ps']):
        raise ValueError('unexpected clock transitions, periods or elapsed time')
    if not scheduled and r['time_ps'] != 500*r['cycles']:
        raise ValueError('fixed-clock reference mismatch')
    return int(count)

def sim(k,mode,n,cap=16,fill=50,binary='upstream',scheduled=False,*,case=None,region_map=None):
    learn=mode in ['runtime','combined','default-restart','hinted-restart']
    split='train' if mode=='train' else 'test'
    case=case or k
    name=f'{binary}-{case}-{mode}-{n}-{cap}-{fill}'
    env=dict(PATH=os.environ['PATH'],LD_LIBRARY_PATH=os.getenv('LD_LIBRARY_PATH',''),LC_ALL='C',EDP_ENABLED='1',DUEL_KNOBS_L1D='1',DUEL_SCORE='misses',DUEL_VERBOSE='1',EDP_LEARN_FILL='0',EDP_MAX_REQUESTS_PER_TARGET=str(cap),EDP_L1_FILL_THRESHOLD_PERCENT=str(fill),NNL_DEGREE='1',NNL_DISTANCE='1',DUEL_LEARN='L1D' if learn else '0',EDP_LEARN_CAP_AND_FILL=str(int(learn)))
    if region_map is not None:env['EDP_REGION_MAP']=str(region_map)
    elif mode in ['static','combined']:env['EDP_REGION_MAP']='test.map'
    if scheduled:
        assert n==600000 and mode!='train'
        env.update(CLOCK_ENV)
    args=['./'+binary,'--warmup-instructions','2048','--simulation-instructions',str(n),split+'-'+case+'.champsim']
    path=P('logs/'+name+'.log')
    if not path.exists():
        path.with_suffix('.json').write_text(json.dumps([args,{k:v for k,v in env.items() if 'PATH' not in k}]))
        run(args,path,env)
    r=parse(path.read_text())
    return dict(kernel=k,mode=mode,binary=binary,cap=cap,fill=fill,log=str(path),**r)
def table(path,rows):
    with open(path,'w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
def training(k):
    trace(k,'train')
    return many(sim,[(k,'train',200000,c,f) for c,f in pool],2)
def train():
    P('logs').mkdir(exist_ok=True)
    compile_pf()
    table('train.csv',sum(many(training,[(k,) for k in kernels],3),[]))


def choose():
    rows=list(csv.DictReader(open('train.csv')))
    selected={}
    for k in kernels:
        group=[r for r in rows if r['kernel']==k]
        assert [(int(r['cap']),int(r['fill'])) for r in group]==pool
        best=min(group,key=lambda r:float(r['ps_per_instruction']))
        selected[k]=[int(best['cap']),int(best['fill'])]
    return selected
def symbols(split):
    return {name:(int(pc,16),int(size,16)) for pc,size,name in re.findall(r'^([0-9a-f]+) ([0-9a-f]+) T (\w+)$',P(split+'.nm').read_text(),re.M)}
def compile_hints():
    selected=choose()
    src=['struct region {int (*function)(void); unsigned int cap,fill;};']
    for k in kernels:src.append('extern int k_'+k+'(void);')
    src.append('const struct region hints[] __attribute__((used,section(".edp_hint"),aligned(8))) = {')
    for k,(cap,fill) in selected.items():src.append('  {k_%s, %d, %d},'%(k,cap,fill))
    src.append('};')
    P('hints.c').write_text('\n'.join(src)+'\n')
    run(['gcc','-c','-fno-pie','hints.c','-o','hints.o'],'logs/metadata.log')
    link('test')
    run(['objcopy','--dump-section','.edp_hint=hints.bin','test','extracted.elf'])
    run(['readelf','-x','.edp_hint','test'],'elf.txt')
    syms=symbols('test')
    emitted=list(struct.iter_unpack('<QII',P('hints.bin').read_bytes()))
    assert len(emitted)==len(kernels)
    lines=[]
    for k,(pc,cap,fill) in zip(kernels,emitted):
        start,size=syms['k_'+k]
        assert pc==start and size>0 and [cap,fill]==selected[k]
        lines.append((pc,pc+size,cap,fill))
    P('test.map').write_text(''.join('%d %d %d %d\n'%r for r in sorted(lines)))
def acquire(k):
    trace(k,'test')
    return many(sim,[(k,m,600000) for m in ('fixed','runtime')],2)
def prepare():
    compile_hints()
    table('upstream.csv',sum(many(acquire,[(k,) for k in kernels],3),[]))


marks=[25000,50000,100000,200000,300000,400000,500000,600000]
def audit(r,scheduled=False):
    k,mode,n=r['kernel'],r['mode'],r['instructions_requested']
    raw=P(r['log']).read_text()
    learn=mode in ('combined','runtime')
    hinted=mode in ('static','combined')
    assert r['trace']==f'test-{k}.champsim' and r['warmup_requested']==2048
    transitions = check_clock(raw, r, scheduled)
    assert n<=r['instructions']<=n+3
    warm,=re.findall(r'Warmup complete CPU 0 instructions: (\d+)',raw)
    assert 2048<=int(warm)<=2051
    entries=re.findall(r'\[region\] pc=(\d+) id=(\d+) retired=(\d+) learn=(\d) enabled=(\d) cap=(\d+) fill=(\d+)',raw)
    assert len(entries)==int(hinted)
    assert ('mode learn:' in raw)==learn
    prefix=[tuple(map(int,row)) for row in re.findall(r'\[prefix\] n=(\d+) retired=(\d+) cycles=(\d+) time_ps=(\d+)',raw)]
    if r['binary']=='prototype':
        assert [x[0] for x in prefix]==[x for x in marks if x<=n]
        assert all(a<=b<=a+3 and (250*c<=t<=500*c if scheduled else t==500*c) for a,b,c,t in prefix)
        assert prefix[-1][1:]==(r['instructions'],r['cycles'],r['time_ps'])
    else:assert not prefix
    if hinted:
        pc,rid,ret,online,on,cap,fill=map(int,entries[0])
        lo,size=symbols('test')['k_'+k]
        assert lo==rid and lo<=pc<lo+size and online==int(learn) and on==1
        assert [cap,fill]==choose()[k]
        assert f'{lo} {lo+size} {cap} {fill}' in P('test.map').read_text().splitlines()
        assert [lo,cap,fill] in [list(x) for x in struct.iter_unpack('<QII',P('hints.bin').read_bytes())]
        tracefile=P(r['trace']).read_bytes()
        assert len(tracefile)==635000*64 and int(warm)<=ret<r['instructions']+int(warm)
        idx=next(i for i in range(int(warm),int(warm)+n) if struct.unpack_from('<Q',tracefile,i*64)[0]==pc and any(struct.unpack_from('<4Q',tracefile,i*64+32)))
        if learn:assert f'region {lo} hint enabled=1 max_requests={cap} l1_fill={fill}' in raw
        r.update(seed_cap=cap,seed_fill=fill,load_pc=hex(pc),trace_load_1based=idx+1,entry_retired=ret)
    else:r.update(seed_cap='',seed_fill='',load_pc='',trace_load_1based='',entry_retired='')
    r.update(warmup_retired=int(warm),clock_transitions=transitions)
    return prefix
def testcell(k,m,n=600000,scheduled=False):
    r=sim(k,m,n,binary='prototype',scheduled=scheduled)
    audit(r,scheduled)
    return r
def gate():
    assert choose()['gather'] != [16,50], 'need a real non-default seed'
    checks=many(testcell,[('gather',m,25000) for m in ('static','combined')],2)
    table('gate.csv',checks)
    print('PASS non-default compiled region -> trace PC -> EDP, static and learning', flush=True)
def matrix(scheduled=False):
    gate()
    rows=many(testcell,[(k,m,600000,scheduled) for k in kernels for m in ('runtime','combined','fixed','static')],5)
    table('matrix.csv',rows)

if __name__=='__main__':
    {'train':train,'prepare':prepare,'matrix':matrix}[sys.argv[1]]()
