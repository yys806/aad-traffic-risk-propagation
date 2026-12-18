"""Local paired HDM behavior sensitivity. Production defaults are unchanged."""
import argparse
import copy
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys

import numpy as np

HOME = Path(__file__).resolve().parent
sys.path.insert(0, str(HOME.parent/'hdm'))
import hdm_core_v3 as h
import hdm_fast as fast

OUT = Path('code/outputs/replay/0.0.6')
ARM = ('A0', 'V2A1')
CASES = ('clearance','delay09','mixed_delay','two_leaders')
STEP = .05
BASE = Path('code/outputs/replay/0.0.2')
SEEDS = tuple(range(240,260))


def hashfile(file):
    with open(file, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def file_write(path, obj):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj, indent=2, allow_nan=False), encoding='utf-8')
    tmp.replace(path)


def clearance_ids(y, active, origin, target, lw, vw):
    vids=np.flatnonzero(active)
    if not len(vids):
        return vids
    sign=np.sign(target[vids]-origin[vids])
    displaced=(y[vids]-(origin[vids]+.5)*lw)*sign
    return vids[displaced >= .5*(lw+vw)-1e-12]


def filtered(idx, vids):
    if len(vids)==0:
        return idx
    out=copy.copy(idx)
    out.effective=list(idx.effective)
    out.pos_effective=list(idx.pos_effective)
    out._neg_x_effective=list(idx._neg_x_effective)
    out._fast_leader1=None
    if getattr(idx,'_fast_eff_member',None) is not None:
        out._fast_eff_member=idx._fast_eff_member.copy()
    for lane in np.unique(idx.lane[vids]):
        skip=set(vids[idx.lane[vids]==lane])
        order, pos, neg=idx._get_list_and_pos(int(lane))
        keep=[(i,x) for i,x in zip(order,neg) if i not in skip]
        out.effective[lane]=[i for i,_ in keep]
        out.pos_effective[lane]={i:j for j,i in enumerate(out.effective[lane])}
        out._neg_x_effective[lane]=[x for _,x in keep]
        if getattr(out,'_fast_eff_member',None) is not None:
            out._fast_eff_member[lane,list(skip)]=False
    return out


class Clearance:
    """A second index for acceleration only."""
    def __init__(self):
        self.last=set()
        self.trace=[]
        self.edited_frames=0
        self.changed_steady_queries=0

    def __call__(self,k,idx,y,active,origin,target,lw,vw):
        vids=clearance_ids(y,active,origin,target,lw,vw)
        cur=set(map(int,vids))
        if not cur:
            self.last=cur
            return idx
        view=filtered(idx,vids)
        before,after=fast.leader1_nonlc(idx),fast.leader1_nonlc(view)
        changed=np.flatnonzero((before!=after)&~active)
        self.changed_steady_queries+=int(len(changed))
        self.edited_frames+=1
        for old in sorted(cur-self.last):
            lane=int(origin[old])
            f=idx.get_follower(old,lane_id=lane)
            self.trace.append(dict(frame=int(k),old=old,lane=lane,target=int(target[old]),
                                   follower=None if f is None else int(f),
                                   follower_lc=None if f is None else bool(active[f]),
                                   old_leader=None if f is None else idx.get_leader(f,lane_id=lane),
                                   new_leader=None if f is None else view.get_leader(f,lane_id=lane),
                                   in_target=old in view.pos_effective[int(target[old])]))
            assert old not in view.pos_effective[lane] and old in idx.pos_effective[lane]
            assert old in view.pos_effective[int(target[old])]
        self.last=cur
        return view


def time_map(n,seed):
    dt_rng=np.random.default_rng([60826,seed])
    assigned=dt_rng.permutation(np.arange(1,n))
    tp=np.ones(n)
    split=len(assigned)//2
    tp[assigned[:split]]=.9
    tp[assigned[split:2*split]]=1.1
    return tp


def runner(job):
    case,arm,seed=job
    import run_s1_batch as batch
    import run_076_periodic as bind
    # Reject inherited experimental overrides instead of mixing conditions.
    assert not {k:v for k,v in os.environ.items() if k.startswith('AAD_') and v and k!='AAD_FAST'}
    folder=OUT/case
    folder.mkdir(parents=True,exist_ok=True)
    tag=f'{arm}_{seed}'
    receipt=folder/f'{tag}_run.json'
    if receipt.exists():
        old=json.loads(receipt.read_text(encoding='utf-8'))
        if not old.get('error') and old.get('hashes')==current_hashes():
            return old
    view=Clearance() if case=='clearance' else None
    captured={}
    original=h.run

    def run_experiment(*args,**kw):
        assert not args and kw['n_a']==1 and kw['Tprime']==1.0 and kw['seed']==seed
        kw['n_a']=2 if case.startswith('two_leaders') else 1
        if case in ('delay09','two_leaders_delay09'):
            kw['Tprime']=.9
        elif case in ('delay12','two_leaders_delay12'):
            kw['Tprime']=1.2
        elif case=='mixed_delay':
            kw['Tprime']=time_map(kw['N'],seed)
        if view is not None:
            kw['longitudinal_view']=view
        times=np.asarray(kw['Tprime'],dtype=float)
        captured['config']=dict(n_a=kw['n_a'], N=kw['N'], tau_mean=float(times.mean()),
                                tau_counts={str(x):int((times==x).sum()) if times.ndim else kw['N']
                                            for x in np.unique(times)},
                                tau_hash=hashlib.sha256(times.tobytes()).hexdigest(),
                                origin_exit=case=='clearance')
        z=original(**kw)
        prefix=folder/f'{tag}_detail.npz'
        tmp=prefix.with_name(prefix.stem+'.tmp.npz')
        np.savez_compressed(tmp,ttc=z['ttc'].astype(np.float32), risk_leader=z['hist_leader'].astype(np.int16),
                            tau=times, x_source_at_anchor=np.float64(z['hist_x'][400,0]))
        tmp.replace(prefix)
        return z

    h.run=run_experiment
    try:
        row=batch._job((arm,seed,str(folder)))
    finally:
        h.run=original
    row.update(case=case,hashes=current_hashes(),**captured)
    if view is not None:
        trace=folder/f'{tag}_exit.json'
        file_write(trace,dict(transitions=view.trace,edited_frames=view.edited_frames,
                              changed_steady_queries=view.changed_steady_queries))
    file_write(receipt,row)
    print(case,arm,seed,row.get('edi_far'),row.get('contact'),row.get('secs'),row.get('error',''),flush=True)
    return row


def current_hashes():
    deps=[Path(__file__)]
    deps += [HOME.parent/'hdm'/f'{x}.py' for x in ['hdm_core_v3','hdm_core_v2','hdm_fast','mobil','run_s1_batch','run_076_periodic','controller_v7']]
    return {x.name:hashfile(x) for x in deps}


def check_baseline():
    from edi_metrics import edi_excess, zone_mask
    from risk_distribution_002 import keyed_rows, check_log
    source=keyed_rows([Path('code/outputs/migrated/batchlogs/final_accept20.jsonl')])
    cached=keyed_rows([BASE/'pilot/batch.jsonl'])
    summary=[]
    for arm in ARM:
        log,file=cached[(arm,240)]
        check_log(log, source[(arm,240)][0])
        with np.load(file) as a:
            mask=zone_mask(a['x'],float(a['x'][400,0]),15000.)
            mask[:401]=False
            mask[:,0]=False
            edi=float(edi_excess(a['drac'][mask].astype(float)).sum()*.05)
            assert abs(edi-log['edi_far'])<.000051
        summary.append(dict(arm=arm,edi=edi,cached=log['edi_far'],sha=hashfile(file)))
    return summary


def check_geometry():
    # Mirror-image clearances and periodic nearest-neighbor identities.
    x=np.array([97.,2.,7.,15.,4.,7.])
    lane=np.array([1,1,1,0,0,2])
    active=np.array([False,True,False,False,False,False])
    o=np.where(active,lane,-1)
    target=np.where(active,0,-1)
    for dest in [0,2]:
        target[1]=dest
        sign=np.sign(dest-1)
        y=(lane+.5)*3.5
        y[1]+=sign*2.6499
        assert len(clearance_ids(y,active,o,target,3.5,1.8))==0
        y[1]=5.25+sign*2.65
        idx=h.build_lane_index(x,lane,3,{dest:[1]},period=100.)
        assert idx.get_leader(0)==1
        alt=filtered(idx,clearance_ids(y,active,o,target,3.5,1.8))
        assert alt.get_leader(0)==2  # via ring seam
        assert fast.leader1_nonlc(alt)[0]==2
        assert 1 in alt.pos_effective[dest]
        assert idx.get_leader(0)==1
    return True


def main():
    p=argparse.ArgumentParser()
    p.add_argument('phase',choices=['pilot','screen','extend','interaction'])
    p.add_argument('--case',choices=CASES)
    p.add_argument('--workers',type=int,default=6)
    q=p.parse_args()
    OUT.mkdir(parents=True,exist_ok=True)
    cases=(q.case,) if q.case else CASES
    if q.phase=='pilot':
        file_write(OUT/'baseline_pilot.json',dict(geometry=check_geometry(),baseline=check_baseline()))
        seeds=[240]
    else:
        pilot=json.loads((OUT/'pilot_pass.json').read_text(encoding='utf-8'))
        assert pilot['passed'] and pilot['hashes']==current_hashes()
        if q.phase=='screen':
            seeds=range(241,245)
        elif q.phase=='interaction':
            assert q.case is None
            cases=('delay12','two_leaders_delay12')
            seeds=range(240,245)
        else:
            seeds=range(245,260)
    jobs=[(k,a,s) for s in seeds for k in cases for a in ARM]
    with ProcessPoolExecutor(max_workers=q.workers,max_tasks_per_child=1) as pool:
        rows=list(pool.map(runner,jobs))
    if any(r.get('error') for r in rows):
        raise SystemExit(1)


if __name__=='__main__':
    main()
