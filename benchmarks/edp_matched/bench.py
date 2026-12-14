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
def verify_clocks():
    from compare_clocks import compare
    with tempfile.TemporaryDirectory() as folder:
        base = P(folder).resolve()
        for name in ('fixed', 'dvfs'):
            out = base / name
            out.mkdir()
            with chdir(out):
                materialize()
                files = root / 'dvfs-results'
                if name == 'dvfs':
                    for p in files.glob('*.csv'):
                        shutil.copy(p, p.name)
                    with zipfile.ZipFile(files/'logs.zip') as z:
                        z.extractall()
                    analyse(True)
                    for p in ('matched.csv','learning.csv','events.csv'):
                        assert sha(p)==sha(files/p)
                else:
                    shutil.copy(files/'fixed-matrix.csv','matrix.csv')
                    with zipfile.ZipFile(files/'fixed-logs.zip') as z:
                        z.extractall()
                shutil.copy(files/(name+'-binaries.sha256'),'binaries.sha256')
        compare(base/'fixed', base/'dvfs', base/'clock_pairs.csv')
        assert sha(base/'clock_pairs.csv') == sha(root/'dvfs-results/clock_pairs.csv')


def execute(command,build,out):
    build=build.resolve()
    scheduled = command == 'dvfs'
    if scheduled:
        if (build/'clock-revision.txt').read_text().strip() != 'e222c2514b8cc5bb1c51376fe4b5770b4f738f61':
            raise ValueError('Rebuild with the pinned clock fix before running DVFS')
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
        table('upstream.csv',many(sim,[(k,m,600000,16,50,'upstream',scheduled) for k in kernels for m in ['fixed','runtime']]))
    matrix(scheduled)
    analyse(scheduled)
    if command=='replay':
        for p in ('matched.csv','learning.csv','events.csv'):
            assert sha(p)==sha(root/'results'/p),f'replay differs in {p}'
        print('PASS replay agrees with saved results')
if __name__=='__main__':
    if sys.argv[1]=='verify':
        verify()
        verify_clocks()
    else:execute(sys.argv[1],P(sys.argv[2]),P(sys.argv[3]))
