"""Offline Stage I risk outcomes, action ledger and complete-block contrasts."""
from pathlib import Path

import numpy as np
import pandas as pd

from evaluate_controller_007 import (BASE_ROWS, LEGACY, TH, THRESHOLDS, actions, arrays, audit_block, audit_hashes,
                                     audit_risk, legacy, reconstruct_contacts, rr, zone_of)
from edi_metrics import DRAC_CAP, DRAC_TH, DT, edi_excess, zone_mask
from paired_statistics import estimate
from risk_distribution_002 import episodes
from run_controller_007 import ANCHOR, ARMS, OUT, RUNS, SEEDS, cached, file_write, gate, hashes, hashfile

METRICS = ['edi','exposure','edi_rate','high_time','high_share','excess_mean','uncapped','saturation_time',
           'mean_drac','p95','p99','p999','episode_n','episode_rate','episode_mean','episode_median',
           *[f'{k}_{t:g}{r}' for k in ('tet','tit') for t in TH for r in ('','_rate')],
           *[f'{k}_{t:g}_same' for k in ('tet','tit') for t in TH]]
CONTRASTS = [('A0','Brake'),('A0','Lane'),('A0','Both'),('Brake','Both'),('Lane','Both'),('Brake','Lane')]


def time_risk(tt, same, total, earlier=None):
    out = {}
    if tt is None:  # Already checked, accepted A0 front-vehicle reconstruction.
        for tau in TH:
            for k in ['tet','tit']:
                out[f'{k}_{tau:g}'] = float(earlier[f'{k}_{tau:g}'])
                prop='same_tit' if k=='tit' else 'same'
                out[f'{k}_{tau:g}_same'] = float(earlier[f'{prop}_{tau:g}'])
    else:
        assert (tt<=same+1e-9).all() and (tt>0).all()
        for tau in TH:
            for s,v in [('',tt),('_same',same)]:
                out[f'tet_{tau:g}{s}'] = float((v<tau).sum()*DT)
                out[f'tit_{tau:g}{s}'] = float(np.maximum(tau-v,0.).sum()*DT)
    for tau in TH:
        for k in ['tet','tit']:
            key=f'{k}_{tau:g}'
            out[key+'_rate']=out[key]/total
    return out


def risk(path, arm, seed, base=None):
    # Baseline uses accepted saved trajectories; new runs retain exact region and risk values.
    with np.load(path) as a:
        distances = a['x']
        raw = a['drac']
    check = zone_of(distances)
    f,i = np.nonzero(check)
    bad = np.zeros(len(i),bool)
    tt=same=None
    if base is None:
        detail=arrays(RUNS/f'{arm}_{seed}_detail.npz')
        f,i,tt,same,bad = (detail[k] for k in ('frames','cars','ttc','ttc_same','bad'))
        d = detail['drac']
        zone=np.zeros_like(check)
        zone[f,i]=True
        assert int((check!=zone).sum())==rr(arm,seed)['zone_precision_diffs']
        assert np.array_equal(raw[zone],d.astype(raw.dtype))
        invalid_all=len(detail['frame_bad'])
    else:
        zone=check
        d=raw[zone].astype(float)
        invalid_all=0
        assert base.zone==len(d)*DT or np.isclose(base.zone,len(d)*DT,atol=1e-8,rtol=0)
    assert np.all(np.isfinite(d)) and len(d)>0
    in_zone=zone[ANCHOR+1:,1:]
    raw=raw[ANCHOR+1:,1:].astype(float)
    raw[in_zone]=d  # use authoritative recorded DRAC within the exact region
    high=in_zone & (raw>DRAC_TH)
    valid=np.isfinite(raw)
    weight=edi_excess(raw)
    ev, short=episodes(raw,in_zone,valid,high,ANCHOR+1,weight)
    dur=np.array([e['duration_s'] for e in ev])
    assert np.isclose(sum(e['edi'] for e in ev),edi_excess(d).sum()*DT,rtol=0,atol=1e-8)
    w=edi_excess(d)
    high_t=(d>DRAC_TH)
    total=len(d)*DT
    result=dict(arm=arm,seed=seed,edi=w.sum()*DT,exposure=total,edi_rate=w.mean(),
                high_time=high_t.sum()*DT,high_share=high_t.mean(),excess_mean=w[high_t].mean() if high_t.any() else np.nan,
                mean_drac=d.mean(),p95=np.quantile(d,.95),p99=np.quantile(d,.99),p999=np.quantile(d,.999),
                max_drac=d.max(),uncapped=np.maximum(d-DRAC_TH,0.).sum()*DT,
                saturation_time=(d>=DRAC_TH+DRAC_CAP).sum()*DT,
                episode_n=len(ev),episode_rate=len(ev)/total*3600,
                episode_mean=dur.mean() if len(dur) else np.nan,episode_median=np.median(dur) if len(dur) else np.nan,
                episode_shortmerge_n=len(short),nonpos_all_carframes=invalid_all,
                nonpos_zone_carframes=int(bad.sum()),nonpos_zone_edi=w[bad].sum()*DT,
                valid_gap_exposure=(~bad).sum()*DT,valid_gap_edi=w[~bad].sum()*DT,
                valid_gap_edi_rate=w[~bad].mean())
    result.update(time_risk(tt,same,total,base))
    result.update({f'threshold_{threshold:g}_time':float(((d>threshold) if threshold!=9 else (d>=9)).sum()*DT)
                   for threshold in THRESHOLDS})
    if tt is not None:
        result.update({f'valid_gap_{k}':v for k,v in time_risk(tt[~bad],same[~bad],result['valid_gap_exposure']).items()})
    else:
        result.update({f'valid_gap_{k}':v for k,v in time_risk(tt,same,total,base).items()})
    assert np.isclose(result['edi'],result['high_time']*np.nan_to_num(result['excess_mean']))
    assert np.isclose(result['edi'],result['exposure']*result['edi_rate'])
    if base is not None:
        assert np.isclose(result['edi'],base.edi,rtol=0,atol=1e-8)
    return result,[dict(arm=arm,seed=seed,**e) for e in ev],d


def summarize():
    gate('pilot')
    gate('contact')
    revision=hashes()
    dat, act_rows, event_rows, contact_rows, hist_rows, checks, inputs = ([] for _ in range(7))
    all_d={a:[] for a in ARMS}
    base=pd.read_csv(BASE_ROWS).set_index(['arm','seed'],verify_integrity=True)
    original_risk=pd.read_csv(BASE_ROWS).query('arm=="V2A1"')
    for s in SEEDS:
        checks.append(audit_block(s,ARMS if s==240 else ARMS[1:]))
        for a in ARMS:
            archive=a=='A0'
            row=legacy(a,s) if archive else rr(a,s)
            path=cached(s) if archive else RUNS/f'{a}_{s}.npz'
            values,ev,d=risk(path,a,s,base.loc[a,s] if archive else None)
            all_d[a].append(d)
            assert abs(values['edi']-row['edi_far'])<.000051, (a,s)
            if not archive:
                assert row['hashes']==revision
                values.update(audit_risk(a,s))
                src=actions(a,s)
                orders=src['requests']
                actual=src['completed_or_started']
                cache=arrays(path)
                x0=float(cache['x'][ANCHOR,0])
                ends=sum(e['t_end'] is not None for e in actual)
                nzone=sum(400<(x0-e['x_start'])%15000<=1500 for e in actual)
                act_rows.append(dict(arm=a,seed=s,reused=False,n_rx=row['n_rx'],
                                     n_message_lane_orders=len(orders),n_message_lane_started=len(actual),
                                     n_message_lane_completed=ends,n_message_lane_in_zone=nzone,
                                     n_message_lane_pending=len(row['lc_pending']),
                                     natural_lane_started=row['n_lc_events']-len(actual),
                                     **src['observation']))
                assert all(e['vid'] in {u['vid'] for u in src['received']} for e in orders)
                cur=dict(arm=a,seed=s,source=str(path),files=row['saved'])
                if a in LEGACY:
                    hist=legacy(a,s)
                    hist_rows.append(dict(arm=a,seed=s,old_edi=hist['edi_far'],new_edi=row['edi_far'],
                                          old_contact=hist['contact'],new_contact=row['contact'],
                                          old_lc=hist['lane_changes'],new_lc=row['lane_changes']))
                if row['contact']:
                    hits=reconstruct_contacts(RUNS,f'{a}_{s}',row['contact'])
                    assert len(hits)==row['contact']
                    contact_rows.extend(dict(arm=a,seed=s,**c) for c in hits)
            else:
                cur=dict(arm=a,seed=s,source=str(path),trajectory=hashfile(path))
                act_rows.append(dict(arm=a,seed=s,reused=True,n_rx=0,n_message_lane_orders=0,
                                     n_message_lane_started=0,n_message_lane_completed=0,n_message_lane_in_zone=0,
                                     n_message_lane_pending=0,natural_lane_started=row['n_lc_events'],
                                     msg_command_frames=0,applied_frames=0,applied_vehicles=0,impulse_mps=0.))
            inputs.append(cur)
            dat.append(values | dict(contact=row['contact'],n_lc_events=row['n_lc_events'],archived=archive))
            event_rows.extend(ev)
        print('verified block',s,flush=True)
    data=pd.DataFrame(dat)
    info=pd.DataFrame(act_rows)
    events=pd.DataFrame(event_rows)
    contacts=pd.DataFrame(contact_rows)
    archive=pd.DataFrame(hist_rows)
    assert len(data)==80 and len(data.query('archived'))==20 and not data.duplicated(['seed','arm']).any()
    assert contacts.shape[0]==data.contact.sum() and all(c not in info for c in ['v2_log','adoption_summary'])
    data.to_csv(OUT/'metrics.csv',index=False)
    info.to_csv(OUT/'actions.csv',index=False)
    events.to_csv(OUT/'episodes.csv',index=False)
    contacts.to_csv(OUT/'contact_pairs.csv',index=False)
    archive.to_csv(OUT/'historical_check.csv',index=False)
    pd.DataFrame(checks).drop(columns=['config']).to_csv(OUT/'fairness.csv',index=False)
    variants=data[data.nonpos_zone_carframes.gt(0)]
    variants.to_csv(OUT/'nonpositive_gap_runs.csv',index=False)
    groups=[]
    for a,df in data.groupby('arm',sort=False):
        risk_pool=np.concatenate(all_d[a]); e=events[events.arm==a]
        actions_sub=info[info.arm==a]
        g=dict(arm=a,n=len(df),contact_runs=int(df.contact.gt(0).sum()),contact_pairframes=int(df.contact.sum()),
               pooled_mean_drac=risk_pool.mean(),pooled_p95=np.quantile(risk_pool,.95),
               pooled_p99=np.quantile(risk_pool,.99),pooled_p999=np.quantile(risk_pool,.999),
               pooled_episode_n=len(e),pooled_episode_median=e.duration_s.median(),
               pooled_episode_p90=e.duration_s.quantile(.9),pooled_peak_p90=e.peak_drac.quantile(.9),
               mean_n_lc=df.n_lc_events.mean(),**{f'mean_{m}':df[m].mean() for m in METRICS},
               **{k:actions_sub[k].mean() for k in ['n_rx','n_message_lane_orders','n_message_lane_started',
                   'n_message_lane_completed','n_message_lane_in_zone','n_message_lane_pending',
                   'natural_lane_started','msg_command_frames','applied_frames','applied_vehicles','impulse_mps']})
        groups.append(g)
    group_table=pd.DataFrame(groups)
    group_table.to_csv(OUT/'groups.csv',index=False)
    clean=sorted(set(SEEDS)-set(data.loc[data.contact.gt(0),'seed']))
    out,each=[],[]
    # One common seed set per outcome. When a conditional quantity is undefined, drop the full block for that outcome.
    for m in METRICS+['valid_gap_edi','valid_gap_edi_rate','valid_gap_tet_2','valid_gap_tit_2']:
        wide=data.pivot(index='seed',columns='arm',values=m)
        wide=wide.where(wide.notna().all(axis=1),axis=0)
        for a,b in CONTRASTS:
            for name,ids in [('all',SEEDS),('clean_four',clean)]:
                p=wide.loc[list(ids)]
                pairs=[dict(seed=int(s),a=None if pd.isna(v[a]) else v[a],b=None if pd.isna(v[b]) else v[b],
                            contact_a=0,contact_b=0) for s,v in p.iterrows()]
                e=estimate(pairs)
                e.update(a=a,b=b,metric=m,sample=name,mean_a=p[a].mean(),mean_b=p[b].mean())
                e['lo'],e['hi']=e.get('diff_ci_pct',(np.nan,np.nan))
                e['ratio_lo'],e['ratio_hi']=e.get('ratio_ci',(np.nan,np.nan))
                e.pop('per_seed',None)  # Seed values are published once in paired_seeds.csv.
                out.append(e)
                if name=='all':
                    each.extend(dict(metric=m,a=a,b=b,seed=s,value_a=v[a],value_b=v[b],delta=v[b]-v[a],clean_four=s in clean)
                                for s,v in p.iterrows())
    pair_table=pd.DataFrame(out).drop(columns=['contact_seeds','n_contact'],errors='ignore')
    pair_table.to_csv(OUT/'contrasts.csv',index=False)
    pd.DataFrame(each).to_csv(OUT/'paired_seeds.csv',index=False)
    # Store the context comparator as an explicitly separate table.
    original_risk.to_csv(OUT/'v2a1_reference_reused.csv',index=False)
    key=['groups.csv','contrasts.csv','metrics.csv','episodes.csv','actions.csv','fairness.csv','contact_pairs.csv',
         'historical_check.csv','nonpositive_gap_runs.csv','paired_seeds.csv','v2a1_reference_reused.csv']
    file_write(OUT/'final_checks.json',dict(passed=True,n_seed_blocks=len(SEEDS),archived_a0=20,new_formal=60,
                                          pilot_a0_replays=1,clean_four_seeds=clean,contact_seed_count=len(SEEDS)-len(clean),
                                          new_episodes=int((events.arm!='A0').sum()),all_episodes=len(events),
                                          max_native_roundoff=float(max(abs(d['edi']-(legacy('A0',d['seed'])['edi_far'] if d['archived']
                                                                      else rr(d['arm'],d['seed'])['edi_far'])) for d in dat)),
                                          run_hashes=revision,audit_hashes=audit_hashes(),analysis_hash=hashfile(Path(__file__)),
                                          accepted_a0_file_hash=hashfile(BASE_ROWS),
                                          key_outputs={k:hashfile(OUT/k) for k in key},inputs=inputs))
    print(group_table[['arm','n','mean_edi','mean_edi_rate','mean_tet_2','contact_runs','contact_pairframes']].to_string(index=False))
    print(pair_table.query('metric=="edi"')[['sample','a','b','mean_a','mean_b','diff_mean','lo','hi','ratio_median','n_paired']].to_string(index=False))


if __name__=='__main__':
    summarize()
