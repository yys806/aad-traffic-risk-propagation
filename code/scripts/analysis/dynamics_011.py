"""Offline Y5.4.2 analysis of previously accepted HDM trajectories."""
import argparse
from itertools import permutations
from pathlib import Path

import numpy as np
import pandas as pd

from edi_metrics import DRAC_TH, edi_excess
from propagation_010 import (
    ARMS, DT, EDGES, K, LABELS, LAST, N, PERIOD, REPLAY, near, read, require, signed,
    side, tick, watch_input,
)
from risk_crosscheck_003 import CAR, event_frames, h, half_ulp, risks, sha
from run_controller_007 import cached, file_write

ROOT = REPLAY / "0.1.1"
PRIOR = REPLAY / "0.1.0"
PHASE = np.array([20, 80, 140, 200, 320])
GAP = np.array([0, 2, 4, 6, 8, 10, 12, 15, 20, 25, 30, 40, 60, 100, 200])
CLOSE = np.array([-np.inf, 0, 2, 4, 6, 8, 10, 12, 14, 16, 20])
TAIL = (8, 12, 16)
DX = 50.
SPACE = np.arange(-500., 4550., DX)
CUTS = (8., 10., 12.)
COLS = ("exposure", "edi", "high", "uncapped", "saturated", "tet_1", "tit_1",
        "tet_1.5", "tit_1.5", "tet_2", "tit_2")


def read_verified(p, ledger, inputs):
    value = watch_input(inputs, p)
    require(ledger.get(str(p)) == value, (str(p), "0.1.0 input hash"))
    return p


def load(case, arm, seed, ledger, inputs, ref):
    p = cached(seed, arm) if case == "main" else REPLAY / "0.0.6" / case / f"{arm}_{seed}.npz"
    ep, lp = (read_verified(side(p, s), ledger, inputs) for s in ("_events.json", "_v2log.json"))
    events, logs = read(ep), read(lp)
    with np.load(read_verified(p, ledger, inputs), allow_pickle=False) as z:
        x, v, lane, dr = (z[key] for key in ("x", "v", "lane", "drac"))
    require(x.shape == v.shape == lane.shape == dr.shape == (LAST+1, N), p)
    require(np.isfinite(x).all() and np.isfinite(v).all() and (v >= 0).all(), p)
    anchor = float(x[K, 0])
    dist = signed(anchor, x)
    mask = (dist > EDGES[0]) & (dist <= EDGES[-1])
    mask[:K+1] = False
    mask[:,0] = False
    f, i = np.nonzero(mask)
    d = dr[f,i].astype(float)
    if case == "main":
        path = REPLAY / "0.0.3" / "frames" / p.name
        with np.load(read_verified(path, ledger, inputs), allow_pickle=False) as z:
            for key, actual in (("frame", f), ("car", i), ("d", d)):
                require(np.array_equal(z[key], actual), (p, key))
            g, c, j, t = (z[key] for key in ("g", "dv", "leader", "t"))
    else:
        receipt = read(read_verified(side(p, "_run.json"), ledger, inputs))
        config = receipt["config"]
        require(config["n_a"] == 1 and config["tau_counts"] == {"0.9": N}
                and not config["origin_exit"] and receipt["n_lc_events"] == len(events), p)
        with np.load(read_verified(side(p, "_detail.npz"), ledger, inputs), allow_pickle=False) as z:
            near(z["tau"], .9)
            t, j = (z[k][f,i] for k in ("ttc", "risk_leader"))
        require(((j >= 0) & (j < N) & (j != i)).all(), p)
        g = (x[f,j].astype(float)-x[f,i].astype(float)) % PERIOD - CAR
        c = v[f,i].astype(float)-v[f,j].astype(float)
    require((g > 0).all() and (j >= 0).all() and (j != i).all(), (p, "valid geometry"))
    gx = (x[f,j].astype(float)-x[f,i].astype(float)) % PERIOD - CAR
    cx = v[f,i].astype(float)-v[f,j].astype(float)
    require(np.array_equal(g, gx) and np.array_equal(c, cx), (p, "independent pair geometry"))
    ge = half_ulp(x[f,j])+half_ulp(x[f,i])
    ce = half_ulp(v[f,j])+half_ulp(v[f,i])
    lo, _ = risks(g+ge, c-ce)
    hi, _ = risks(g-ge, c+ce)
    require(((d >= lo-half_ulp(d)-1e-10) & (d <= hi+half_ulp(d)+1e-10)).all(),
            (p, "DRAC outside stored leader's quantization envelope"))
    e = edi_excess(d)
    weights = [np.ones(len(f)), e, d > DRAC_TH, np.maximum(d-DRAC_TH,0), d >= 9.]
    weights.extend(w for q in (1,1.5,2) for w in (t<q,np.maximum(q-t,0)))
    labs = np.searchsorted(EDGES[1:], dist[f,i], side="left")
    phase = np.searchsorted(np.rint(PHASE[1:]/DT).astype(int), f, side="left")
    ll = lane[f,i].astype(int)
    block = (phase*3+ll)*3+labs
    cube = np.array([np.bincount(block, weights=w, minlength=36) for w in weights]).T*DT
    arm_suffix = "a" if arm == "A0" else "v"
    near(cube.sum(axis=0), [ref[f"{k}_{arm_suffix}"] for k in COLS], 1e-7)
    return dict(x=x,v=v,lane=lane,dr=dr,events=events,logs=logs,p=p,f=f,i=i,j=j,
                g=g,c=c,d=d,e=e,t=t,block=block,cube=cube,mask=mask,dist=dist,anchor=anchor,
                frames=event_frames(events,lane),case=case,arm=arm,seed=seed,contact=int(ref[f"contact_{arm_suffix}"]))


def metrics(cube):
    expo, edi, high = [float(x) for x in cube[:3]]
    return dict(zip(COLS, map(float,cube))) | dict(edi_rate=edi/expo if expo else np.nan,
           high_rate=high/expo if expo else np.nan, excess_mean=edi/high if high else np.nan)


def two_factor(x, y):
    return (y[0]-x[0])*(x[1]+y[1])/2, (x[0]+y[0])*(y[1]-x[1])/2


def decompose(a, b):
    ra, rb = (metrics(x) for x in (a,b))
    xa, xb = ([r[k] for k in ("exposure","high_rate","excess_mean")] for r in (ra,rb))
    if np.isfinite(xa).all() and np.isfinite(xb).all():
        contrib = np.zeros(3)
        for order in permutations(range(3)):
            current = xa.copy()
            for j in order:
                start = np.prod(current)
                current[j] = xb[j]
                contrib[j] += (np.prod(current)-start)/6
        near(contrib.sum(), rb["edi"]-ra["edi"],1e-8)
    else:
        contrib = [np.nan]*3
    two = two_factor([ra["exposure"],ra["edi_rate"]],[rb["exposure"],rb["edi_rate"]])
    if np.isfinite(two).all():
        near(sum(two), rb["edi"]-ra["edi"],1e-8)
    return dict(exposure_term=contrib[0], exceedance_term=contrib[1], intensity_term=contrib[2],
                two_exposure_term=two[0], two_rate_term=two[1])


def cell_tables(z):
    def summarize(key, n, outcomes):
        i = np.bincount(key,minlength=n)
        return np.stack([i, *(np.bincount(key,weights=w,minlength=n) for w in outcomes)],axis=1)
    g = np.searchsorted(GAP,z["g"],side="right")-1
    c = np.searchsorted(CLOSE,z["c"],side="right")-1
    block = z["block"]
    w = [z["d"]>DRAC_TH,z["e"]]
    by_gap = summarize(block*len(GAP)+g,36*len(GAP),
                       [*(z["c"] > q for q in TAIL),np.maximum(z["c"],0),*w])
    by_close = summarize(block*len(CLOSE)+c,36*len(CLOSE),
                         [z["g"] < 5,z["g"] < 10,z["g"],*w])
    joint = summarize((block*len(GAP)+g)*len(CLOSE)+c,36*len(GAP)*len(CLOSE),w)
    near(joint[:,[0,2,1]].sum(axis=0)*DT,z["cube"].sum(axis=0)[:3],1e-7)
    return by_gap,by_close,joint


def membership(a,b):
    ia,ib = [z["f"]*N+z["i"] for z in (a,b)]
    _, u,v = np.intersect1d(ia,ib,assume_unique=True,return_indices=True)
    def summary(label,x,y):
        ex,ey = a["e"][x].sum()*DT,b["e"][y].sum()*DT
        oa,ob = a["e"].sum()*DT-ex,b["e"].sum()*DT-ey
        near(ey-ex+ob-oa,b["cube"][:,1].sum()-a["cube"][:,1].sum(),1e-8)
        return dict(rule=label,common_frames=len(x),frac_a=len(x)/len(ia),frac_v=len(y)/len(ib),
                    edi_common_a=ex,edi_common_v=ey,edi_common_diff=ey-ex,
                    edi_outside_a=oa,edi_outside_v=ob,edi_outside_diff=ob-oa)
    equal = a["block"][u]==b["block"][v]
    same = equal & (a["j"][u]==b["j"][v])
    return [summary("same_frame_car",u,v),
            summary("same_frame_car_lane_segment",u[equal],v[equal]),
            summary("same_frame_car_lane_segment_leader",u[same],v[same])]


def macro(z):
    """Right-end quadrature of within-cell residence and longitudinal travel."""
    # Episode tracking uses a wider range than the risk region, including the source.
    # Primary lanes agree with the accepted accounting. Center lanes are a sensitivity.
    df = z["dist"][K+1:]
    t,i = np.nonzero((df > SPACE[0]) & (df <= SPACE[-1]))
    k = t+K+1
    extent = len(SPACE)-1
    bin_t = t//round(1/DT)
    bin_d = np.searchsorted(SPACE[1:],df[t,i],side="left")
    raw = z["lane"][k,i].astype(int)
    l2 = z["lane"].copy()
    for e in z["events"]:
        k0 = tick(e["t_start"])
        span = round(h.MobilParams().T_lc/DT)
        l2[k0+span//2:min(k0+span,LAST+1),e["veh_id"]] = e["to_lane"]
    mid = l2[k,i].astype(int)
    speed = .5*(z["v"][k,i].astype(float)+z["v"][k-1,i].astype(float))
    # Fixed source speed is imposed at step start. Use its realized displacement.
    src = i==0
    speed[src] = (z["x"][k[src],0].astype(float)-z["x"][k[src]-1,0].astype(float))/DT
    nc = (LAST-K)//round(1/DT)
    shape = (nc,3,extent)
    series = {}
    for label, ll in (("primary",raw),("center",mid)):
        idx = (bin_t*3+ll)*extent+bin_d
        occ = np.bincount(idx,minlength=np.prod(shape)).reshape(shape)*DT
        travel = np.bincount(idx,weights=speed*DT,minlength=np.prod(shape)).reshape(shape)
        series[label]=(occ,travel)
    near(series["primary"][0].sum(axis=1),series["center"][0].sum(axis=1))
    # A separate bincount of the accepted risk rows closes the area even when the source
    # or traffic beyond the analysis boundary is included for topological tracking.
    f,i = z["f"],z["i"]
    t = (f-K-1)//round(1/DT)
    b = np.searchsorted(SPACE[1:],z["dist"][f,i],side="left")
    require(np.isin(EDGES,SPACE).all(), "risk band must nest in macro grid")
    key = (t*3+z["lane"][f,i])*extent+b
    ed = np.bincount(key,weights=z["e"],minlength=np.prod(shape)).reshape(shape)*DT
    ex = np.bincount(key,minlength=np.prod(shape)).reshape(shape)*DT
    near(ed.sum(),z["cube"][:,1].sum(),1e-8)
    band = (SPACE[:-1]>=EDGES[0]) & (SPACE[1:]<=EDGES[-1])
    near(series["primary"][0][:,:,band],ex[:,:,band])
    near(ex.sum(),z["cube"][:,0].sum(),1e-8)
    return series,ex,ed


def intervals(mask):
    steps = np.diff(np.r_[False,mask,False].astype(int))
    return list(zip(np.flatnonzero(steps==1),np.flatnonzero(steps==-1)))


def queue(z, occ, travel, limit, width=DX):
    """Track slow source-lane components in time. Unlinked slow cells do not seed queues."""
    lane0 = int(z["lane"][K,0])
    count, movement = occ[:,lane0],travel[:,lane0]
    speed = np.divide(movement,count,where=count>0,out=np.full_like(count,np.nan))
    slow = (count >= .5 * width / DX) & (speed < limit)
    qualified = np.zeros_like(slow)
    qualified[1:-1] = slow[:-2]&slow[1:-1]&slow[2:]
    s = np.arange(K+round(.5/DT),LAST,round(1/DT))
    src_x,src_v = z["dist"][s,0],z["v"][s,0]
    ed = SPACE[0] + np.arange(occ.shape[2]+1)*width
    records, old = [], []
    for k, band in enumerate(qualified):
        linked = []
        for l,r in intervals(band):
            seed = src_v[k] < limit and ed[l]-width <= src_x[k] <= ed[r]+width
            continuation = any(l <= right and left <= r for left,right in old)
            if seed or continuation:
                linked.append((l,r))
        old = linked
        valid = bool(linked)
        tail = max((r for _,r in linked),default=0)
        records.append((float(ed[tail]) if valid else np.nan, len(linked),
                        len(intervals(band))-len(linked), valid and tail==len(ed)-1))
    return np.array(records,dtype=float)


def lead_index(z,k):
    raw = z["lane"][k]
    x,v = (z[a][k].astype(float) for a in ("x","v"))
    active = np.zeros(N,bool)
    y = np.zeros(N)
    target = np.full(N,-1,dtype=int)
    for j,b,pos in z["frames"][k]:
        active[j], target[j], y[j] = True,b,pos
    extra = h._collect_intrusion_extras(y,active,raw,target,3,h.LANE_WIDTH,h.VEH_WIDTH)
    idx = h.build_lane_index(x,raw,n_lanes=3,effective_extra=extra,period=PERIOD,_no_fast=True)
    # The step-initial index is built before new decisions. A new lane-change decision
    # activates both acceleration candidates immediately, with the initial occupancy.
    begun = z["starts"].get(k,())
    active = active.copy()
    for j,b in begun:
        active[j],target[j] = True,b
    return idx,active,target,x,v


def prepare_micro(z):
    starts = {}
    for e in z["events"]:
        i,k = int(e["veh_id"]),tick(e["t_start"])
        starts.setdefault(k,[]).append((i,int(e["to_lane"])))
    z["starts"] = starts


def geometry(x,i,j):
    return (x[j]-x[i])%PERIOD-CAR if j is not None else np.nan


def trace(z,k0,car,tag,focus=None, seconds=8):
    """Trace actual candidate IDs, with two upstream followers and two leaders."""
    lo=max(K,k0-round(seconds/DT))
    hi=min(LAST,k0+round(2/DT))
    lookup = np.full((LAST+1,N),-1,dtype=np.int16)
    lookup[z["f"],z["i"]]=z["j"]
    rows, max_error, checks = [],0.,0
    delays = 20 if z["case"]=="main" else 18
    for k in range(lo,hi+1):
        idx, active, target, x, v = lead_index(z,k)
        p = idx.get_leader(car)
        n = idx.get_follower(car)
        p2 = idx.get_leader(p) if p is not None else None
        n2 = idx.get_follower(n) if n is not None else None
        for role,j in (("focus",car),("ahead1",p),("ahead2",p2),("behind1",n),
                       ("behind2",n2),("fixed_target",focus)):
            if j is None:
                continue
            a = idx.get_leader(j)
            b = idx.get_leader(j,lane_id=target[j]) if active[j] else None
            g = geometry(x,j,a)
            if a is not None and k<LAST and j!=0 and a!=0 and g>0:
                nx = z["x"][k+1].astype(float)
                nv = z["v"][k+1].astype(float)
                err = abs(geometry(nx,j,a)-g+.5*DT*((v[j]-v[a])+(nv[j]-nv[a])))
                tol = sum(half_ulp(np.array([x[a],x[j],nx[a],nx[j]])))+1e-6
                require(err<=tol, (z["p"], k,j,a,err,tol))
                max_error,checks=max(max_error,err),checks+1
            delay_k = max(0,k-delays)
            xd,vd = (z[a0][delay_k].astype(float) for a0 in ("x","v"))
            r = lookup[k,j]
            rows.append(dict(case=z["case"],arm=z["arm"],seed=z["seed"],tag=tag,
                anchor=k0*DT,t=k*DT,frame=k,role=role,veh=j,lane=int(z["lane"][k,j]),
                distance=z["dist"][k,j],speed=v[j],
                observed_acc=(z["v"][k+1,j].item()-v[j])/DT if k<LAST else np.nan,
                active_for_acc=bool(active[j]),target_lane=int(target[j]),origin_candidate=a,
                target_candidate=b,gap_origin=g,closing_origin=v[j]-v[a] if a is not None else np.nan,
                gap_target=geometry(x,j,b), closing_target=v[j]-v[b] if b is not None else np.nan,
                historical_frame=delay_k,delayed_gap_origin=geometry(xd,j,a),
                delayed_closing_origin=vd[j]-vd[a] if a is not None else np.nan,
                delayed_gap_target=geometry(xd,j,b),
                delayed_closing_target=vd[j]-vd[b] if b is not None else np.nan,
                risk_leader=r if r>=0 else None,drac=z["dr"][k,j],
                risk_gap=geometry(x,j,r) if r>=0 else np.nan,
                risk_closing=v[j]-v[r] if r>=0 else np.nan))
    return rows,max_error,checks


def first_pair(a,b,t):
    k=tick(t)
    e1,e2 = (np.where(z["mask"][k],edi_excess(z["dr"][k]),0.) for z in (a,b))
    delta=e2-e1
    c=int(np.argmax(np.abs(delta)))
    require(abs(delta.sum())>1e-12 and delta[c]!=0,(k,c))
    parent=b if delta[c]>0 else a
    j=int(parent["j"][np.searchsorted(parent["f"]*N+parent["i"],k*N+c)])
    return k,c,j,float(delta[c])


def control(a,b,k,car):
    # An illustrative contemporaneous non-exceedance control. Identity is fixed across
    # arms, and the distance/pre-state score contains no post-anchor values.
    pre=k-round(2/DT)
    options=[]
    for z in (a,b):
        q=z["mask"][k] & (z["dr"][k]<=DRAC_TH) & (z["lane"][k]==z["lane"][k,car])
        options.append(q)
    ids=np.flatnonzero(options[0]&options[1])
    ids=ids[ids!=car]
    if not len(ids):
        return None
    score=np.zeros(len(ids))
    for z in (a,b):
        score+=abs(z["v"][pre,ids]-z["v"][pre,car])/3
        score+=abs(z["dist"][pre,ids]-z["dist"][pre,car])/100
    return int(ids[np.argmin(score)])


def anchor_history(a,b,k,car,j,tag):
    for z in (a,b):
        if j is None:
            continue
        lo=max(K,k-round(8/DT))
        speed=z["v"][lo:k+1].astype(float)
        x=z["x"][lo:k+1].astype(float)
        g0,g1=(geometry(x0,car,j) for x0 in (x[0],x[-1]))
        delta=speed[:,car]-speed[:,j]
        area=float(np.trapezoid(delta,dx=DT))
        err=abs(g0-g1-area)
        if car!=0 and j!=0:
            bound=float(sum(half_ulp(x[[0,-1]][:,[car,j]].ravel())))+1e-5
            require(err<bound,(z["p"],tag,err,bound))
        yield dict(case=z["case"],arm=z["arm"],seed=z["seed"],tag=tag,frame=k,veh=car,
                   fixed_target=j,t0=lo*DT,t=k*DT,gap0=g0,gap1=g1,closing0=delta[0],
                   closing1=delta[-1],dv_follower=speed[-1,car]-speed[0,car],
                   dv_target=speed[-1,j]-speed[0,j],closure_integral=area,error=err)


def save_frames(out,name,rows):
    pd.DataFrame(rows).to_csv(out/f"{name}.csv",index=False)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=("pilot","batch"))
    parser.add_argument("--out",type=Path,default=ROOT)
    args=parser.parse_args()
    root=args.out
    out=root/args.stage
    out.mkdir(parents=True,exist_ok=True)
    source=sha(Path(__file__))
    inputs={}
    if args.stage=="batch":
        p=root/"pilot"/"receipt.json"
        pilot=read(p)
        require(pilot["passed"] and pilot["script"]==source and pilot["arms"]==4,"pilot gate")
        for path,digest in pilot["inputs"].items():
            require(watch_input(inputs,Path(path))==digest,(path,"pilot drift"))
        for path,digest in pilot["outputs"].items():
            require(watch_input(inputs,p.parent/path)==digest,(path,"pilot product drift"))
    ledger=read(PRIOR/"batch.json")["input_sha256"]
    prior=read(PRIOR/"results.json")
    for fname in ("batch.json","results.json","batch_totals.csv","batch_clocks.csv","s240_first_edi_pairs.csv"):
        watch_input(inputs,PRIOR/fname)
    require(read(PRIOR/"batch.json")["passed"] and prior["verified"]
            and inputs[str(PRIOR/"batch.json")]==prior["batch_sha"],"0.1.0 receipts")
    totals=pd.read_csv(PRIOR/"batch_totals.csv").set_index(["case","seed"])
    clocks=pd.read_csv(PRIOR/"batch_clocks.csv").set_index(["case","seed"])
    seeds=[240] if args.stage=="pilot" else list(range(240,260))
    meta,rep,mem,table,atrace,afixed,macrogrid,grid_id,queueout,cells=[],[],[],[],[],[],[],[],[],[]
    max_err,nchecks=0.,0
    for seed in seeds:
        for case in LABELS:
            ref=totals.loc[case,seed]
            a,b=(load(case,arm,seed,ledger,inputs,ref) for arm in ARMS)
            require(all(np.array_equal(a[x][:K+1],b[x][:K+1]) for x in ("x","v","lane")),
                    (case,seed,"pre-event pair"))
            common=dict(case=case,seed=seed)
            mem.extend(common|r for r in membership(a,b))
            for block in (-1,*range(36)):
                l,r=(z["cube"].sum(axis=0) if block==-1 else z["cube"][block] for z in (a,b))
                ra,rb=metrics(l),metrics(r)
                meta.append(common|dict(block=block,contact_a=a["contact"],contact_v=b["contact"],
                    **{f"{k}_{s}":v for s,meas in (("a",ra),("v",rb)) for k,v in meas.items()},
                    **{f"{k}_diff":rb[k]-ra[k] for k in ra})|decompose(l,r))
            k,i,j,d=first_pair(a,b,clocks.loc[(case,seed),"first_edi_any_s"])
            q=control(a,b,k,i)
            tags=[(k,i,j,"first_edi")]
            if q is not None:
                tags.append((k,q,None,"non_exceedance"))
            if seed==240 and case=="delay09":
                tags.append((tick(42.45),313,314,"main_clock_same_pair"))
            if seed==240 and case=="main":
                require((k,i,j)==(tick(42.45),313,314),"s240 independent anchor")
            rep.append(common|dict(k=k,t=k*DT,veh=i,fixed_target=j,control=q,drac_excess_delta=d))
            for z in (a,b):
                prepare_micro(z)
                cells.append(cell_tables(z))
                grid_id.append((seed,case,z["arm"]))
                series,exp,edi=macro(z)
                occ,travel=series["primary"]
                macrogrid.append(np.stack([occ,travel,exp,edi],axis=-1))
                for kind,o,m,dx in (("primary",occ,travel,DX),("center",*series["center"],DX),
                                     ("100m",occ.reshape(300,3,-1,2).sum(axis=-1),
                                      travel.reshape(300,3,-1,2).sum(axis=-1),2*DX)):
                    for cut in CUTS:
                        rec=queue(z,o,m,cut,dx)
                        queueout.extend(common|dict(arm=z["arm"],grid=kind,threshold=cut,t=20.5+n,
                                             tail=row[0],components=int(row[1]),unlinked=int(row[2]),
                                             tail_censored=bool(row[3])) for n,row in enumerate(rec))
                for tk,car,lead,tag in tags:
                    rows,e,n=trace(z,tk,car,tag,lead)
                    atrace.extend(rows)
                    max_err=max(e,max_err)
                    nchecks+=n
                table.append(common|dict(arm=z["arm"],zone_frames=len(z["f"]),
                    contact=z["contact"],events=len(z["events"]),
                    positive_closing=float((z["c"]>0).mean()),median_gap=float(np.median(z["g"])),
                    median_gap_positive=float(np.median(z["g"][z["c"]>0])),
                    q95_closing=float(np.quantile(z["c"],.95)),q99_closing=float(np.quantile(z["c"],.99)),
                    **{f"gt{x}_rate":float((z["c"]>x).mean()) for x in TAIL}))
            for tk,car,lead,tag in tags:
                afixed.extend(anchor_history(a,b,tk,car,lead,tag))
            print(seed,case,"first risk",k*DT,i,j,"control",q,
                  "EDI delta",round(meta[-37]["edi_diff"],5),flush=True)
    for name,rows in (("risk",meta),("anchors",rep),("shared_frames",mem),
                      ("fixed_pair",afixed),("queue",queueout),("distribution",table)):
        save_frames(out,name,rows)
    pd.DataFrame(atrace).to_parquet(out/"trace.parquet",index=False)
    np.savez_compressed(out/"grids.npz",values=np.stack(macrogrid),
                        space=SPACE,fields=["residence","travel","risk_exposure","edi"])
    np.savez_compressed(out/"cells.npz",by_gap=np.stack([r[0] for r in cells]),
                        by_close=np.stack([r[1] for r in cells]),joint=np.stack([r[2] for r in cells]),
                        gap=GAP,close=CLOSE)
    save_frames(out,"index",[dict(seed=s,case=c,arm=a) for s,c,a in grid_id])
    files=("risk.csv","anchors.csv","shared_frames.csv","fixed_pair.csv","queue.csv",
           "distribution.csv","trace.parquet","grids.npz","cells.npz","index.csv")
    require(len(grid_id)==4*len(seeds) and nchecks>0,"complete analysis")
    file_write(out/"receipt.json",dict(passed=True,script=source,seed_count=len(seeds),arms=len(grid_id),
        frames=sum(r["zone_frames"] for r in table),inputs=inputs,
        outputs={name:sha(out/name) for name in files},fixed_checks=nchecks,max_step_integral_error=max_err,
        phase=PHASE.tolist(),gap=GAP.tolist(),tail=list(TAIL),simulation_runs=0))


if __name__=="__main__":
    main()
