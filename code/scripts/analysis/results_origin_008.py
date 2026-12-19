"""Integrate the six new traces with untouched cells. Store all outputs in the repair directory."""
from run_strategy_008 import SEEDS
from pathlib import Path
import numpy as np
import pandas as pd
import extract_strategy_008 as extract
import summarize_strategy_008 as stats
from origin_scope_008 import OUT,RAW,RUNS,check,hashfile,read,file_write
from run_origin_008 import revision,saved

CACHE=OUT/'extracted'
def csv(name):return pd.read_csv(RAW/f'{name}.csv',float_precision='round_trip')
def recalc():
    assert check()==read(OUT/'scope.json')['source']
    result=read(OUT/'all_checks.json')
    assert result['passed'] and result['version']==revision()
    assert result['script']==hashfile(Path(__file__).with_name('audit_origin_008.py'))
    checks={(e['arm'],e['seed']):e for e in result['records']}
    assert len(checks)==6
    CACHE.mkdir(exist_ok=True)
    # Reuse original extractors, storing expiry as a separately labelled cancellation.
    def report(a,s,verify):
        r=saved(a,s)
        r['cancelled']+=r['origin_expired']
        return r
    extract.CACHE=CACHE
    extract.RUNS=RUNS
    extract.ORIG={}
    extract.receipt=report
    extract.audit=lambda a,s:dict(checks[a,s],wrong_lane=checks[a,s]['wrong'])
    stats.OUT=OUT
    tables={name:csv(name) for name in ['metrics','episodes','actions','people','states','contact_pairs','index']}
    tables['actions']['expired']=0
    tables['people']['origin_expired']=False
    tables['index']['replaced']=False
    old=tables['metrics'].set_index(['arm','seed'])
    diff=[];detailed=[]
    for (a,s),audit in checks.items():
        tag=f'{a}_{s}'
        stat=extract.extract(a,s)
        r=saved(a,s)
        x=read(OUT/f'{tag}_contacts.json')
        def frame(k):return pd.read_csv(CACHE/f'{tag}_{k}.csv',float_precision='round_trip')
        people=frame('people');states=frame('states')
        expired={v['vid'] for v in r['origin_expired']}
        people['origin_expired']=people.vid.isin(expired)
        assert people.loc[people.origin_expired,'revoked'].all()
        people.loc[people.origin_expired,'revoked']=False
        where=states.vid.isin(expired)&(states.stage=='cancel')
        assert where.sum()==len(expired)
        states.loc[where,'stage']='origin_expired'
        stat['cancel']-=len(expired)
        stat['expired']=len(expired)
        path=RUNS/f'{tag}.npz'
        idx=dict(arm=a,seed=s,path=str(path),sha256=r['saved'][path.name],receipt=str(RUNS/f'{tag}_run.json'),
                 receipt_hash=stat['receipt'],replaced=True)
        m=frame('metrics')
        new=dict(metrics=m,people=people,states=states,episodes=frame('episodes'),actions=pd.DataFrame([stat]),
                 index=pd.DataFrame([idx]),contact_pairs=pd.DataFrame(x).assign(arm=a,seed=s))
        for name,table in tables.items():
            keep=table[~((table.arm==a)&(table.seed==s))]
            tables[name]=pd.concat([keep,new[name]],ignore_index=True) if len(new[name]) else keep
        delta=dict(arm=a,seed=s)
        for k in ['edi','edi_rate','tet_2','tet_1','tit_2','high_time','uncapped','contact','n_lc_events']:
            delta[k+'_old']=old.loc[(a,s),k]
            delta[k+'_new']=m.loc[0,k]
            delta[k+'_change']=delta[k+'_new']-delta[k+'_old']
        diff.append(delta)
        old_path=Path(csv('index').query('arm==@a and seed==@s').path.item())
        orig=old_path.with_name(old_path.stem+'_detail.npz')
        assert hashfile(orig)==read(old_path.with_name(old_path.stem+'_run.json'))['saved'][orig.name]
        with np.load(orig) as left,np.load(RUNS/f'{tag}_detail.npz') as right:
            detail={k:bool(np.array_equal(left[k],right[k])) for k in
                ['frames','cars','risk_leader','ttc','ttc_same','drac','bad']}
        with np.load(old_path) as left,np.load(path) as right:
            for k in ['x','v','lane','drac']:
                mask=(left[k]!=right[k])
                detail[k+'_all_diff']=int(mask.sum())
                detail[k+'_first_diff_frame']=int(np.flatnonzero(mask.any(axis=1))[0]) if mask.any() else None
            assert detail['lane_all_diff']>0
        detailed.append(dict(arm=a,seed=s,**detail))
        print(tag,delta['edi_change'],delta['contact_change'],flush=True)
    pd.DataFrame(detailed).to_csv(OUT/'trace_changes.csv',index=False)
    pd.DataFrame(diff).to_csv(OUT/'six_changes.csv',index=False)
    for k,t in tables.items():
        t.sort_values(['arm','seed'],kind='stable',inplace=True)
        t.to_csv(OUT/(k+'.csv'),index=False)
    acts=tables['actions'];p=tables['people'];risk=tables['metrics']
    assert len(risk)==200 and len(acts)==180 and not risk.duplicated(['arm','seed']).any()
    assert len(p)==5931 and not p.duplicated(['arm','seed','vid']).any() and not p.off_target.any()
    assert (p.issued.astype(int)==p[['started','revoked','origin_expired','pending']].sum(axis=1)).all()
    assert (acts.issued==acts.started+acts.cancel+acts.expired+acts.pending).all() and acts.wrong.sum()==0
    assert int(risk.contact.sum())==len(tables['contact_pairs'])
    episode_sums=tables['episodes'].groupby(['arm','seed']).edi.sum()
    assert np.allclose(episode_sums.reindex(risk.set_index(['arm','seed']).index,fill_value=0),risk.edi,rtol=0,atol=1.e-7)
    samples=dict(all=list(SEEDS),clean=sorted(set(SEEDS)-set(risk.loc[risk.contact>0,'seed'])))
    file_write(OUT/'samples.json',samples)
    stats.match_orders(p)
    metrics=list(csv('contrasts').metric.unique())
    actions=list(csv('action_contrasts').metric.unique())+['expired']
    risk.groupby('arm')[metrics].mean().loc[stats.ORDER].to_csv(OUT/'groups.csv')
    acts.groupby('arm')[actions].mean().to_csv(OUT/'action_summary.csv')
    stats.paired(acts,actions,samples,True).to_csv(OUT/'action_contrasts.csv',index=False)
    c=stats.paired(risk,metrics,samples)
    c.to_csv(OUT/'contrasts.csv',index=False)
    join=['sample','metric','contrast']
    combined=c.merge(csv('contrasts'),on=join,suffixes=('_new','_old'),validate='1:1')
    assert len(combined)==len(c)
    combined['shift']=combined.mean_new-combined.mean_old
    combined.to_csv(OUT/'contrast_changes.csv',index=False)
    print(combined.query("sample=='all' and metric=='edi'")[['contrast','mean_old','mean_new','shift','lo_new','hi_new']].round(5).to_string(index=False))
if __name__=='__main__':recalc()