"""Summarize matched policies with one shared bootstrap draw per seed block."""
from pathlib import Path
import numpy as np
import pandas as pd
from extract_strategy_008 import OLD, OUT, MAP, ALL, NEW, SEEDS, CACHE, source, gate, hashfile, read, file_write
import extract_strategy_008 as extract
from run_strategy_008 import RUNS, version
from controller_results_007 import METRICS

FACTORS=[('B1','L1'),('B2','L1'),('B1','L2'),('B1','L3')]
ORDER=['A0','B1','B2','L1','L2','L3','B1L1','B2L1','B1L2','B1L3']
PRIMARY=['I_B1L1','L2-L3','B1L2-B1L3','I_ETA']
def weights():
    e=dict(zip(ORDER,np.eye(len(ORDER))))
    w={a+'-A0':e[a]-e['A0'] for a in ORDER[1:]}
    for b,l in FACTORS:
        w[b+l+'-'+l]=e[b+l]-e[l]
        w[b+l+'-'+b]=e[b+l]-e[b]
        w['I_'+b+l]=e[b+l]-e[b]-e[l]+e['A0']
    for plus,minus in [('B2','B1'),('B2L1','B1L1'),('L2','L1'),('L3','L1'),('L2','L3'),
                        ('B1L2','B1L1'),('B1L3','B1L1'),('B1L2','B1L3')]:
        w[plus+'-'+minus]=e[plus]-e[minus]
    w['I_braking']=w['I_B2L1']-w['I_B1L1']
    w['I_gain']=w['I_B1L2']-w['I_B1L1']
    w['I_ETA']=w['I_B1L2']-w['I_B1L3']
    assert np.array_equal(w['I_ETA'],w['B1L2-B1L3']-w['L2-L3'])
    assert all(sum(x)==0 for x in w.values())
    return pd.DataFrame.from_dict(w,orient='index',columns=ORDER)

def paired(data,cols,samples,action=False):
    w=weights()
    if not action:w.to_csv(OUT/'contrast_weights.csv',index_label='contrast')
    else:w=w.loc[['L2-L3','B1L2-B1L3','L2-L1','B1L2-B1L1','B2L1-B1L1','B2-B1']]
    blocks=[]; rows=[]
    for metric in cols:
        d=data.pivot(index='seed',columns='arm',values=metric).reindex(columns=ORDER)
        assert d.index.tolist()==list(SEEDS)
        values=d.fillna(0).to_numpy()@w.values.T
        # Missing in a contributing cell makes that contrast undefined.
        invalid=d.isna().astype(int).values@np.abs(w.values.T)>0
        values[invalid]=np.nan
        blocks.append(pd.DataFrame(values,index=d.index,columns=w.index).assign(metric=metric).reset_index())
    table=pd.concat(blocks,ignore_index=True)
    table.to_csv(OUT/('action_differences.csv' if action else 'differences.csv'),index=False)
    for sample,ss in samples.items():
        n=len(ss)
        assert n>=2
        idx=np.random.default_rng(8008).integers(0,n,(20000,n))
        wt=np.stack([(idx==i).sum(axis=1) for i in range(n)],axis=1)/n
        for metric,q in table[table.seed.isin(ss)].groupby('metric',sort=False):
            z=q[w.index].values
            boot=wt@z
            avg=z.mean(0)
            lo,hi=np.quantile(boot,[.025,.975],axis=0)
            med=np.median(z,axis=0)
            lowmed,himed=np.quantile(np.median(z[idx],axis=1),[.025,.975],axis=0) if metric=='edi' else (np.full(len(avg),np.nan),)*2
            loo=(n*avg-z)/(n-1)
            adjusted={}
            if metric=='edi' and not action:
                j=w.index.get_indexer(PRIMARY)
                err=boot[:,j].std(axis=0,ddof=1)
                assert (err>0).all()
                crit=np.quantile(np.max(np.abs(boot[:,j]-avg[j])/err,axis=1),.95)
                adjusted=dict(zip(j,crit*err))
            for j,name in enumerate(w.index):
                if invalid_count:=int(np.isnan(z[:,j]).sum()):
                    if action or metric in ['episode_mean','episode_median','excess_mean']:continue
                    raise ValueError((metric,name,invalid_count))
                radius=adjusted.get(j,np.nan)
                rows.append(dict(sample=sample,metric=metric,contrast=name,n=n,mean=avg[j],lo=lo[j],hi=hi[j],
                    family_lo=avg[j]-radius,family_hi=avg[j]+radius,median=med[j],median_lo=lowmed[j],median_hi=himed[j],
                    pos=int((z[:,j]>1e-10).sum()),neg=int((z[:,j]<-1e-10).sum()),
                    tie=int((np.abs(z[:,j])<=1e-10).sum()),loo_min=loo[:,j].min(),loo_max=loo[:,j].max()))
    return pd.DataFrame(rows)

def match_orders(p):
    pairs=[]
    for left,right in [('L2','L3'),('B1L2','B1L3'),('L2','L1'),('B1L2','B1L1')]:
        x=p[p.arm==left].set_index(['seed','vid'])
        y=p[p.arm==right].set_index(['seed','vid'])
        assert x.index.equals(y.index)
        for s in SEEDS:
            l=x.loc[s];r=y.loc[s]
            shared=l.started & r.started
            z=(l.loc[shared,'start_s']-r.loc[shared,'start_s'])
            pairs.append(dict(seed=s,contrast=left+'-'+right,n=len(l),common=int(shared.sum()),
                      only_left=int((l.started&~r.started).sum()),only_right=int((~l.started&r.started).sum()),
                      neither=int((~l.started&~r.started).sum()),later=int((z>0).sum()),earlier=int((z<0).sum()),
                      same=int((z==0).sum()),med_start_diff=z.median(),mean_start_diff=z.mean(),
                      med_position_diff=(l.loc[shared,'dist']-r.loc[shared,'dist']).median()))
    pd.DataFrame(pairs).to_csv(OUT/'matched_starts.csv',index=False)

def summarize():
    gate('pilot');gate('contact')
    m=pd.read_csv(OLD/'metrics.csv')
    e=pd.read_csv(OLD/'episodes.csv')
    for z in (m,e):z['arm']=z.arm.map(MAP)
    frames=[m];evs=[e];people=[];states=[];acts=[];checks=[]
    hits=[pd.read_csv(OLD/'contact_pairs.csv').replace({'arm':MAP})]
    sources=[]
    for s in SEEDS:
        for a in ALL:
            src=source(a,s)
            if a=='A0':
                sources.append(dict(arm=a,seed=s,path=str(src),sha256=hashfile(src)))
                continue
            tag=f'{a}_{s}'
            rec=read(CACHE/f'{tag}_ok.json')
            assert rec['script']==hashfile(Path(extract.__file__))
            stats=rec['stat']
            run=src.with_name(src.stem+'_run.json')
            assert stats['receipt']==hashfile(run)
            sources.append(dict(arm=a,seed=s,path=str(src),sha256=read(run)['saved'][src.name],
                                receipt=str(run),receipt_hash=stats['receipt']))
            acts.append(stats)
            people.append(pd.read_csv(CACHE/f'{tag}_people.csv'))
            states.append(pd.read_csv(CACHE/f'{tag}_states.csv'))
            if a in NEW:
                checks.append(rec['audit'])
                frames.append(pd.read_csv(CACHE/f'{tag}_metrics.csv'))
                evs.append(pd.read_csv(CACHE/f'{tag}_episodes.csv'))
                if stats['contact']:
                    h=read(OUT/f'exception_{tag}.json')['hits']
                    assert len(h)==stats['contact']
                    hits.append(pd.DataFrame(h).assign(arm=a,seed=s))
    risk=pd.concat(frames,ignore_index=True)
    acts=pd.DataFrame(acts)
    trace=pd.concat(people,ignore_index=True).sort_values(['arm','seed','vid'])
    episodes=pd.concat(evs,ignore_index=True)
    contact=pd.concat(hits,ignore_index=True).sort_values(['arm','seed','frame'])
    assert len(risk)==200 and len(acts)==180 and len(checks)==120 and len(sources)==200
    assert not trace.duplicated(['arm','seed','vid']).any() and len(trace)==659*9
    assert trace.groupby(['seed','vid']).arm.nunique().eq(9).all()
    assert not risk.duplicated(['arm','seed']).any() and int(risk.contact.sum())==len(contact)
    assert contact.groupby(['seed','arm']).size().eq(risk.query('contact>0').set_index(['seed','arm']).contact).all()
    for a in ['B1','B1L1','B1L2','B1L3','B2','B2L1']:
        x=trace[trace.arm==a]
        assert np.isclose((x.initial-x.target).mean(),read(OUT/'design.json')['drop_mps'],atol=1e-10,rtol=0)
    assert np.allclose(episodes.groupby(['arm','seed']).edi.sum().reindex(risk.set_index(['arm','seed']).index,fill_value=0),risk.edi,atol=1e-7,rtol=0)
    aligned=set(acts.loc[acts.wrong>0,'seed'])
    bad=set(risk.loc[risk.contact>0,'seed'])
    clean=[s for s in SEEDS if s not in bad]
    samples=dict(all=list(SEEDS),clean=clean,aligned_clean=[s for s in clean if s not in aligned],
                 aligned=[s for s in SEEDS if s not in aligned])
    file_write(OUT/'samples.json',samples)
    match_orders(trace)
    for df,name in [(risk,'metrics'),(episodes,'episodes'),(contact,'contact_pairs'),(acts,'actions'),
                    (trace,'people'),(pd.concat(states,ignore_index=True),'states'),(pd.DataFrame(checks),'audit'),
                    (pd.DataFrame(sources),'index')]:
        df.to_csv(OUT/(name+'.csv'),index=False)
    allcols=METRICS+['valid_gap_edi','valid_gap_edi_rate','valid_gap_exposure','max_drac',
                    *[k for k in risk if k.startswith(('threshold_','valid_gap_t'))]]
    ratios=risk.groupby('arm')[allcols].mean().loc[ORDER]
    ratios['contact_runs']=risk.groupby('arm').contact.apply(lambda v:(v>0).sum())
    ratios['valid_pair_frames_excluded']=risk.groupby('arm').nonpos_zone_carframes.sum()
    ratios.to_csv(OUT/'groups.csv')
    a_cols=['issued','started','cancel','pending','early','natural','wrong','applied','dose','seconds',
            'median_order','median_eta','median_start','median_dist','median_wait','zone_starts','first_min']
    acts.groupby('arm')[a_cols].mean().loc[ORDER[1:]].to_csv(OUT/'action_summary.csv')
    paired(acts,a_cols,samples,True).to_csv(OUT/'action_contrasts.csv',index=False)
    results=paired(risk,allcols,samples)
    results.to_csv(OUT/'contrasts.csv',index=False)
    original=results.query("sample=='all' and metric=='edi' and contrast=='I_B1L1'").iloc[0]
    assert np.allclose([original['mean'],original.lo,original.hi],
                       [read(OUT/'design.json')['old_interaction'],*read(OUT/'design.json')['ci']])
    print(ratios[['edi','edi_rate','tet_2','tet_1','contact_runs']].round(4))
    print(samples)
    file_write(OUT/'summary_check.json',dict(verified=True,runs=len(risk),new=len(checks),audited_frames=sum(r['n_check_frames'] for r in checks),
        max_error=max(r['max_drac_frame_error'] for r in checks),people=len(trace),episodes=len(episodes),
        hit_frames=len(contact),affected_seeds=sorted(map(int,bad)),off_target_seeds=sorted(map(int,aligned)),
        input_version=version(),tables={p.name:hashfile(p) for p in OUT.glob('*.csv')}))
if __name__=='__main__':summarize()
