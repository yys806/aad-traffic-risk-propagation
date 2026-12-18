"""Audit the four controller arms and compare complete seed blocks."""
import argparse
import json
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from edi_metrics import DT, DRAC_CAP, DRAC_TH, edi_excess, zone_mask
from evaluate_behavior_006 import reconstruct_contacts
from paired_statistics import estimate
from risk_crosscheck_003 import event_frames, restore
from risk_distribution_002 import episodes, keyed_rows, THRESHOLDS, QUANTILES
from run_controller_007 import ANCHOR, ARMS, OFFSETS, OUT, RUNS, SEEDS, cached, file_write, hashes, hashfile, read, receipt

ROAD = 15000.
TH = (1., 1.5, 2.)
ORIGINAL = Path('code/outputs/migrated/batchlogs')
BASE_ROWS = Path('code/outputs/replay/0.0.3/runs.csv')
LEGACY = dict(A0=('final_accept20.jsonl','A0'), Brake=('y3_1a_hw45_240-259.jsonl','V2A1GradNoLC'),
              Lane=('aad-stage1-agent__v2fixed_batch.jsonl','B1_nobrake'),
              V2A1=('final_accept20.jsonl','V2A1'))


def audit_hashes():
    dep = ['risk_crosscheck_003','risk_distribution_002','evaluate_behavior_006','paired_statistics']
    return {p.name: hashfile(p) for p in [Path(__file__), *(Path(__file__).with_name(n+'.py') for n in dep)]}


def legacy(arm, seed):
    return legacy_arm(arm)[seed]


@lru_cache
def legacy_arm(arm):
    file, old = LEGACY[arm]
    matched = [r for line in (ORIGINAL/file).read_text(encoding='utf-8').splitlines() if line.strip()
               for r in [json.loads(line)] if r['arm']==old]
    rows = {r['seed']:r for r in matched}
    assert len(rows)==len(matched) and set(SEEDS)<=rows.keys(), arm
    return rows


def arrays(p):
    with np.load(p, allow_pickle=False) as z:
        return {name:z[name] for name in z.files}


def zone_of(x):
    m = zone_mask(x,float(x[ANCHOR,0]),ROAD)
    m[:ANCHOR+1] = m[:,0] = False
    return m


def rr(arm, seed):
    r = receipt(arm,seed,verify=True)
    assert r, (arm,seed)
    return r


def actions(arm, seed):
    return read(RUNS/f'{arm}_{seed}_actions.json')


def audit_block(seed, arms):
    """Prefer actual run receipts to arm names or logged adoption shortcuts."""
    traj = arrays(cached(seed))
    rows = {a:rr(a,seed) for a in arms}
    assert len({r['native_draws_hash'] for r in rows.values()}) == 1, (seed,'noise')
    assert len({r['native_draws'] for r in rows.values()}) == 1 and rows[arms[0]]['native_draws'] > 0
    assert all(r['cfg']==rows[arms[0]]['cfg'] for r in rows.values()), 'different run settings'
    acts = {a:actions(a,seed) for a in arms}
    same_recipients = []
    for arm in arms:
        dr,lc = OFFSETS[arm]
        r, act = rows[arm], acts[arm]
        assert r['switches'] == dict(gradient=dr,message_lane_change=lc,message_fallback=False)
        got = arrays(RUNS/f'{arm}_{seed}.npz')
        for k in ('x','v','lane'):
            assert np.array_equal(got[k][:ANCHOR+1],traj[k][:ANCHOR+1]), (arm,seed,k,'before delivery')
        if arm == 'A0':
            assert all(np.array_equal(got[k],traj[k]) for k in traj), 'A0 full replay mismatch'
            assert r['n_rx']==0
        else:
            assert act['received'] and all(x['t']==(ANCHOR+1)*DT and x['rejection'] is None for x in act['received'])
            same_recipients.append([(x['vid'],x['t'],x['rejection']) for x in act['received']])
        assert bool(act['observation']['applied_frames']) == dr
        assert bool(r['n_orders']) == bool(r['n_msg_lc']) == lc
        assert len(act['completed_or_started']) <= len(act['requests']) and r['n_rx']==len(act['received'])
        detail = arrays(RUNS/f'{arm}_{seed}_detail.npz')
        hdm,msg,exc = (detail[k] for k in ('a_hdm','a_msg','a_exec'))
        assert int((exc<hdm-1e-12).sum())==act['observation']['applied_frames']
        assert np.allclose(exc,np.minimum(hdm,msg),atol=1e-12,rtol=0.)
        assert np.array_equal(detail['request_frame']>ANCHOR,np.ones(len(exc),bool))
        assert abs(edi_excess(detail['drac']).sum()*DT-r['edi_far'])<.000051, (arm,seed)
    assert same_recipients and all(x==same_recipients[0] for x in same_recipients)
    assert [(x['vid'],x['target'],x['initial']) for x in acts['Brake']['received']] == [
            (x['vid'],x['target'],x['initial']) for x in acts['Both']['received']], 'initial gradient targets'
    return dict(seed=seed,noise_hash=rows[arms[0]]['native_draws_hash'],draws=rows[arms[0]]['native_draws'],
                recipients=len(same_recipients[0]),arms=list(arms),config=rows[arms[0]]['cfg'])


def audit_risk(arm, seed):
    t = arrays(RUNS/f'{arm}_{seed}.npz')
    d = arrays(RUNS/f'{arm}_{seed}_detail.npz')
    x,v,lane = (t[k] for k in ('x','v','lane'))
    by_frame = event_frames(read(RUNS/f'{arm}_{seed}_events.json'),lane)
    f,i = d['frames'],d['cars']
    samples = [401,421,425,773,1193,2489,3989,6400]
    errors = []
    for k in samples:
        g,tt,lead,_,_ = restore(x[k].astype(float),v[k].astype(float),lane[k],by_frame,k,True)
        take = f==k
        ids = i[take]
        assert np.array_equal(lead[ids],d['risk_leader'][take]), (arm,k,'front vehicle')
        precise = d['ttc'][take]
        assert np.array_equal(np.isinf(tt[ids]),np.isinf(precise)), (arm,k,'TTC missingness')
        assert max(abs(g[ids]-d['drac'][take]),default=0) < .012, (arm,k,'DRAC')
        errors.extend(abs(g[ids]-d['drac'][take]).tolist())
        for threshold in TH:
            different = (tt[ids]<threshold)!=(precise<threshold)
            assert np.all(np.abs(precise[different]-threshold)<.003), (arm,k,'TTC')
    return dict(max_drac_frame_error=max(errors),n_check_frames=len(samples))


def pilot():
    check = audit_block(240,ARMS)
    out = []
    for arm in ARMS:
        r = rr(arm,240)
        assert r['contact']==0, (arm,'unexpected pilot contact')
        if arm in ('A0','Lane'):
            old = legacy(arm,240)
            assert all(r[k]==old[k] for k in ('edi_far','lane_changes','contact')), (arm,'historical mismatch')
        out.append(dict(arm=arm, edi=r['edi_far'],n_rx=r['n_rx'],lc=r['n_lc_events'],
                        n_message_lc=r['n_msg_lc'],contact=r['contact'],**actions(arm,240)['observation'],
                        **audit_risk(arm,240)))
    file_write(OUT/'pilot_pass.json',dict(passed=True,run_hashes=hashes(),audit_hashes=audit_hashes(),
                                        fairness=check,arms=out))
    print(pd.DataFrame(out).to_string(index=False),flush=True)


def contact_244():
    r = rr('Lane',244)
    old = legacy('Lane',244)
    ref = legacy('V2A1',244)
    assert r['edi_far']==old['edi_far'] and r['lane_changes']==old['lane_changes'], (r,old)
    assert r['contact']==old['contact']>0 and ref['contact']==0
    hits = reconstruct_contacts(RUNS,'Lane_244',r['contact'])
    assert len(hits)==r['contact']
    # Separate direct two-car geometry check for every matched frame.
    z = arrays(RUNS/'Lane_244.npz')
    frames=event_frames(read(RUNS/'Lane_244_events.json'),z['lane'])
    for hit in hits:
        k,a,b=hit['frame'],hit['car1'],hit['car2']
        ys={i:y for i,_,y in frames[k]}
        dlat=abs(ys.get(a,(z['lane'][k,a]+.5)*3.5)-ys.get(b,(z['lane'][k,b]+.5)*3.5))
        xa,xb=map(float,z['x'][k,[a,b]])
        ds=abs((xb-xa+ROAD/2)%ROAD-ROAD/2)
        assert ds<=5 and dlat<1.8 and np.isclose(ds,hit['separation_x']) and np.isclose(dlat,hit['separation_y'])
    pd.DataFrame(hits).to_csv(OUT/'contact_s244.csv',index=False)
    pairs=sorted({tuple(sorted([h['car1'],h['car2']])) for h in hits})
    res=dict(passed=True,run_hashes=hashes(),audit_hashes=audit_hashes(),hits=len(hits),pairs=pairs,
             first_frame=min(h['frame'] for h in hits),last_frame=max(h['frame'] for h in hits),
             zone_pair_frames=sum(h['zone_car1'] or h['zone_car2'] for h in hits),
             min_center_separation=min(h['separation_x'] for h in hits),historical=old['contact'],
             lane_edi=r['edi_far'],v2a1_edi=ref['edi_far'],v2a1_contacts=ref['contact'])
    file_write(OUT/'contact_pass.json',res)
    print(res,flush=True)


def main():
    p=argparse.ArgumentParser()
    p.add_argument('phase',choices=['pilot','contact','summary'])
    args=p.parse_args()
    {'pilot':pilot,'contact':contact_244,'summary':summary}[args.phase]()


def summary():
    from controller_results_007 import summarize
    summarize()


if __name__=='__main__':
    main()
