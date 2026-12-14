import lzma,tempfile,os,sys,re,hashlib
from pathlib import Path as P
from suite import *
root=P(__file__).resolve().parent
modes=['fixed','static','runtime','combined']
def load(path):
    with open(path,newline='') as f:return list(csv.DictReader(f))
def checkrows(path,scheduled=False):
    rows=load(path)
    for r in rows:
        p=P(r['log'])
        raw=p.read_text()
        data=parse(raw)
        for key,value in data.items():assert str(value)==r[key],(p,key)
        args,env=json.loads(p.with_suffix('.json').read_text())
        assert args==['./'+r['binary'],'--warmup-instructions','2048','--simulation-instructions',r['instructions_requested'],r['trace']]
        clock = {k:v for k,v in env.items() if k.startswith('CHAMPSIM_')}
        assert clock == (CLOCK_ENV if scheduled else {})
        learn=r['mode'] in ['runtime','combined']
        assert env['DUEL_LEARN']==('L1D' if learn else '0') and env['EDP_LEARN_CAP_AND_FILL']==str(int(learn))
        assert env['EDP_MAX_REQUESTS_PER_TARGET']==r['cap'] and env['EDP_L1_FILL_THRESHOLD_PERCENT']==r['fill']
        assert env['EDP_LEARN_FILL']=='0' and env['DUEL_SCORE']=='misses' and env['EDP_ENABLED']==env['NNL_DEGREE']==env['NNL_DISTANCE']=='1'
        assert env.get('EDP_REGION_MAP')==('test.map' if r['mode'] in ['combined','static'] else None)
        if r['mode']!='train':
            parsed={**r,**data}
            audit(parsed,scheduled)
            if 'clock_transitions' in r:
                assert int(r['clock_transitions'])==parsed['clock_transitions']
            for key in ('seed_cap','seed_fill','load_pc','entry_retired','warmup_retired','trace_load_1based'):
                if key in r:assert str(parsed[key])==r[key]
            assert r['cap']=='16' and r['fill']=='50'
    return rows
def analyse(scheduled=False):
    rows=checkrows('matrix.csv',scheduled)
    gates=checkrows('gate.csv')
    upstream=checkrows('upstream.csv',scheduled)
    assert len(rows)==12 and len(gates)==2 and len(upstream)==6
    assert {r['mode'] for r in gates}=={'static','combined'}
    assert choose()['gather']!=[16,50]
    for r in upstream+gates:
        ref=next(x for x in rows if x['mode']==r['mode'] and x['kernel']==r['kernel'])
        if r in gates:
            assert r['kernel']=='gather' and r['instructions_requested']=='25000'
            assert f"[prefix] n=25000 retired={r['instructions']} cycles={r['cycles']} time_ps={r['time_ps']}" in P(ref['log']).read_text()
        else:
            for key in ('instructions','cycles','time_ps','trace'):assert r[key]==ref[key]
    comparisons=[];events=[];summary=[]
    for k in kernels:
        group={r['mode']:r for r in rows if r['kernel']==k}
        assert set(group)==set(modes) and len({(r['trace'],r['warmup_retired'],r['instructions_requested']) for r in group.values()})==1
        assert all(group['static'][key]==group['combined'][key] for key in ('seed_cap','seed_fill','load_pc'))
        times={}
        for mode,r in group.items():
            text=P(r['log']).read_text()
            times[mode]={a:{} for a in marks}
            for a,b,c,t in re.findall(r'\[boundary\] n=(\d+) retired=(\d+) cycles=(\d+) time_ps=(\d+)',text):
                assert (250*int(c)<=int(t)<=500*int(c) if scheduled else int(t)==500*int(c)) and int(a)-512<int(b)<=int(a)
                times[mode][int(a)][int(b)]=int(t)
            if mode in ('runtime','combined'):
                moves=[]
                for line in text.splitlines():
                    if not line.startswith(('[edp fill]', '[set_duel cpu0_L1D] epoch ', '[edp cap+fill]')):continue
                    retired=int(re.search(r'retired=(\d+)',line)[1])-int(r['warmup_retired'])
                    events.append(dict(kernel=k,mode=mode,roi_retired=retired,event=line))
                    if 'accepted=true' in line or line.endswith('-> confirmed'):moves.append(retired)
                final,=re.findall(r'learn: (\d+) decisions, (\d+) accepted, .*final enabled=1 max_requests=(\d+) l1_fill=(\d+)',text)
                summary.append(dict(kernel=k,mode=mode,first_accepted_roi=moves[0] if moves else '',last_accepted_roi=moves[-1] if moves else '',cap_decisions=final[0],cap_accepted=final[1],fill_accepted=text.count('accepted=true'),duel_final_cap=final[2],duel_final_fill=final[3]))
        for a in marks:
            common=set.intersection(*(set(times[m][a]) for m in modes))
            if not common:raise ValueError(f'no common retirement group for {k} at {a}')
            n=max(common)
            t={m:times[m][a][n] for m in modes}
            result=dict(kernel=k,target=a,matched_retired=n,warmup_retired=group['fixed']['warmup_retired'])
            result.update({m+'_ps':t[m] for m in modes})
            for x,y in [('combined','runtime'),('combined','static'),('static','fixed'),('runtime','fixed'),('combined','fixed')]:
                result[x+'_vs_'+y+'_pct']=round((t[x]/t[y]-1)*100,5)
            comparisons.append(result)
    table('matched.csv',comparisons)
    table('events.csv',events)
    table('learning.csv',summary)
    print('PASS 6 upstream parity checks, 2 handoffs, 12 held-out cells and 24 exact retirement comparisons')
if __name__=='__main__':analyse()
