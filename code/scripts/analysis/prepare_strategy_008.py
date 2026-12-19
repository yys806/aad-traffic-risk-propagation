"""Read-only reuse audit and pooled calibration, before new runs."""
from run_controller_007 import OUT as OLD, SEEDS, hashfile, read, file_write, hashes
from pathlib import Path
import pandas as pd
import numpy as np

OUT=OLD.parent/'0.0.8'
MAP={'A0':'A0','Brake':'B1','Lane':'L1','Both':'B1L1'}
NEW=('B2','B2L1','L2','B1L2','L3','B1L3')
def prepare():
    OUT.mkdir(exist_ok=True)
    old=read(OLD/'final_checks.json')
    assert old['passed'] and hashes()==old['run_hashes']
    assert all(hashfile(OLD/f)==h for f,h in old['key_outputs'].items())
    rx=[]
    for s in SEEDS:
        for a in ('Brake','Both'):
            f=OLD/f'runs/{a}_{s}_actions.json'
            assert read(OLD/f'runs/{a}_{s}_run.json')['saved'][f.name]==hashfile(f)
            got=read(f)['received']
            if a=='Brake': b=got
            else: assert b==got
        rx.extend(dict(seed=s,**r) for r in b)
    x=pd.DataFrame(rx)
    assert not x.duplicated(['seed','vid']).any() and (x.initial>0).all() and (x.target<=x.initial).all()
    ratio=float(x.target.sum()/x.initial.sum())
    x['b2_target']=ratio*x.initial
    x.to_csv(OUT/'calibration.csv',index=False)
    m=pd.read_csv(OLD/'metrics.csv').pivot(index='seed',columns='arm',values='edi')
    assert list(m.index)==list(SEEDS) and not m.isna().any().any()
    v=(m.Both-m.Lane-m.Brake+m.A0).to_numpy()
    draws=np.random.default_rng(8008).choice(v,(20000,len(v))).mean(1)
    data=dict(alpha=ratio,n=len(x),drop_mps=float((x.initial-x.target).mean()),
              old_interaction=float(v.mean()),ci=np.quantile(draws,[.025,.975]).tolist(),positive=int((v>0).sum()),
              calibration_hash=hashfile(OUT/'calibration.csv'),old=hashfile(OLD/'final_checks.json'))
    file_write(OUT/'design.json',data)
    print(data)

if __name__=='__main__': prepare()
