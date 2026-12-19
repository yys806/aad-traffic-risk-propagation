"""Validate policy delivery, longitudinal effects, lane decisions, risk and contacts."""
import sys, json
from contact_strategy_008 import contacts
from pathlib import Path
import numpy as np
from run_strategy_008 import OLD, OUT, RUNS, NEW, SEEDS, DESIGN, read, file_write, receipt, version, hashfile, gate
import evaluate_controller_007 as check
from edi_metrics import DT, edi_excess

def audit(a,s):
    tag=f'{a}_{s}'
    r=receipt(a,s)
    base=read(OLD/f'runs/Brake_{s}_run.json')
    assert all(r[k]==base[k] for k in ('cfg','native_draws_hash','native_draws','n_rx'))
    b=read(OLD/f'runs/Brake_{s}_actions.json')['received']
    act=read(RUNS/f'{tag}_actions.json')
    x=act['received']
    assert [(i['vid'],i['t'],i['rejection']) for i in x]==[(i['vid'],i['t'],None) for i in b]
    if a.startswith('B1'):assert x==b
    if a.startswith('B2'):
        alpha=read(DESIGN)['alpha']
        assert all(i['initial']==j['initial'] and i['target']==alpha*i['initial'] for i,j in zip(x,b))
    isbrake=a.startswith('B')
    bias=a.endswith(('L2','L3'))
    eta=a.endswith(('L1','L2'))
    assert r['switches']['requires_eta']==eta and r['switches']['bias']==(3. if bias else 0.)
    assert r['mode']==('blanket' if a.startswith('B2') else 'gradient' if isbrake else 'lanechange')
    assert (act['observation']['applied_frames']>0)==isbrake and not r['switches']['message_fallback']
    with np.load(check.cached(s)) as before,np.load(RUNS/f'{tag}.npz') as now:
        for name in ('x','v','lane'):
            assert np.array_equal(before[name][:401],now[name][:401]),(tag,name)
    d=check.arrays(RUNS/f'{tag}_detail.npz')
    assert abs(edi_excess(d['drac']).sum()*DT-r['edi_far'])<.000051
    assert np.allclose(d['a_exec'],np.minimum(d['a_msg'],d['a_hdm']),rtol=0,atol=1e-12)
    orders={i['vid']:i for i in act['requests']}
    done={i['veh_id']:i for i in act['completed_or_started']}
    cancel={i['vid'] for i in r['cancelled']}
    assert len(done)==r['n_msg_lc'] and len(cancel)==len(r['cancelled'])
    assert len(orders)==len(done)+len(cancel)+len(r['lc_pending'])
    assert set(orders)==set(done)|cancel|set(r['lc_pending'])
    if eta:assert all(i['eta']<=20 for i in orders.values())
    # The policy issues a request, not a binding destination. Check fidelity separately.
    events=read(RUNS/f'{tag}_events.json')
    deviations=[]
    for i,item in done.items():
        if item['from_lane']==0 and item['to_lane']==1: continue
        prior=[j for j in events if j['veh_id']==i and j['t_end'] is not None
               and j['t_end']<=item['t_start'] and j['t_end']>orders[i]['t'] and j['to_lane']==item['from_lane']]
        assert prior and prior[-1]['incentive']>=.2 and item['incentive']==0.,(tag,i,prior)
        deviations.append(dict(vid=i,request=orders[i],natural=prior[-1],executed=item))
    wrong=0
    with np.load(RUNS/f'{tag}_decisions.npz') as z:
        assert set(('v64','x64','acc'))<=set(z.files)
        if bias:
            frame,vid,g,t,issued,revoked,best=[z[k] for k in ('k','vid','gain','eta','ordered','cancel','best_lane')]
            valid=(g+3>=.2)&((t<=20) if eta else True)
            assert valid.any() and np.all(valid[issued]) and not valid[revoked].any()
            assert set(vid[issued])==set(orders) and set(vid[revoked])==cancel
            idx=np.flatnonzero(valid)
            first=idx[np.unique(vid[idx],return_index=True)[1]]
            assert set(first)==set(np.flatnonzero(issued)),tag
            for j in first:
                i=vid[j]
                assert abs(orders[i]['t']-(int(frame[j])+1)*DT)<1e-8
                assert abs(t[j]-orders[i]['eta'])<1e-8
                if i in done:wrong+=int(done[i]['to_lane']!=best[j])
            assert wrong==len(deviations),(tag,wrong,deviations)
            if not eta and s==240:assert any(o['eta']>20 for o in orders.values())
    check.RUNS=RUNS
    risk=check.audit_risk(a,s)
    hits=contacts(tag) if r['contact'] else []
    assert len(hits)==r['contact'],(tag,len(hits),r['contact'])
    assert all(not (h['zone_car1'] or h['zone_car2']) or h['frame'] in d['frames'] for h in hits)
    if hits or deviations:
        file_write(OUT/f'exception_{tag}.json',dict(hits=hits,deviations=deviations,
               execution_aligned=not deviations,nonpositive=int(d['bad'].sum())))
    return dict(arm=a,seed=s,edi=r['edi_far'],contact=r['contact'],zone_hits=sum(h['zone_car1'] or h['zone_car2'] for h in hits),
                n_rx=len(x),issued=len(orders),started=len(done),cancel=len(cancel),pending=len(r['lc_pending']),
                early=sum(o['eta']>20 for o in orders.values()),wrong_lane=len(deviations),execution_aligned=not deviations,**risk)

def main(stage):
    ss={'pilot':[240],'contact':[244,257]}[stage]
    history={}
    if stage=='contact':
        gate('pilot')
        history['s244']=len(check.reconstruct_contacts(OLD/'runs','Lane_244',23))
        for f in check.ORIGINAL.glob('y3_1c_bias*jsonl'):
            for line in f.read_text().splitlines():
                r=json.loads(line)
                if r['seed']==257:history[r['arm']]=r['contact']
        assert history['V2Bias30']>0 and history['V2Bias30E']==0 and history['V2Bias80E']>0
    rows=[]
    files={}
    for s in ss:
        for a in NEW:
            rows.append(audit(a,s))
            print(rows[-1],flush=True)
            p=RUNS/f'{a}_{s}_run.json'
            files[p.name]=hashfile(p)
    file_write(OUT/f'{stage}_pass.json',dict(passed=True,rows=rows,receipts=files,version=version(),
                                             history=history,contact_code=hashfile(Path(__file__).with_name('contact_strategy_008.py')),audit=hashfile(Path(__file__))))
if __name__=='__main__':main(sys.argv[1])
