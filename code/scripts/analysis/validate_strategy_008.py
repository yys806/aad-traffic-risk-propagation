"""Offline file identity, stage-specific EDI, paired algebra, and trace checks."""
from pathlib import Path
import platform, subprocess
import pandas as pd
import numpy as np
from run_strategy_008 import read, OUT, OLD, RUNS, SEEDS, version, hashfile, file_write, NEW
from summarize_strategy_008 import ORDER
from edi_metrics import zone_mask, DT
from extract_strategy_008 import source
from prepare_strategy_008 import MAP

def verify():
    first=read(OLD/'final_checks.json')
    main=read(OUT/'summary_check.json')
    assert main['input_version']==version()
    assert main['verified'] and first['passed']
    for key,d in [('key_outputs',OLD),('tables',OUT)]:
        expected=(first if d==OLD else main)[key]
        for n,h in expected.items():assert hashfile(d/n)==h,n
    assert not list(RUNS.glob('*partial*'))
    assert len(list(RUNS.glob('*_run.json')))==120
    old={(MAP[r['arm']],r['seed']):r for r in first['inputs']}
    risk=pd.read_csv(OUT/'metrics.csv').set_index(['seed','arm'])
    blocks=[]; files=0; peak=0
    for a in ORDER:
        for s in SEEDS:
            src=source(a,s)
            if a=='A0':
                assert hashfile(src)==old[a,s]['trajectory']
                files+=1
                with np.load(src) as z:
                    x=z['x']
                    mask=zone_mask(x,x[400,0],15000.)
                    mask[:401]=False;mask[:,0]=False
                    k,i=np.nonzero(mask)
                    d=z['drac'][mask].astype(float)
            else:
                cfg=read(src.with_name(src.stem+'_run.json'))
                if a not in NEW:assert cfg['saved']==old[a,s]['files']
                else:assert cfg['hashes']==version()
                assert len(cfg['saved'])==(5 if a in NEW else 4)
                for n,h in cfg['saved'].items():
                    assert hashfile(src.parent/n)==h,n
                    files+=1
                with np.load(src.with_name(src.stem+'_detail.npz')) as z:
                    k,d=z['frames'],z['drac']
                    assert np.isfinite(d).all() and k.min()>400 and k.max()<=6400
                    if a in NEW:
                        rows=z['request_frame'].astype(int)-1
                        vid=z['request_vid'].astype(int)
                        with np.load(src.with_name(src.stem+'_decisions.npz')) as q:
                            v=q['v64']
                            if len(rows):
                                recv=read(src.with_name(src.stem+'_actions.json'))['received']
                                target={r['vid']:r['target'] for r in recv}
                                pred=np.maximum(-3.,(np.array([target[j] for j in vid])-v[rows,vid])/5.)
                                assert np.allclose(pred,z['a_msg'],rtol=0,atol=1.e-11)
                                actual=q['acc'][rows+1,vid]
                                assert np.allclose(actual,z['a_exec'],rtol=0,atol=1.e-11)
            w=DT*np.maximum(np.minimum(d,9.)-3.4,0.)
            delta=abs(w.sum()-risk.loc[(s,a),'edi'])
            peak=max(peak,delta)
            assert delta<1e-7
            blocks.append(dict(seed=s,arm=a,through_146=w[k<=2920].sum(),after_146=w[k>2920].sum(),total=w.sum()))
        print('validated',a,files,flush=True)
    b=pd.DataFrame(blocks)
    b.to_csv(OUT/'phase_edi.csv',index=False)
    stats=[]
    for col in ('total','through_146','after_146'):
        z=b.pivot(index='seed',columns='arm',values=col)
        v={'L2-L3':z.L2-z.L3,'B1L2-B1L3':z.B1L2-z.B1L3,'B2-B1':z.B2-z.B1}
        for l,br in [('L1','B1'),('L2','B1'),('L3','B1'),('L1','B2')]:
            v['I_'+br+l]=(z[br+l]-z[l])-(z[br]-z.A0)
        v['I_ETA']=v['B1L2-B1L3']-v['L2-L3']
        for name,q in v.items():
            if col=='total':
                ref=pd.read_csv(OUT/'differences.csv').query("metric=='edi'").set_index('seed')[name]
                assert np.allclose(q,ref,atol=1.e-7,rtol=0.)
            draws=np.random.default_rng(8008).choice(q.to_numpy(),(20000,len(q))).mean(1)
            stats.append(dict(window=col,contrast=name,mean=q.mean(),lo=np.quantile(draws,.025),hi=np.quantile(draws,.975)))
    pd.DataFrame(stats).to_csv(OUT/'phase_contrasts.csv',index=False)
    assert files==860
    scripts=Path(__file__).parent
    assert not subprocess.check_output(['git','diff','HEAD','--name-only','--','code/scripts/hdm'])
    assert sum(1 for _ in (OUT/'extracted').glob('*_ok.json'))==180
    file_write(OUT/'validation.json',dict(data_verified=True,execution_fully_aligned=False,
       data_files=files,max_edi_error=peak,base_production_hashes_match=True,python=platform.python_version(),
       numpy=np.__version__,pandas=pd.__version__,git=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
       tables={p.name:hashfile(p) for p in OUT.glob('*.csv')},
       scripts={p.name:hashfile(p) for p in scripts.glob('*_008.py')}))

if __name__=='__main__':verify()
