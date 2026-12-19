"""Precompute the minimum replay contrasts from orders and pre-action states."""

from pathlib import Path
import numpy as np
import pandas as pd

from eta_attribution_009 import ACCEPTED, ANCHOR, ARMS, OUT, SEEDS, sidecar, signed_distance
from run_controller_007 import DT, cached, file_write, hashfile, read
from risk_crosscheck_003 import event_frames

CLOCK_SHIFT = 3.
SPACE_NEAR = (100.,380.)
SPACE_IN = (480.,1450.)
TIME_BANDS = (400.,750.,1100.,1500.)
MATCH_SCALE = dict(v=2.,own_front_net=15.,own_front_closing=2.,
                   adj_front_net=25.,adj_rear_net=25.,adj_rear_closing=2.)


def feasible_snapshot(x,v,lane,active,k,i):
    target = lane[k].copy()
    for who,b,_ in active[k]:
        target[who]=b
    if lane[k,i]!=0 or any(who==i for who,_,_ in active[k]):
        return None
    dy = signed_distance(x[k],x[k,i])
    rel = dy[target==1]
    close = v[k,target==1]-v[k,i]
    if not (np.abs(rel)>=27.).all() or np.any((rel<0) & (close>0) & ((-rel)<8.5*close)):
        return None
    from extract_strategy_008 import context
    return context(x,v,lane,k,i,1,x[ANCHOR,0]) | dict(vid=int(i),time=k*DT,separation_margin=float(np.abs(rel).min()))


def distance_error(a,b):
    return sum((abs(a[k]-b[k])/v)**2 for k,v in MATCH_SCALE.items())


def select_single_action(seed, receivers):
    """All runs follow the untreated trajectory up to the one approved action."""
    baseline = cached(seed)
    with np.load(baseline) as z:
        x,v,lane=[z[k] for k in ("x","v","lane")]
    event_path=sidecar(baseline,"_events.json")
    active=event_frames(read(event_path),lane)
    timing, spatial = [], []
    eligible_t=range(round(22./DT),round(50./DT)+1,round(.5/DT))
    for k in eligible_t:
        late=k+round(CLOCK_SHIFT/DT)
        inside,other=[],[]
        for i in receivers:
            # One second of valid source-lane occupancy while the request is pending.
            if np.any(lane[k-20:k+1,i]!=0):continue
            d=float(signed_distance(x[ANCHOR,0],x[k,i]))
            d_late=float(signed_distance(x[ANCHOR,0],x[late,i]))
            is_timing=abs(d-d_late)<=85 and any(lo<d_late<=hi and lo<d<=hi
                for lo,hi in zip(TIME_BANDS[:-1],TIME_BANDS[1:]))
            if SPACE_IN[0]<d<=SPACE_IN[1] or is_timing:
                a=feasible_snapshot(x,v,lane,active,k,i)
                if a is None:continue
                if SPACE_IN[0]<d<=SPACE_IN[1]:inside.append(a)
                if is_timing and np.all(lane[late-20:late+1,i]==0):
                    b=feasible_snapshot(x,v,lane,active,late,i)
                    if b is not None:timing.append((k,abs(d-d_late),a["vid"],a,b))
            if SPACE_NEAR[0]<d<=SPACE_NEAR[1]:
                if (a:=feasible_snapshot(x,v,lane,active,k,i)) is not None:other.append(a)
        for a in inside:
            for c in other:
                if not all(abs(a[name]-c[name])<=scale for name,scale in MATCH_SCALE.items()):
                    continue
                if a["dist"]-c["dist"]<200.:continue
                score=distance_error(a,c)
                spatial.append((score,k,a["vid"],c["vid"],a,c))
    result=dict(archive=hashfile(baseline),events=hashfile(event_path),timing_candidates=len(timing),
        space_candidates=len(spatial))
    if timing:
        _,_,_,a,b = min(timing,key=lambda q:q[:3])
        result.update(Early=a,Late=b)
    if spatial:
        score,_,_,_,a,c = min(spatial,key=lambda q:q[:4])
        result.update(balance=score,Inside=a,Near=c)
    return result


def count_sample(orders, n, rx_distances, seed):
    """Proportional order quotas in clock and reception-distance strata."""
    rng=np.random.default_rng(np.random.SeedSequence([8009,seed,1]))
    bins={}
    for row in orders:
        key=(int((row["t"]-20)//10),int(rx_distances[row["vid"]]//400))
        bins.setdefault(key,[]).append(row["vid"])
    keys=sorted(bins)
    x=np.array([len(bins[key])*n/len(orders) for key in keys])
    quotas=np.floor(x).astype(int)
    remainder=int(n-quotas.sum())
    ranking=np.lexsort((rng.random(len(x)),-(x-quotas)))
    quotas[ranking[:remainder]]+=1
    drawn=[]
    for key,quota in zip(keys,quotas):
        drawn.extend(int(i) for i in rng.choice(bins[key],size=quota,replace=False))
    assert len(set(drawn))==n
    return sorted(drawn), [{ "time_10s":k[0],"rx_400m":k[1],"eligible":len(bins[k]),"quota":int(q)}
        for k,q in zip(keys,quotas)]


def main():
    gate=read(OUT/"offline.json")
    assert gate["passed"] and gate["runs"]==80 and gate["source"]==hashfile(ACCEPTED/"final_checks.json")
    index=pd.read_csv(ACCEPTED/"index.csv").set_index(["arm","seed"])
    people=pd.read_csv(ACCEPTED/"people.csv")
    states=pd.read_csv(ACCEPTED/"states.csv")
    plans={}
    for seed in SEEDS:
        donor={}
        for arm in ARMS:
            p=Path(index.loc[(arm,seed),"path"])
            a=sidecar(p,"_actions.json")
            r=Path(index.loc[(arm,seed),"receipt"])
            assert hashfile(a)==gate["inputs"][str(a)] and hashfile(r)==gate["inputs"][str(r)]
            donor[arm]=dict(path=str(p),actions=str(a),receipt=str(r))
        eta,open_=(read(Path(donor[v]["actions"])) for v in ("L2","L3"))
        rx = [e["vid"] for e in open_["received"]]
        assert rx==[e["vid"] for e in eta["received"]]
        ds=states[(states.arm=="L3")&(states.seed==seed)&(states.stage=="rx")].set_index("vid").dist
        assert sorted(rx)==sorted(ds.index)
        selected, quotas=count_sample(open_["requests"],len(eta["requests"]),ds,seed)
        rng=np.random.default_rng(np.random.SeedSequence([8009,seed,2]))
        adopt=sorted(int(i) for i in rng.choice(rx,size=len(rx)//2,replace=False))
        # Direct common launch support for the realized L2/L3 actions.
        p=people[(people.seed==seed)&people.arm.isin(("L2","L3"))].set_index(["arm","vid"])
        x,y=p.loc["L2"],p.loc["L3"]
        both=x.started & y.started
        delta=(x.start_s-y.start_s).abs()
        dx=(signed_distance(x.dist,y.dist)).abs()
        same_band=((x.dist>400)&(x.dist<=1500))==((y.dist>400)&(y.dist<=1500))
        support=dict(common=int(both.sum()),both_zone=int((both&(x.in_zone==True)&(y.in_zone==True)).sum()),
            delayed3_within85m=int((both&(delta>=3)&(dx<=85)&same_band).sum()),
            inout_swaps=int((both&~same_band).sum()))
        plans[str(seed)]=dict(donors=donor,quantity=selected,quantity_strata=quotas,adopt=adopt,
            receivers=rx,micro=select_single_action(seed,rx),native_support=support)
        mic=plans[str(seed)]["micro"]
        print(seed,len(rx),len(selected),mic["timing_candidates"],mic["space_candidates"],support,flush=True)
    file_write(OUT/"replay_design.json",dict(offline=hashfile(OUT/"offline.json"),script=hashfile(Path(__file__)),
        clock_shift=CLOCK_SHIFT, match_scale=MATCH_SCALE, local_zone=SPACE_IN, near_zone=SPACE_NEAR,
        payload_offset=600., planned=plans))


if __name__=="__main__":
    main()
