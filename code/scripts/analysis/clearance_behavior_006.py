"""Descriptive event pairs for the earlier removal of old longitudinal leaders."""
import json

import numpy as np
import pandas as pd

from hdm_departure_005 import center_lanes, gap, load_run, physical_neighbors
from risk_crosscheck_003 import DT, END, L, event_frames
from run_behavior_006 import ARM, OUT, SEEDS


def state(x, lane, events):
    center, _, _ = center_lanes(lane, events, event_frames(events, lane))
    return center, physical_neighbors(x, center)[0]


def response(x, v, center, ahead, k, f, n):
    row = dict(v_at_clearance=v[k,f], closing=v[k,f]-v[k,n])
    for label, steps in [('early',14),('two',40)]:
        end = k+steps
        valid = end<=END and np.all(center[k:end+1,f]==center[k,f])
        same = valid and np.all(ahead[k:end+1,f]==n)
        row[label+'_dv'] = float(v[end,f]-v[k,f]) if valid else np.nan
        row[label+'_shrink'] = float(gap(x,k,f,n)-gap(x,end,f,n)) if same else np.nan
        if label=='early':
            early = np.diff(v[k:end+1,f])/DT if valid else []
            sustained = np.convolve(np.asarray(early)>=.3,np.ones(8,dtype=int),'valid') if valid else []
            row['early_sustained'] = float(np.any(np.asarray(sustained)==8)) if valid else np.nan
    return row


def analyze(arm, seed):
    tag = OUT/'clearance'/f'{arm}_{seed}'
    def read(suffix):
        return json.loads(tag.with_name(tag.name+suffix).read_text(encoding='utf-8'))
    transitions = read('_exit.json')['transitions']
    events = read('_events.json')
    with np.load(tag.with_suffix('.npz')) as z:
        x, v, lane = z['x'].astype(float)%L, z['v'].astype(float), z['lane']
    center, ahead = state(x,lane,events)
    x0, v0, lane0, events0, *_ = load_run(arm,seed)
    center0, ahead0 = state(x0,lane0,events0)
    lookup = {}
    for e in events0:
        key = e['veh_id'],e['from_lane'],e['to_lane']
        lookup.setdefault(key,[]).append(round(e['t_start']/DT)+46)
    used=set()
    rows=[]
    for e in transitions:
        k, f, o, n = [e[z] for z in ('frame','follower','old','new_leader')]
        key=o,e['lane'],e['target']
        row=dict(arm=arm,seed=seed,frame=k,follower=f,old=o,new=n,status='ineligible_edited')
        rows.append(row)
        if (f is None or f==0 or n is None or e['follower_lc'] or e['old_leader']!=o or n==o
                or ahead[k,f]!=n or center[k,f]!=e['lane']):
            continue
        row['status']='no_comparable_baseline'
        candidates = [t for t in lookup.get(key,[]) if abs(t-k)<=20 and (key,t) not in used]
        if not candidates:
            continue
        # Verify the same physical follower, old leader and new leader at baseline.
        j=min(candidates,key=lambda t:abs(t-k))
        if (ahead0[j,f]!=n or center0[j,f]!=e['lane'] or j<17
                or ahead0[j-17,f]!=o or ahead[k-17,f]!=o):
            continue
        used.add((key,j))
        row.update(status='matched',base_frame=j)
        for prefix,args in [('early_exit',(x,v,center,ahead,k,f,n)),('baseline',(x0,v0,center0,ahead0,j,f,n))]:
            row.update({prefix+'_'+k:v for k,v in response(*args).items()})
    return rows


def main():
    runs=[(arm,seed) for seed in SEEDS for arm in ARM if (OUT/'clearance'/f'{arm}_{seed}_exit.json').is_file()]
    data=pd.DataFrame([r for a,s in runs for r in analyze(a,s)])
    data.to_csv(OUT/'clearance_event_pairs.csv',index=False)
    print(data.groupby(['arm','status']).size().to_string())
    rows=[]
    for arm, d in data.query('status=="matched"').groupby('arm'):
        for key in ['v_at_clearance','closing','early_dv','early_sustained','two_dv','joint','two_shrink']:
            if key=='joint':
                cols=[p+'_'+k for p in ['baseline','early_exit'] for k in ['two_dv','two_shrink']]
                d1=d.dropna(subset=cols)
                a,b=[(d1[p+'_two_dv']>.5)&(d1[p+'_two_shrink']>2.) for p in ['baseline','early_exit']]
                n=len(d1)
                dif=b.astype(float)-a.astype(float)
            else:
                d1=d.dropna(subset=['baseline_'+key,'early_exit_'+key])
                a,b=d1['baseline_'+key], d1['early_exit_'+key]
                n=len(d1)
                dif=b-a
            rows.append(dict(arm=arm,metric=key,n=n,seeds=d1.seed.nunique(),baseline=a.mean(),early_exit=b.mean(),
                             delta=dif.mean(),mean_seed_delta=dif.groupby(d1.seed).mean().mean()))
    summary=pd.DataFrame(rows)
    summary.to_csv(OUT/'clearance_event_summary.csv',index=False)
    print(summary.round(4).to_string(index=False))


if __name__=='__main__':
    main()
