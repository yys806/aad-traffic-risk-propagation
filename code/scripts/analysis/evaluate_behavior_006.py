"""Independent geometry, provenance and paired risk statistics for 0.0.6."""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from run_behavior_006 import ARM, BASE, CASES, OUT, current_hashes, hashfile, file_write
from edi_metrics import edi_excess, zone_mask
from risk_crosscheck_003 import CAR, DT, K, L, event_frames, h, restore


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def check_pilot():
    evidence=[]
    for arm in ARM:
        cached=BASE/'pilot'/f'{arm}_240.npz'
        with np.load(cached) as f:
            base={k:f[k] for k in ['x','v','lane']}
        for case in CASES:
            folder=OUT/case
            path=folder/f'{arm}_240'
            r=read(path.with_name(path.name+'_run.json'))
            assert not r.get('error') and r['hashes']==current_hashes()
            cfg=r['config']
            assert cfg['n_a']==(2 if case=='two_leaders' else 1) and cfg['N']==709
            assert abs(cfg['tau_mean']-(.9 if case=='delay09' else 1.))<1e-14
            if case=='mixed_delay':
                assert cfg['tau_counts']=={'.9':354,'1.0':1,'1.1':354} or cfg['tau_counts']=={'0.9':354,'1.0':1,'1.1':354}
            if any(r.get(f) is None for f in ['contact','edi_far']):
                raise ValueError(r)
            with np.load(path.with_suffix('.npz')) as f:
                z={k:f[k] for k in ['x','v','lane','drac']}
            with np.load(path.with_name(path.name+'_detail.npz')) as f:
                t=f['ttc']
                lead=f['risk_leader']
            assert z['x'].shape==(6401,709) and np.isfinite(z['v']).all() and np.isfinite(z['drac']).all()
            assert not np.isnan(t).any()
            m=zone_mask(z['x'],float(z['x'][400,0]),15000.)
            m[:401]=False
            m[:,0]=False
            edi=float(edi_excess(z['drac'][m].astype(float)).sum()*.05)
            assert abs(edi-r['edi_far'])<.000051, (arm,case,edi,r['edi_far'])
            event=read(path.with_name(path.name+'_events.json'))
            fr=event_frames(event,z['lane'])
            checks=[]
            for k in [401,773,1193,2489,3989,6400]:
                d,q,j,_,_=restore(z['x'][k].astype(float),z['v'][k].astype(float),z['lane'][k],fr,k,True)
                assert np.array_equal(j,lead[k]) and np.all(np.isinf(q)==np.isinf(t[k])), (arm,case,k)
                error=float(np.max(np.abs(d-z['drac'][k])))
                assert error<.012, (arm,case,k,error)
                checks.append(error)
            row=dict(arm=arm,case=case,edi=edi,contact=r['contact'],max_drac_frame_error=max(checks))
            if case=='clearance':
                tr=read(path.with_name(path.name+'_exit.json'))
                assert tr['changed_steady_queries']>0
                first=min(e['frame'] for e in tr['transitions'])
                for key in ['x','v','lane']:
                    assert np.array_equal(base[key][:first+1],z[key][:first+1]), (arm,key,first)
                keyset={(e['veh_id'],round(e['t_start']/.05)+46):(e['from_lane'],e['to_lane']) for e in event}
                for e in tr['transitions']:
                    assert keyset[(e['old'],e['frame'])]==(e['lane'],e['target']) and e['in_target']
                start=[e for e in tr['transitions'] if e['old_leader']==e['old'] and e['new_leader']!=e['old']
                       and not e['follower_lc']]
                assert len(start)>0 and all(e['new_leader'] is not None for e in start)
                row.update(first_clearance_frame=first,removed_events=len(tr['transitions']),changed_followers=len(start),
                           changed_rows=int(np.count_nonzero(np.any(base['v']!=z['v'],axis=0))))
            evidence.append(row)
    z=pd.DataFrame(evidence)
    same=z.query('case=="delay09" and arm=="A0"').edi.iloc[0]
    old=read(Path('code/outputs/migrated/tprime_ablation_2.1.1.json'))['tp0.9']
    historic=next(r for r in old if r['seed']==240)
    assert abs(same-historic['edi_far'])<.000051
    assert z.contact.eq(0).all(), z
    cfg=[read(OUT/'mixed_delay'/f'{a}_240_run.json')['config']['tau_hash'] for a in ARM]
    assert len(set(cfg))==1
    file_write(OUT/'pilot_pass.json',dict(passed=True,hashes=current_hashes(),observations=evidence,
                                        historical_delay09_A0_s240_agrees=True))
    print(z.to_string(index=False))


def metric(path, details=None):
    with np.load(path) as z:
        x,d=z['x'],z['drac']
    mask=zone_mask(x,float(x[400,0]),15000.)
    mask[:401]=False
    mask[:,0]=False
    d=d[mask].astype(float)
    w=edi_excess(d)
    out=dict(edi=float(w.sum()*.05),exposure=float(len(d)*.05),edi_rate=float(w.mean()),
             high_time=float((d>3.4).sum()*.05),high_share=float((d>3.4).mean()),
             excess_mean=float(w[d>3.4].mean()) if (d>3.4).any() else np.nan,
             drac_max=float(d.max()),drac_p999=float(np.quantile(d,.999)),
             saturation_time=float((d>=9.).sum()*.05),
             uncapped=float(np.maximum(d-3.4,0).sum()*.05))
    if details is not None:
        with np.load(details) as f:
            t=f['ttc'][mask].astype(float)
        assert not np.isnan(t).any()
        for threshold in [1.,1.5,2.]:
            out[f'tet{threshold}']=float((t<threshold).sum()*.05)
            out[f'tit{threshold}']=float(np.maximum(threshold-t,0).sum()*.05)
    return out


def reconstruct_contacts(folder, tag, expected):
    """Recover longitudinal and lateral overlap independently from archived trajectory and events."""
    with np.load(folder/f'{tag}.npz') as f:
        x, lane = f['x'].astype(float)%L, f['lane']
    zone=zone_mask(x,x[K,0],L)
    y=(lane.astype(float)+.5)*h.LANE_WIDTH
    for k, changes in enumerate(event_frames(read(folder/f'{tag}_events.json'),lane)):
        for i, _, yp in changes:
            y[k,i]=yp
    w=np.argsort(x,axis=1)
    xx=np.take_along_axis(x,w,axis=1)
    yy=np.take_along_axis(y,w,axis=1)
    rows=[]
    for q in range(1,x.shape[1]):
        gap=(np.roll(xx,-q,axis=1)-xx)%L
        close=gap<=CAR
        if not close[K+1:].any():
            break
        lat=np.abs(np.roll(yy,-q,axis=1)-yy)
        i,j=np.nonzero(close & (lat<1.8))
        rows.extend(dict(frame=int(k),time_s=k*DT,car1=int(w[k,m]),car2=int(w[k,(m+q)%x.shape[1]]),
                         separation_x=gap[k,m],separation_y=lat[k,m],
                         zone_car1=bool(zone[k,w[k,m]]),zone_car2=bool(zone[k,w[k,(m+q)%x.shape[1]]]))
                    for k,m in zip(i,j) if k>K)
    if len(rows)!=expected and folder.name!='delay12':
        raise ValueError((str(folder),tag,expected,len(rows)))
    return rows


def all_results():
    ref={ (r['arm'],r['seed']):r for line in Path('code/outputs/migrated/batchlogs/final_accept20.jsonl').read_text().splitlines()
         if line.strip() for r in [json.loads(line)]}
    base_stats=pd.read_csv('code/outputs/replay/0.0.3/runs.csv').set_index(['arm','seed'],verify_integrity=True)
    recs=[]
    for seed in range(240,260):
        for arm in ARM:
            folder=BASE/('pilot' if seed==240 else 'batch')
            row=ref[(arm,seed)]
            m=metric(folder/f'{arm}_{seed}.npz')
            b=base_stats.loc[arm,seed]
            assert abs(m['edi']-row['edi_far'])<.000051 and abs(m['exposure']-b.zone)<1e-8
            for t in [1.,1.5,2.]:
                for family in ['tet','tit']:
                    m[f'{family}{t}']=float(b[f'{family}_{t:g}'])
            recs.append(dict(case='baseline',arm=arm,seed=seed,contact=row['contact'],n_lc_events=row['n_lc_events'],**m))
    contact_rows=[]
    contact_runs=[]
    historic=[]
    historic_rows={r['seed']:r for r in read(Path('code/outputs/migrated/tprime_ablation_2.1.1.json'))['tp0.9']}
    for case in [*CASES,'delay12','two_leaders_delay12','two_leaders_delay09','limited_fill']:
        for f in sorted((OUT/case).glob('*_run.json')):
            r=read(f)
            if r.get('error'):
                continue
            assert r['hashes']==current_hashes()
            tag=f'{r["arm"]}_{r["seed"]}'
            m=metric(f.parent/f'{tag}.npz',f.parent/f'{tag}_detail.npz')
            assert abs(m['edi']-r['edi_far'])<.000051
            if case=='delay09' and r['arm']=='A0' and r['seed'] in historic_rows:
                old=historic_rows[r['seed']]['edi_far']
                historic.append(dict(seed=r['seed'],old=old,new=m['edi'],delta=m['edi']-old))
                assert abs(m['edi']-old)<.000051
            if r['contact']:
                hits=reconstruct_contacts(f.parent,tag,r['contact'])
                contact_rows.extend(dict(case=case,arm=r['arm'],seed=r['seed'],**c) for c in hits)
                contact_runs.append(dict(case=case,arm=r['arm'],seed=r['seed'],logged=r['contact'],
                                         reconstructed=len(hits),first_frame=min(c['frame'] for c in hits),
                                         last_frame=max(c['frame'] for c in hits),
                                         zone_contact_pairs=sum(c['zone_car1'] or c['zone_car2'] for c in hits)))
            recs.append(dict(case=case,arm=r['arm'],seed=r['seed'],contact=r['contact'],n_lc_events=r['n_lc_events'],**m))
    data=pd.DataFrame(recs)
    assert not data.duplicated(['case','arm','seed']).any()
    for col in ['tet1.0','tet1.5','tet2.0','tit1.0','tit1.5','tit2.0']:
        data[col+'_rate']=data[col]/data.exposure
    assert np.allclose(data.edi,data.exposure*data.edi_rate)
    assert np.allclose(data.edi,data.high_time*data.excess_mean.fillna(0))
    data.to_csv(OUT/'metrics.csv',index=False)
    rng=np.random.default_rng(60026)
    report=[]
    pairs=[]
    quantities=[]
    raw_base=data.query('case=="baseline"').pivot(index='seed',columns='arm',values='edi')
    main=raw_base.V2A1-raw_base.A0
    for case,d in data.groupby('case',sort=False):
        p=d.pivot(index='seed',columns='arm',values='edi').dropna()
        delta=p.V2A1-p.A0
        ratio=p.V2A1/p.A0.replace(0,np.nan)
        offset=delta-main.loc[p.index]
        clean=~p.index.isin(d.loc[d.contact.gt(0),'seed'])
        replicate=rng.integers(0,len(delta),(20000,len(delta)))
        bdelta=delta.to_numpy()[replicate].mean(axis=1)
        boffset=offset.to_numpy()[replicate].mean(axis=1)
        with np.errstate(invalid='ignore'):
            valid_ratio=ratio.dropna().to_numpy()
            b_ratio=np.median(valid_ratio[rng.integers(0,len(valid_ratio),(20000,len(valid_ratio)))],axis=1) if len(valid_ratio) else []
        dlow,dhigh=np.quantile(bdelta,[.025,.975])
        olow,ohigh=np.quantile(boffset,[.025,.975])
        rlow,rhigh=np.quantile(b_ratio,[.025,.975]) if len(b_ratio) else (np.nan,np.nan)
        report.append(dict(case=case,n=len(p),a0=p.A0.mean(),v2=p.V2A1.mean(),delta=delta.mean(),
                           delta_lo=dlow,delta_hi=dhigh,delta_min=delta.min(),delta_max=delta.max(),
                           pos=int((delta>0).sum()),zero=int((delta==0).sum()),neg=int((delta<0).sum()),
                           median_ratio=float(np.median(valid_ratio)) if len(valid_ratio) else np.nan,
                           ratio_n=ratio.notna().sum(),ratio_lo=rlow,ratio_hi=rhigh,
                           sensitivity=offset.mean(),sensitivity_lo=olow,sensitivity_hi=ohigh,
                           effect_retained=delta.mean()/main.loc[p.index].mean(),contact=int(d.contact.sum()),
                           no_contact_n=int(clean.sum()),no_contact_delta=delta[clean].mean(),
                           no_contact_sensitivity=offset[clean].mean()))
        for s in p.index:
            pairs.append(dict(case=case,seed=s,a0=p.loc[s,'A0'],v2=p.loc[s,'V2A1'],delta=delta.loc[s],
                              baseline_delta=main.loc[s],sensitivity=offset.loc[s],ratio=ratio.loc[s]))
        paired_cols=['exposure','edi_rate','high_time','high_share','excess_mean','saturation_time',
                     'drac_max','drac_p999','uncapped']+[c for c in d if c.startswith(('tet','tit'))]
        for col in paired_cols:
            values=d.pivot(index='seed',columns='arm',values=col).loc[p.index]
            diff=values.V2A1-values.A0
            quantities.append(dict(case=case,metric=col,a0=values.A0.mean(),v2=values.V2A1.mean(),
                                   paired_diff=diff.mean(),n_complete=int(diff.notna().sum()),
                                   pos=int(diff.gt(0).sum()),zero=int(diff.eq(0).sum()),neg=int(diff.lt(0).sum())))
    pd.DataFrame(pairs).to_csv(OUT/'paired_seeds.csv',index=False)
    report=pd.DataFrame(report)
    report.to_csv(OUT/'summary.csv',index=False)
    pd.DataFrame(quantities).to_csv(OUT/'other_metrics.csv',index=False)
    pd.DataFrame(contact_rows).to_csv(OUT/'contact_audit.csv',index=False)
    pd.DataFrame(contact_runs).to_csv(OUT/'contact_runs.csv',index=False)
    pd.DataFrame(historic).sort_values('seed').to_csv(OUT/'delay09_archive_check.csv',index=False)
    print(report.round(4).to_string(index=False))


def verify():
    from run_behavior_006 import SEEDS
    from departure_004 import PILOT
    from risk_distribution_002 import check_log, keyed_rows

    expected=dict(clearance=SEEDS,delay09=SEEDS,mixed_delay=SEEDS,two_leaders=SEEDS[:5])
    reference={(r['arm'],r['seed']):r
               for line in Path('code/outputs/migrated/batchlogs/final_accept20.jsonl').read_text().splitlines()
               if line.strip() for r in [json.loads(line)]}
    cache=keyed_rows([BASE/'pilot/batch.jsonl', BASE/'batch/batch.jsonl'])
    for key,(row,_) in cache.items():
        check_log(row,reference[key])
    metrics=pd.read_csv(OUT/'metrics.csv').set_index(['case','arm','seed'],verify_integrity=True)
    receipts={}
    earliest=[]
    for case, seeds in expected.items():
        actual={f.stem for f in (OUT/case).glob('*_run.json')}
        assert actual=={f'{a}_{s}_run' for s in seeds for a in ARM}, (case,actual)
        receipts[case]=len(actual)
        for s in seeds:
            tau_hash=[]
            for a in ARM:
                tag=OUT/case/f'{a}_{s}'
                r=read(tag.with_name(tag.name+'_run.json'))
                assert r['hashes']==current_hashes() and not r.get('error')
                assert r['cfg']==cache[a,s][0]['cfg'], (case,a,s,r['cfg'],cache[a,s][0]['cfg'])
                assert metrics.loc[case,a,s].contact==r['contact']
                cfg=r['config']
                assert cfg['n_a']==(2 if case=='two_leaders' else 1)
                assert cfg['origin_exit']==(case=='clearance')
                assert abs(cfg['tau_mean']-(.9 if case=='delay09' else 1.))<1e-14
                if case=='mixed_delay':
                    assert cfg['tau_counts']=={'0.9':354,'1.0':1,'1.1':354}
                    tau_hash.append(cfg['tau_hash'])
                if case!='clearance':
                    continue
                tr=read(tag.with_name(tag.name+'_exit.json'))
                assert tr['changed_steady_queries']>0
                es=read(tag.with_name(tag.name+'_events.json'))
                event_keys={(e['veh_id'],round(e['t_start']/DT)+46,e['from_lane'],e['to_lane']) for e in es}
                for t in tr['transitions']:
                    assert (t['old'],t['frame'],t['lane'],t['target']) in event_keys and t['in_target']
                first=min(t['frame'] for t in tr['transitions'])
                cached=BASE/('pilot' if s==240 else 'batch')/f'{a}_{s}.npz'
                with np.load(cached) as f, np.load(tag.with_suffix('.npz')) as z:
                    for key in ['x','v','lane']:
                        assert np.array_equal(f[key][:first+1],z[key][:first+1]), (a,s,key,first)
                earliest.append(int(first))
            if case=='mixed_delay':
                assert len(set(tau_hash))==1, s
    simulated=pd.read_parquet(OUT/'real_replay_events.parquet')
    dev={r for ds,r in PILOT if ds=='highD'}
    assert not set(simulated.rec)&dev and simulated.error.lt(1e-9).all()
    for col in ['human','center','clearance','completion','det_center','det_clearance','det_completion']:
        assert np.allclose(sum(simulated[f'{col}_{k}'] for k in ['acc','hold','dec']),1.)
        assert (simulated[col+'_joint']<=simulated[col+'_fill']).all()
    events=pd.read_csv(OUT/'clearance_event_pairs.csv')
    assert len(events.groupby(['arm','seed']))==40
    contacts=pd.read_csv(OUT/'contact_runs.csv')
    clean_audit=contacts.query('case!="delay12"')
    assert (clean_audit.logged==clean_audit.reconstructed).all()
    trial=contacts.query('case=="delay12"')
    assert trial.arm.nunique()==2 and trial.logged.min()>0 and trial.reconstructed.min()>0
    assert len(list((OUT/'two_leaders_delay12').glob('*_run.json')))==0
    file_write(OUT/'final_checks.json',dict(passed=True,receipts=receipts,
               full_clearance_prefix_checks=len(earliest),first_release_frame_range=[min(earliest),max(earliest)],
               matched_delay_hashes=len(expected['mixed_delay']),replay_events=len(simulated),
               replay_development_excluded=True,maximum_replay_scalar_error=float(simulated.error.max()),
               stopped_delay12_completed=len(trial),hashes=current_hashes()))
    print(read(OUT/'final_checks.json'))


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('mode',choices=['pilot','summary','verify'])
    q=p.parse_args()
    {'pilot':check_pilot,'summary':all_results,'verify':verify}[q.mode]()
