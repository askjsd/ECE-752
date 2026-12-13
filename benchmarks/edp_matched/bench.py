#!/usr/bin/env python3
from contextlib import chdir
import zipfile
import os,sys,shutil,tempfile,lzma,hashlib,subprocess as sp
from pathlib import Path as P
from analyse import analyse,checkrows,root
from suite import *
if not __debug__:sys.exit('Enable Python assertions')
def materialize():
    for p in (root/'inputs').glob('*.xz'):
        target=P(p.stem)
        with lzma.open(p) as f,target.open('wb') as g:shutil.copyfileobj(f,g)
    for line in (root/'evidence/trace.sha256').read_text().splitlines():
        h,n=line.split()
        assert sha(n)==h
    for k in kernels:assert sha('test-'+k+'.champsim')!=sha('train-'+k+'.champsim')
    for p in ['test.nm','test.map','hints.bin','train.csv']:shutil.copy(root/'results'/p,p)
def verify():
    with tempfile.TemporaryDirectory() as folder, chdir(folder):
        materialize()
        shutil.copytree(root/'results','.',dirs_exist_ok=True)
        with zipfile.ZipFile(root/'results/logs.zip') as logs:
            logs.extractall()
        assert len(checkrows('train.csv'))==18
        analyse()
        for p in ('matched.csv','learning.csv','events.csv'):
            assert sha(p)==sha(root/'results'/p)
        for p in ('matrix.csv','gate.csv'):assert sha(p)==sha(root/'first-pass'/p)
        print('PASS both timing passes agree. All 6 traces hashed. Training choices:',choose())
def execute(command,build,out):
    build=build.resolve()
    out.mkdir()
    os.chdir(out)
    for exe in ['upstream','prototype']:shutil.copy2(build/exe,exe)
    P('binaries.sha256').write_text(''.join(sha(x)+'  '+x+'\n' for x in ['upstream','prototype']))
    if command=='fresh':
        os.environ['TRACER']=str(build/'source/champsim/dynamorio/dr_trace')
        shutil.copytree(build/'source/benchmarks','benchmarks')
        train()
        prepare()
    else:
        P('logs').mkdir()
        materialize()
        if command=='gate':return gate()
        table('upstream.csv',many(sim,[(k,m,600000) for k in kernels for m in ['fixed','runtime']]))
    matrix()
    analyse()
    if command=='replay':
        for p in ('matched.csv','learning.csv','events.csv'):
            assert sha(p)==sha(root/'results'/p),f'replay differs in {p}'
        print('PASS replay agrees with saved results')
if __name__=='__main__':
    if sys.argv[1]=='verify':verify()
    else:execute(sys.argv[1],P(sys.argv[2]),P(sys.argv[3]))
