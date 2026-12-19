"""Detect every possible activation using the original discrete lane history."""
from pathlib import Path
import numpy as np
import pandas as pd
from run_strategy_008 import OUT as RAW, version, file_write, hashfile, read
from edi_metrics import DT

OUT=RAW/'origin_guard'
RUNS=OUT/'runs'
INDEX=RAW/'index.csv'
def check():
    v=read(RAW/'validation.json')
    assert v['data_verified'] and not v['execution_fully_aligned']
    for name,h in v['scripts'].items():assert hashfile(Path(__file__).with_name(name))==h
    for name,h in v['tables'].items():assert hashfile(RAW/name)==h
    assert version()==read(RAW/'summary_check.json')['input_version']
    return hashfile(RAW/'validation.json')

def scan():
    old=check()
    RUNS.mkdir(exist_ok=True,parents=True)
    idx=pd.read_csv(INDEX)
    assert len(idx)==200 and not idx.duplicated(['arm','seed']).any()
    flags=[]; counts=[]
    for r in idx.itertuples():
        path=Path(r.path)
        assert hashfile(path)==r.sha256
        if r.arm=='A0':
            counts.append((r.arm,r.seed,0,0))
            continue
        assert hashfile(Path(r.receipt))==r.receipt_hash
        rec=read(Path(r.receipt))
        act=path.with_name(path.stem+'_actions.json')
        assert hashfile(act)==rec['saved'][act.name]
        t=read(act)
        done={j['veh_id']:j for j in t['completed_or_started']}
        cancelled={j['vid']:j['frame'] for j in rec.get('cancelled',[])}
        with np.load(path) as z:lane=z['lane']
        n=0
        for o in t['requests']:
            i=o['vid']; first=round(o['t']/DT)-1
            origin=int(lane[first,i])
            assert origin==0 and sum((i in done,i in cancelled,i in rec['lc_pending']))==1
            stop=(round(done[i]['t_start']/DT) if i in done else cancelled.get(i,6399))
            changes=np.flatnonzero(lane[first+1:stop+1,i]!=origin)
            flip=bool(len(changes))
            if flip:
                n+=1
                assert i in done and done[i]['from_lane']==1 and done[i]['to_lane']==0
            flags.append(dict(arm=r.arm,seed=r.seed,vid=i,origin=origin,request_s=o['t'],last_k=stop,
                changed=flip,first_changed_k=first+1+int(changes[0]) if flip else None))
        counts.append((r.arm,r.seed,len(t['requests']),n))
    rows=pd.DataFrame(flags)
    counts=pd.DataFrame(counts,columns=['arm','seed','requests','expired'])
    keys=['arm','seed','vid']
    rev=pd.read_csv(RAW/'reversals.csv')
    yes=rows[rows.changed]
    assert len(rows)==4399 and len(yes)==len(rev)==6
    assert set(map(tuple,yes[keys].values))==set(map(tuple,rev[keys].values))
    assert (counts.expired<=1).all()
    rows.to_csv(OUT/'requests_before.csv',index=False)
    counts.to_csv(OUT/'scope.csv',index=False)
    file_write(OUT/'scope.json',dict(source=old,script=hashfile(Path(__file__)),requests=len(rows),
        jobs=yes.to_dict('records'),reused=int((counts.expired==0).sum())))
    print(yes.to_string(index=False),flush=True)
if __name__=='__main__':scan()