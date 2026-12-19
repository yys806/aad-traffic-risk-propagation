"""Check the new receipts and extract comparable action and exposure data offline."""
from pathlib import Path
import argparse, time
import numpy as np
import pandas as pd
from prepare_strategy_008 import OLD, OUT, SEEDS, MAP, NEW, read, hashfile, file_write
from run_strategy_008 import RUNS, gate, receipt
from audit_strategy_008 import audit
from contact_strategy_008 import contacts
from edi_metrics import DT
import controller_results_007 as metrics
import evaluate_controller_007 as checks

CACHE=OUT/'extracted'
ORIG={v:k for k,v in MAP.items()}
ALL=tuple(MAP.values())+NEW
def source(a,s):
    if a=='A0':return checks.cached(s)
    return ((OLD/'runs') if a in ORIG else RUNS)/f'{ORIG.get(a,a)}_{s}.npz'

def context(x,v,lane,k,i,other,anchor):
    # Snapshot only. Nearest centers in the discrete lanes, not a new safety test.
    at=x[k]; vel=v[k]; here=lane[k,i]
    pos=float(at[i])
    sep=(at-pos+7500)%15000-7500
    out=dict(k=k,x=pos,v=float(vel[i]),lane=int(here),dist=float((anchor-pos)%15000),
             density_200m=float((np.abs(sep)<=100).sum()/.6))
    for label,li in [('own',here),('adj',other)]:
        if li is None:continue
        on=lane[k]==li
        out[label+'_lane']=int(li)
        for side,sign in [('front',1),('rear',-1)]:
            gap=(sign*(at-pos))%15000
            gap[~on]=np.inf
            gap[i]=np.inf
            j=int(np.argmin(gap))
            if np.isfinite(gap[j]):
                prefix=label+'_'+side
                out[prefix+'_id']=j
                out[prefix+'_net']=float(gap[j]-5)
                out[prefix+'_v']=float(vel[j])
                out[prefix+'_closing']=float(sign*(vel[i]-vel[j]))
    return out

def extract(a,s):
    path=source(a,s)
    tag=path.stem
    folder=path.parent
    old=a in ORIG
    if old:
        r=read(folder/f'{tag}_run.json')
        assert r['saved']=={n:hashfile(folder/n) for n in r['saved']}
        check={}
    else:
        check=audit(a,s)
        r=receipt(a,s,False)
        metrics.RUNS=RUNS
        metrics.rr=lambda arm,seed:r
        vals,ev,_=metrics.risk(path,a,s)
        assert abs(vals['edi']-r['edi_far'])<.000051
        vals.update(contact=r['contact'],n_lc_events=r['n_lc_events'],archived=False,
                    max_drac_frame_error=check['max_drac_frame_error'],n_check_frames=check['n_check_frames'])
        pd.DataFrame([vals]).to_csv(CACHE/f'{a}_{s}_metrics.csv',index=False)
        pd.DataFrame(ev,columns=['arm','seed','car','first_frame','last_frame','n_high','duration_s',
            'peak_drac','edi','left','right']).to_csv(CACHE/f'{a}_{s}_episodes.csv',index=False)
    with np.load(path) as z:
        lane=z['lane']
        if old:x,v=z['x'].astype(float),z['v'].astype(float)
    decision={}
    if not old:
        with np.load(folder/f'{tag}_decisions.npz') as z:
            x,v=z['x64'],z['v64']
            ix=z['ordered']
            decision={int(i):(g,int(j)) for i,g,j in zip(z['vid'][ix],z['gain'][ix],z['best_lane'][ix])}
        with np.load(path) as z:
            assert np.array_equal(x.astype('f4'),z['x']) and np.array_equal(v.astype('f4'),z['v'])
    anchor=float(x[400,0])
    with np.load(folder/f'{tag}_detail.npz') as detail:
        frame,who,hdm,exe,msg=[detail[k] for k in ('request_frame','request_vid','a_hdm','a_exec','a_msg')]
    act=read(folder/f'{tag}_actions.json')
    orders={e['vid']:e for e in act['requests']}
    done={e['veh_id']:e for e in act['completed_or_started']}
    cancelled={e['vid']:e for e in r.get('cancelled',[])}
    persons=[];states=[]
    for row in act['received']:
        i=row['vid']
        def add(stage,k,target=None):
            states.append(dict(arm=a,seed=s,vid=i,stage=stage,**context(x,v,lane,k,i,target,anchor)))
        add('rx',400,1)
        q=who==i
        fired=q & (exe<hdm-1.e-12)
        info=dict(arm=a,seed=s,**row,assigned=bool(q.any()),applied=bool(fired.any()),
                requested_s=float(q.sum()*DT),applied_s=float(fired.sum()*DT),
                impulse=float((hdm[fired]-exe[fired]).sum()*DT),
                requested_peak=float(msg[q].min()) if q.any() else None,
                actual_peak=float(exe[fired].min()) if fired.any() else None,
                issued=i in orders,started=i in done,revoked=i in cancelled,pending=i in r['lc_pending'],
                off_target=False)
        if fired.any():
            add('brake',int(frame[fired][0])-1,1)
            info.update(first_brake=float(frame[fired][0]*DT),last_brake=float(frame[fired][-1]*DT))
        if i in orders:
            o=orders[i]
            k=round(o['t']/DT)-1
            D=(x[399,0]-3.18*(o['t']-20)-x[k,i])%15000
            assert abs(D-o['D'])<.003 and abs(o['eta']-D/(v[k,i]+3.18))<.003,(a,s,i,D,o)
            gain,best=decision.get(i,(None,None))
            add('order',k,best if best is not None else 1)
            info.update(order_s=o['t'],order_eta=o['eta'],order_D=o['D'],gain=gain,best=best)
        if i in cancelled:
            add('cancel',cancelled[i]['frame'],1)
            info.update(cancel_s=cancelled[i]['time'])
        if i in done:
            e=done[i];k=round(e['t_start']/DT)
            assert abs(x[k,i]-e['x_start'])<.003
            add('start',k,e['to_lane'])
            pos=(anchor-e['x_start'])%15000
            tail=(x[399,0]-3.18*(e['t_start']-20)-x[k,i])%15000
            info.update(start_s=e['t_start'],wait_s=e['t_start']-o['t'],from_lane=e['from_lane'],
                        to_lane=e['to_lane'],dist=pos,in_zone=400<pos<=1500,start_eta=tail/(v[k,i]+3.18),
                        off_target=e['from_lane']!=0 or e['to_lane']!=1,
                        finished=e['t_end'] is not None)
        persons.append(info)
    p=pd.DataFrame(persons)
    assert abs(p.impulse.sum()-act['observation']['impulse_mps'])<1e-7
    assert p.started.sum()==r['n_msg_lc'] and p.issued.sum()==(p.started.sum()+p.revoked.sum()+p.pending.sum())
    assert len(states)==len(p)+p.started.sum()+p.issued.sum()+p.revoked.sum()+p.applied.sum()
    assert old or check['wrong_lane']==p.off_target.sum()
    p.to_csv(CACHE/f'{a}_{s}_people.csv',index=False)
    pd.DataFrame(states).to_csv(CACHE/f'{a}_{s}_states.csv',index=False)
    stat=dict(arm=a,seed=s,receivers=len(p),natural=r['n_lc_events']-len(done),
              applied=int(p.applied.sum()),dose=float(p.impulse.sum()),seconds=float(p.applied_s.sum()),
              issued=len(orders),started=len(done),cancel=len(cancelled),pending=len(r['lc_pending']),
              wrong=int(p.off_target.sum()),early=sum(o['eta']>20 for o in orders.values()),
              contact=r['contact'],source=str(path),receipt=hashfile(folder/f'{tag}_run.json'))
    if done:
        stat.update(median_order=float(p.order_s.median()),median_eta=float(p.order_eta.median()),
                    median_start=float(p.start_s.median()),median_wait=float(p.wait_s.median()),
                    median_dist=float(p.dist.median()),zone_starts=int(p.in_zone.sum()),
                    first_min=int((p.start_s<=80).sum()))
    file_write(CACHE/f'{a}_{s}_ok.json',dict(stat=stat,audit=check,script=hashfile(Path(__file__))))
    return stat

def main():
    args=argparse.ArgumentParser()
    args.add_argument('--watch',action='store_true')
    args.add_argument('--seed',type=int)
    opt=args.parse_args()
    CACHE.mkdir(exist_ok=True)
    gate('pilot');gate('contact')
    ss=[opt.seed] if opt.seed else SEEDS
    pending=[(a,s) for s in ss for a in ALL[1:]]
    last=0
    while pending:
        progress=False
        for a,s in pending.copy():
            p=CACHE/f'{a}_{s}_ok.json'
            if p.exists() and read(p)['script']==hashfile(Path(__file__)):
                pending.remove((a,s));continue
            if not source(a,s).with_name(f'{ORIG.get(a,a)}_{s}_run.json').is_file(): continue
            print('extract',a,s,flush=True)
            extract(a,s)
            pending.remove((a,s))
            progress=True
        if not opt.watch:break
        if not progress and pending:
            last+=1
            assert last<1200,'No progress'
            time.sleep(5)
    assert not pending,pending

if __name__=='__main__':main()
