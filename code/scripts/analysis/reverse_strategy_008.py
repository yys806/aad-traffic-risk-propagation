"""Audit intervening natural moves, direction fidelity and matched-block sensitivity. No simulation."""
import numpy as np
import pandas as pd
from extract_strategy_008 import OUT, read, source, file_write, SEEDS, hashfile
from summarize_strategy_008 import ORDER, weights
from edi_metrics import DT, edi_excess
from risk_crosscheck_003 import event_frames

def verify():
    people=pd.read_csv(OUT/'people.csv',float_precision='round_trip')
    audit=[]; cases=[]; starts=[]
    for (a,s),block in people.groupby(['arm','seed']):
        path=source(a,s)
        events=read(path.with_name(path.stem+'_events.json'))
        acts=read(path.with_name(path.stem+'_actions.json'))
        msg={(e['veh_id'],e['t_start']) for e in acts['completed_or_started']}
        assert len(msg)==len(acts['completed_or_started'])
        assert msg.issubset({(e['veh_id'],e['t_start']) for e in events})
        with np.load(path) as z:lane=z['lane']
        event_frames(events,lane)
        for row in block[block.issued].itertuples():
            i=row.vid
            k=round(row.order_s/DT)-1
            assert lane[k,i]==0
            stop=row.start_s if row.started else row.cancel_s if row.revoked else 320.0
            prior=[e for e in events if e['veh_id']==i and e['t_start']<stop and
                   (e['t_end'] is None or e['t_end']>k*DT) and (i,e['t_start']) not in msg]
            intervening=[e for e in prior if e['t_end'] is not None and e['t_end']<=stop]
            if not row.started:
                if prior:
                    audit.append(dict(arm=a,seed=s,vid=i,stage='pending' if row.pending else 'revoked',
                                      moves=len(prior),order_s=row.order_s,until=stop))
                continue
            f=round(stop/DT)
            e,=[e for e in events if e['veh_id']==i and round(e['t_start']/DT)==f]
            assert (i,e['t_start']) in msg and lane[f,i]==row.from_lane==e['from_lane']
            assert row.to_lane==e['to_lane'] and stop>=row.order_s+1.-1e-8
            if e['t_end'] is not None:assert lane[round(e['t_end']/DT),i]==row.to_lane
            # Closest signed coordinate about the fixed anchor. Not distance to moving queue.
            starts.append(dict(arm=a,seed=s,vid=i,wait=row.wait_s,order_eta=row.order_eta,
              start_s=stop,downstream=row.dist>7500,after_hold=stop>=146,long_wait=row.wait_s>20,
              in_zone=bool(row.in_zone),intervening_moves=len(intervening),back=row.to_lane==0))
            if not intervening:assert not row.off_target
            if intervening or row.off_target:
                assert len(intervening)==1 and row.off_target and row.to_lane==0
                natural=intervening[0]
                assert natural['from_lane']==0 and natural['to_lane']==1 and natural['incentive']>=.2
                assert e['incentive']==0. and e['from_lane']==1
                assert lane[round(natural['t_end']/DT):f+1,i].min()==1
                assert row.order_s<natural['t_start']<natural['t_end']<stop
                if np.isfinite(row.best):assert row.best==1
                cases.append(dict(arm=a,seed=s,vid=i,order_s=row.order_s,eta=row.order_eta,
                      natural_start=natural['t_start'],natural_end=natural['t_end'],return_start=stop,
                      return_end=e['t_end'],wait_s=row.wait_s,downstream_m=15000-row.dist,
                      in_zone=bool(row.in_zone),gain=row.gain,natural_gain=natural['incentive']))
    pd.DataFrame(audit,columns=['arm','seed','vid','stage','moves','order_s','until']).to_csv(OUT/'pending_interventions.csv',index=False)
    cases=pd.DataFrame(cases).sort_values(['seed','arm'])
    cases.to_csv(OUT/'reversals.csv',index=False)
    st=pd.DataFrame(starts)
    assert len(st)==people.started.sum() and len(cases)==people.off_target.sum()
    st.to_csv(OUT/'execution_check.csv',index=False)
    st.groupby('arm').agg(n=('vid','size'),back=('back','sum'),over20=('long_wait','sum'),
        after_hold=('after_hold','sum'),downstream=('downstream','sum'),in_zone=('in_zone','sum'),
        wait_median=('wait','median'),start_median=('start_s','median')).to_csv(OUT/'execution_summary.csv')
    print(cases.to_string(index=False))
    print('unexecuted with intervening moves',len(audit))
    return cases

def influence(cases):
    m=pd.read_csv(OUT/'metrics.csv')
    W=weights()
    dif=pd.read_csv(OUT/'differences.csv').query('metric=="edi"').set_index('seed')
    stat=[]; rows=[]
    contacts=m.loc[m.contact>0]
    for name,w in W.iterrows():
        arms=w.index[w.ne(0)]
        bad=set(cases[cases.arm.isin(arms)].seed)
        c=set(contacts[contacts.arm.isin(arms)].seed)
        # Pair-specific exclusions never discard just one member of a comparison.
        d=dif[name]
        for sample,omit in [('relevant_reverse',bad),('relevant_contact',c),('relevant_both',bad|c)]:
            z=d[~d.index.isin(omit)]
            boot=np.random.default_rng(8008).choice(z.to_numpy(),(20000,len(z))).mean(axis=1)
            stat.append(dict(contrast=name,sample=sample,n=len(z),excluded=' '.join(map(str,sorted(omit))),
                       full=d.mean(),mean=z.mean(),shift=z.mean()-d.mean(),lo=np.quantile(boot,.025),
                       hi=np.quantile(boot,.975),pos=int((z>1e-10).sum()),neg=int((z< -1e-10).sum())))
        for s in sorted(bad):
            rows.append(dict(contrast=name,seed=s,delta=d[s],leave_one_out=d.drop(s).mean(),
                             shift=d.drop(s).mean()-d.mean()))
    pd.DataFrame(stat).to_csv(OUT/'reversal_influence.csv',index=False)
    pd.DataFrame(rows).to_csv(OUT/'reversal_seeds.csv',index=False)
    # Which exposure was already realized before the first return? Exact cuts, same within a block.
    cuts=[]
    for s,block in cases.groupby('seed'):
        t=block.return_start.min()
        for a in ORDER:
            path=source(a,s)
            if a=='A0':
                with np.load(path) as z:
                    x=z['x'].astype(float)
                    from edi_metrics import zone_mask
                    mask=zone_mask(x,x[400,0],15000.)
                    mask[:401]=False;mask[:,0]=False
                    f,i=np.nonzero(mask)
                    drac=z['drac'][mask].astype(float)
            else:
                with np.load(path.with_name(path.stem+'_detail.npz')) as z:
                    f,i,drac=z['frames'],z['cars'],z['drac']
            contrib=edi_excess(drac)*DT
            before=f<=round(t/DT)
            total=m[(m.arm==a)&(m.seed==s)].edi.iloc[0]
            assert abs(contrib.sum()-total)<1.e-5,(s,a,contrib.sum(),total)
            ids=block[block.arm==a].vid
            cuts.append(dict(seed=s,arm=a,cut_s=t,before=contrib[before].sum(),after=contrib[~before].sum(),
                             after_returning_vehicle=contrib[(~before)&np.isin(i,ids)].sum() if len(ids) else np.nan))
    pd.DataFrame(cuts).to_csv(OUT/'reversal_windows.csv',index=False)

if __name__=='__main__':
    cases=verify()
    influence(cases)
