"""Only authorize the other affected cells after matched pilot trajectory checks."""
import sys
from pathlib import Path
import numpy as np
import pandas as pd
from run_origin_008 import OUT, RUNS, RAW, DT, saved, revision, read, file_write, hashfile
from extract_strategy_008 import source
from risk_crosscheck_003 import event_frames
import evaluate_controller_007 as checks
import contact_strategy_008 as geo
from edi_metrics import edi_excess

def audit(job):
    a,s,i=job['arm'],job['seed'],job['vid']
    first=int(job['first_changed_k'])
    stop=job['last_k']
    tag=f'{a}_{s}'
    old=source(a,s)
    def prior(ext):return old.with_name(old.stem+ext)
    def path(ext):return RUNS/(tag+ext)
    row=saved(a,s)
    base=read(prior('_run.json'))
    for name in ('cfg','mode','native_draws_hash','native_draws','n_rx'):
        assert row[name]==base[name],(tag,name)
    for name,h in base['saved'].items():
        assert hashfile(old.parent/name)==h
    act=read(path('_actions.json'))
    orig=read(prior('_actions.json'))
    assert act['received']==orig['received']
    assert [o for o in act['requests'] if o['t']<=stop*DT]==[o for o in orig['requests'] if o['t']<=stop*DT]
    assert any(t['veh_id']==i and t['t_start']==stop*DT and t['from_lane']==1 and t['to_lane']==0 for t in orig['completed_or_started'])
    with np.load(old) as left,np.load(path('.npz')) as right:
        for k in ('x','v','lane','drac'):
            assert np.array_equal(left[k][:stop+1],right[k][:stop+1]),(tag,k,'prefix')
        lane=right['lane']
        assert lane[first-1,i]==0 and lane[first,i]==1 and left['lane'][stop+60,i]==0
    highprec=prior('_decisions.npz').exists()
    if highprec:
        with np.load(prior('_decisions.npz')) as x,np.load(path('_decisions.npz')) as y:
            for k in ('x64','v64','acc'):
                assert np.array_equal(x[k][:stop+1],y[k][:stop+1]),(tag,k)
    events=read(path('_events.json'))
    event_frames(events,lane)
    natural=[t for t in events if t['veh_id']==i and t['t_end']==first*DT]
    assert len(natural)==1 and natural[0]['incentive']>=.2 and natural[0] in read(prior('_events.json'))
    orders={o['vid']:o for o in act['requests']}
    done={e['veh_id']:e for e in act['completed_or_started']}
    revoke={e['vid']:e for e in row['cancelled']}
    expired={e['vid']:e for e in row['origin_expired']}
    assert i in expired and expired[i]['frame']==first and i not in done
    assert len(orders)==len(done)+len(revoke)+len(expired)+len(row['lc_pending'])==row['n_orders']
    assert set(orders)==set(done)|set(revoke)|set(expired)|set(row['lc_pending'])
    for j,o in orders.items():
        start=round(o['t']/DT)-1
        assert row['origin_lane'][str(j)]==lane[start,j]==0
        end=6399
        if j in done:
            e=done[j]
            end=round(e['t_start']/DT)
            assert e['from_lane']==0 and e['to_lane']==1 and e in events and e['t_start']>=o['t']+1.-1e-9
        if j in revoke:end=revoke[j]['frame']
        if j in expired:
            e=expired[j];end=e['frame']-1
            assert lane[end+1,j]!=0 and e['now']==lane[end+1,j]
        assert (lane[start:end+1,j]==0).all()
    with np.load(path('_decisions.npz')) as z:
        if a.endswith(('L2','L3')):
            g=z['gain']; eta=z['eta']; who=z['vid']; issued=z['ordered']
            valid=(g+3>=.2)&((eta<=20) if a.endswith('L2') else True)
            idx=np.flatnonzero(valid)
            assert set(idx[np.unique(who[idx],return_index=True)[1]])==set(np.flatnonzero(issued))
            assert set(who[issued])==set(orders) and set(who[z['cancel']])==set(revoke)
            assert all(done[j]['to_lane']==dest for j,dest in zip(who[issued],z['best_lane'][issued]) if j in done)
        else:assert all(o['eta']<=20. for o in orders.values())
    with np.load(path('_detail.npz')) as d:
        edi=float(edi_excess(d['drac']).sum()*DT)
        assert abs(edi-row['edi_far'])<.000051
        assert np.allclose(d['a_exec'],np.minimum(d['a_msg'],d['a_hdm']),rtol=0,atol=1e-12)
    checks.RUNS=geo.RUNS=RUNS
    risk=checks.audit_risk(a,s)
    hits=geo.contacts(tag)
    assert len(hits)==row['contact']
    file_write(OUT/f'{tag}_contacts.json',hits)
    return dict(arm=a,seed=s,vid=i,expired_s=first*DT,matching_through_s=stop*DT,full_precision=highprec,
        natural_start=natural[0]['t_start'],natural_end=natural[0]['t_end'],lane_at_previous_return_end=int(lane[stop+60,i]),
        expired=len(expired),wrong=0,request_n=len(orders),started=len(done),contact_before=base['contact'],
        contact=len(hits),edi_before=base['edi_far'],edi=edi,**risk)

if __name__=='__main__':
    phase=sys.argv[1]
    assert phase in ('pilot','all')
    jobs=[j for j in read(OUT/'scope.json')['jobs'] if phase=='all' or j['seed']==257]
    assert len(jobs)==(6 if phase=='all' else 3)
    records=[]
    for j in jobs:
        result=audit(j)
        records.append(result)
        print(result,flush=True)
    file_write(OUT/f'{phase}_checks.json',dict(passed=True,version=revision(),script=hashfile(Path(__file__)),records=records))