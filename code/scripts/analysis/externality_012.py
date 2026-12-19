"""Offline vehicle and location accounting from accepted HDM archives."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import platform

import numpy as np
import pandas as pd

from dynamics_011 import LABELS, N, K, LAST, PERIOD, PRIOR, REPLAY, DT, ARMS, COLS, load
from edi_metrics import DRAC_TH, edi_excess, zone_mask
from propagation_010 import near, read, require, sha, side, signed, tick, watch_input
from risk_crosscheck_003 import CAR, h, half_ulp, risks
from run_controller_007 import file_write

ROOT = REPLAY / "0.1.2"
PREV = REPLAY / "0.1.1"
HIST = REPLAY.parent / "migrated"
Q = (1., 1.5, 2.)
LOC = ("inside", "outside", "ring")
CAT = ("rx_msg_lane", "rx_fallback", "rx_unconfirmed_request", "rx_other_lane",
       "rx_no_confirmed_action", "no_rx_natural_lane", "no_rx_no_lane")
COHORT = ("near_at_event", "target_at_event", "far_at_event")
NAMES = ("exposure", "edi", "high", "uncapped", "saturated", "tet_1", "tit_1",
         "tet_1.5", "tit_1.5", "tet_2", "tit_2")


def official(p, out_hashes, inputs):
    require(watch_input(inputs,p)==out_hashes[str(p)],(p,"prior output"))
    return p


def scalar(z, k, x, v):
    lane=z["lane"][k]
    act=np.zeros(N,bool)
    dest=np.full(N,-1,int)
    y=np.zeros(N)
    for i,b,lateral in z["frames"][k]:
        act[i],dest[i],y[i]=True,b,lateral
    extra=h._collect_intrusion_extras(y,act,lane,dest,3,h.LANE_WIDTH,h.VEH_WIDTH)
    ix=h.build_lane_index(x,lane,3,extra,PERIOD,_no_fast=True)
    d,t,_,j=h.compute_frame_risk_multilane(x,v,ix,act,lane,dest,fixed_vehicles=(0,),
                                        period=PERIOD,_no_fast=True)
    a=np.array([ix.get_leader(i) for i in range(N)],dtype=np.int16)
    b=np.full(N,-1,np.int16)
    for i in np.flatnonzero(act):
        b[i]=ix.get_leader(int(i),lane_id=dest[i])
    return d,t,j,a,b


def topology(z):
    """Restore effective occupancy across the entire ring and sample the scalar kernel."""
    x=z["x"][K+1:].astype(float)
    v=z["v"][K+1:].astype(float)
    lane=z["lane"][K+1:]
    require(np.all((lane>=0)&(lane<3)),z["p"])
    dest=np.full(lane.shape,-1,np.int8)
    extra=dest.copy()
    for t,events in enumerate(z["frames"][K+1:]):
        for i,b,y in events:
            dest[t,i]=b
            intr=h.lateral_intrusion(y,int(lane[t,i]),b,lane_width=h.LANE_WIDTH,veh_width=h.VEH_WIDTH)
            if intr>=h.INTRUSION_THRESHOLD-1e-12:
                extra[t,i]=b
    wrapped=x%PERIOD
    # Descending, stable vehicle-id order is the scalar ring ordering.
    order=np.argsort(-wrapped,axis=1,kind="stable")
    sx=np.take_along_axis(wrapped,order,axis=1)
    tied=np.any(sx[:,1:]==sx[:,:-1],axis=1)
    nr=len(x)
    tt=np.arange(nr)[:,None]
    ranks=np.arange(N)[None,:]
    origin=np.full(lane.shape,-1,np.int16)
    target=origin.copy()
    for l in range(3):
        m=(lane==l)|(extra==l)
        member=m[tt,order]
        require((member.sum(axis=1)>1).all(),(z["p"],l,"lane population"))
        prev=np.maximum.accumulate(np.where(member,ranks,-1),axis=1)
        idx=np.concatenate((prev[:,-1:],np.where(prev[:,:-1]>=0,prev[:,:-1],prev[:,-1:])),axis=1)
        lead=np.empty(lane.shape,np.int16)
        lead[tt,order]=order[tt,idx]
        same=lane==l
        cross=dest==l
        origin[same]=lead[same]
        target[cross]=lead[cross]
    for k in np.flatnonzero(tied):
        _,_,_,origin[k],target[k]=scalar(z,k+K+1,x[k],v[k])
    require((origin>=0).all() and (origin!=ranks).all()
            and ((target>=0)==(dest>=0)).all() and (target!=ranks).all(),(z["p"],"candidate ids"))
    dr=np.zeros(lane.shape)
    ttc=np.full(lane.shape,np.inf)
    lo=np.zeros(lane.shape)
    hi=np.zeros(lane.shape)
    tlo=ttc.copy()
    thi=ttc.copy()
    positive=np.zeros(lane.shape,bool)
    geometry_ambiguous=0
    chosen=origin.copy()
    for c,leads in enumerate((origin,target)):
        ti,vi=np.where(leads>=0)
        j=leads[ti,vi]
        g=(x[ti,j]-x[ti,vi])%PERIOD-CAR
        closing=v[ti,vi]-v[ti,j]
        ge=half_ulp(x[ti,j])+half_ulp(x[ti,vi])
        ce=half_ulp(v[ti,j])+half_ulp(v[ti,vi])
        dd,tt0=risks(g,closing)
        dl,th=risks(g+ge,closing-ce)
        du,tl=risks(g-ge,closing+ce)
        cross_zero=(g-ge<=0)&(g+ge>=0)
        geometry_ambiguous+=int(cross_zero.sum())
        # A sign ambiguity at zero cannot give a finite envelope on DRAC.
        dl[cross_zero]=0
        du[cross_zero]=np.inf
        tl[cross_zero]=0
        th[cross_zero]=np.inf
        better=dd>dr[ti,vi]
        if c==1:
            chosen[ti[better],vi[better]]=j[better]
        dr[ti,vi]=np.maximum(dr[ti,vi],dd)
        ttc[ti,vi]=np.minimum(ttc[ti,vi],tt0)
        lo[ti,vi]=np.maximum(lo[ti,vi],dl)
        hi[ti,vi]=np.maximum(hi[ti,vi],du)
        tlo[ti,vi]=np.minimum(tlo[ti,vi],tl)
        thi[ti,vi]=np.minimum(thi[ti,vi],th)
        positive[ti,vi] |= g>0
    require(positive[:,1:].all(), (z["p"],"non-source without any positive-gap candidate"))
    chosen[:,0]=-1
    dr[:,0]=0
    ttc[:,0]=np.inf
    saved=z["dr"][K+1:,1:].astype(float)
    bounds=half_ulp(saved)+1e-10
    bad=(saved<lo[:,1:]-bounds)|(saved>hi[:,1:]+bounds)
    require(not bad.any(),(z["p"],int(bad.sum()),"ring DRAC validation",np.argwhere(bad)[:5]))
    frame=np.r_[0,nr-1,np.arange(11,nr,257),*[np.flatnonzero((dest>=0).any(axis=1))[::149]]]
    for k in np.unique(frame):
        sd,st,sj,_,_=scalar(z,k+K+1,x[k],v[k])
        near(dr[k],sd,1e-12)
        near(ttc[k],st,1e-12)
        require(np.array_equal(chosen[k],sj),(z["p"],k,"scalar chosen risk leader"))
    f,i=z["f"]-K-1,z["i"]
    if z["case"]=="main":
        near(ttc[f,i],z["t"],1e-12)
        require(np.array_equal(chosen[f,i],z["j"]),(z["p"],"0.0.3 risk leaders"))
        t_ref=ttc
        method="topology_reconstructed"
    else:
        with np.load(side(z["p"],"_detail.npz"),allow_pickle=False) as archive:
            t_ref=archive["ttc"][K+1:].astype(float)
            j_ref=archive["risk_leader"][K+1:]
        require(t_ref.shape==ttc.shape and (t_ref>0).all(),z["p"])
        # Stable exact matching for float32 leader IDs is diagnostic. TTC validation
        # uses the position/speed precision envelope independently of selected leader.
        finite=np.isfinite(t_ref[:,1:])
        tl0,th0=tlo[:,1:],thi[:,1:]
        t0=t_ref[:,1:]
        tol=half_ulp(t0[finite])+1e-9
        require((t0[finite]>=tl0[finite]-tol).all() and (t0[finite]<=th0[finite]+tol).all()
                and np.isinf(th0[~finite]).all(),(z["p"],"native full-ring TTC outside geometry envelope"))
        method="native_ttc_checked"
    stats=dict(case=z["case"],seed=z["seed"],arm=z["arm"],ttc_method=method,
               risk_rows=int(saved.size),active_lc_frames=int((dest>=0).sum()),tie_frames=int(tied.sum()),
               near_zero_candidate_count=geometry_ambiguous,scalar_frames=len(np.unique(frame)),
               native_risk_leader_differences=(int((chosen[:,1:]!=j_ref[:,1:]).sum())
                                               if z["case"]!="main" else None))
    report={}
    for q in Q:
        amb=(tlo[:,1:]<q)&(thi[:,1:]>=q)
        report[f"ttc_ambiguous_{q:g}"]=int(amb.sum())
        report[f"ttc_rebuilt_threshold_diff_{q:g}"]=int(((t_ref[:,1:]<q)!=(ttc[:,1:]<q)).sum())
    return t_ref[:,1:],stats|report


def masks(a,b,events,history):
    require(all(np.array_equal(a[key][:K+1],b[key][:K+1]) for key in ("x","v","lane")),
            (a["seed"],a["case"],"pre-event pair alignment"))
    ds=(a["anchor"]-a["x"][K].astype(float))%PERIOD
    cohort=np.select([ds<=400,ds<=1500],COHORT[:2],default=COHORT[2])
    require((b["anchor"]-a["anchor"])==0.,a["seed"])
    require(not events.vid.duplicated().any() and (events.rx_s==20.05).all(),"received ledger")
    ids=set(events.vid)
    e=[v for v in b["events"] if "msg_t_recv" in v]
    src=e[0]["msg_x_src"]
    d=signed(src,b["x"][K])
    calc=set(np.flatnonzero((d>0)&(d<=1500)&(b["lane"][K]==b["lane"][K,0])))-{0}
    require(ids==calc,(a["seed"],a["case"],"0.1.0 received IDs independent geometry"))
    if history is not None:
        require(ids==set(history["rx"]),(a["seed"],"historical native receive set"))
    for e in b["events"]:
        require(tick(e["t_start"])>=K,(a["seed"],"pre-event lane-change start"))
    natural={e["veh_id"] for e in b["events"] if e["incentive"]>.2}
    accepted_events={(e["veh_id"],tick(e["t_start"])) for e in b["events"] if
                     all(e[k]==0 for k in ("gain_self","gain_other","incentive","a_new_follower"))}
    tracks={(r.vid,tick(r.start_s)) for r in events.itertuples() if pd.notna(r.start_s)}
    require(accepted_events==tracks,(a["seed"],a["case"],"matched trigger starts"))
    moved=set(np.flatnonzero((np.diff(b["lane"][K:],axis=0)!=0).any(axis=0)))
    starts={e["veh_id"] for e in b["events"]}
    require(moved<=(starts) and (moved=={e["veh_id"] for e in b["events"] if e["t_end"] is not None}),
            (a["seed"],a["case"],"completed lane changes"))
    if history is not None:
        require(moved==set(history["moved"]),(a["seed"],"historical completed lane changes"))
    rx=np.isin(np.arange(N),sorted(ids))
    categories=np.full(N,CAT[-1],dtype="U25")
    categories[list(natural)]=CAT[-2]
    categories[rx]=CAT[4]
    categories[list(ids&natural)]=CAT[3]
    for r in events.itertuples():
        if r.status=="trigger_start_confirmed":
            categories[r.vid]=CAT[0]
        elif r.status=="fallback_applied_confirmed":
            categories[r.vid]=CAT[1]
        elif r.status in ("logged_no_matched_start","fallback_logged_only"):
            categories[r.vid]=CAT[2]
        else:
            require(r.status=="received_no_log",r.status)
    return pd.DataFrame(dict(veh=np.arange(1,N),cohort=cohort[1:],received=rx[1:],
            status=categories[1:],natural_started=np.isin(np.arange(1,N),list(natural)),
            lane_completed=np.isin(np.arange(1,N),list(moved)),
            initial_lane=a["lane"][K,1:],initial_distance=ds[1:]))


def sum_by_car(z,t,reference):
    zone=zone_mask(z["x"][K+1:,1:],z["anchor"],PERIOD)
    require(np.array_equal(zone,z["mask"][K+1:,1:]),(z["p"],"zone mask"))
    d=z["dr"][K+1:,1:].astype(float)
    require(np.isfinite(d).all() and (d>=0).all(),z["p"])
    n=d.shape[0]
    # Source DRAC is excluded by the original metric. The other 708 cars account
    # for the full ring at every sample, whether or not they are closing.
    w=[None,edi_excess(d),d>DRAC_TH,np.maximum(d-DRAC_TH,0),d>=9.]
    w.extend(v for q in Q for v in (t<q,np.maximum(q-t,0.)))
    out={}
    for name,m in zip(LOC,(zone,~zone,None)):
        out[name]=np.array([((m.sum(axis=0) if m is not None else np.full(N-1,n)) if x is None else
                     np.sum(x,axis=0,dtype=float,where=m) if m is not None else
                     np.sum(x,axis=0,dtype=float)) for x in w]).T*DT
    near(out["inside"]+out["outside"],out["ring"],1e-9)
    suffix="a" if z["arm"]=="A0" else "v"
    near(out["inside"].sum(axis=0),[reference[f"{k}_{suffix}"] for k in COLS],1e-7)
    near(out["ring"][:,0],np.full(N-1,(LAST-K)*DT))
    metrics={}
    for m,values in out.items():
        for i,f in enumerate(NAMES):
            metrics[f"{m}_{f}_{suffix}"]=values[:,i]
    # Check wider spatial sum separately against the accepted run receipt when
    # available and keep the near and remote components for audit.
    dist=(z["anchor"]-z["x"][K+1:,1:].astype(float))%PERIOD
    near_edi=np.sum(w[1],axis=0,where=(dist<=400)&(dist>0))*DT
    far_edi=np.sum(w[1],axis=0,where=(dist>1500)|(dist==0))*DT
    near(near_edi+far_edi,out["outside"][:,1],1e-8)
    metrics[f"near_edi_{suffix}"]=near_edi
    metrics[f"far_edi_{suffix}"]=far_edi
    return metrics


def one(job):
    case,s,r,events,ledger,prior=job
    inputs={}
    a,b=(load(case,arm,s,ledger,inputs,r) for arm in ARMS)
    ids=masks(a,b,events,prior)
    ids.insert(0,"case",case)
    ids.insert(1,"seed",s)
    audit=[]
    for z in (a,b):
        require(z["contact"]==0,(case,s,z["arm"],"unexpected contact"))
        t,qa=topology(z)
        audit.append(qa)
        sums=sum_by_car(z,t,r)
        ids=pd.concat([ids,pd.DataFrame(sums)],axis=1)
        if prior:
            suffix="a" if z["arm"]=="A0" else "v"
            near(ids[f"inside_edi_{suffix}"].sum(),prior["a0" if suffix=="a" else "v2"],2e-4)
    require(len(ids)==N-1 and not ids.veh.duplicated().any(),"one row per non-source vehicle")
    print(case,s,"received",int(ids.received.sum()),"region delta",round(r.edi_diff,5),
          "ring delta",round((ids.ring_edi_v-ids.ring_edi_a).sum(),5),flush=True)
    return ids,audit,inputs


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("stage",choices=("pilot","batch"))
    ap.add_argument("--root",type=Path,default=ROOT)
    ap.add_argument("--workers",type=int,default=3)
    args=ap.parse_args()
    root=args.root
    out=root/args.stage
    out.mkdir(parents=True,exist_ok=True)
    me=sha(Path(__file__))
    inputs={}
    if args.stage=="batch":
        ps=root/"pilot"/"receipt.json"
        pilot=read(ps)
        require(pilot["passed"] and pilot["arms"]==4 and pilot["script"]==me,"s240 pilot first")
        watch_input(inputs,ps)
        for path,digest in pilot["inputs"].items():
            require(watch_input(inputs,Path(path))==digest,(path,"pilot input drift"))
        for path,digest in pilot["outputs"].items():
            require(watch_input(inputs,ps.parent/path)==digest,(path,"pilot output drift"))
    for p in (PRIOR/"batch.json",PRIOR/"results.json",PREV/"batch/receipt.json",PREV/"summary/verification.json",
              HIST/"ledger_1.8.1.json"):
        watch_input(inputs,p)
    p0=read(PRIOR/"batch.json")
    p1=read(PREV/"batch/receipt.json")
    require(p0["passed"] and p1["passed"] and p1["arms"]==80
            and read(PREV/"summary/verification.json")["batch"]==inputs[str(PREV/"batch/receipt.json")]
            and read(PRIOR/"results.json")["batch_sha"]==inputs[str(PRIOR/"batch.json")],"prior lineage")
    action=pd.read_csv(official(PRIOR/"batch_actions.csv",p0["outputs"],inputs)).set_index(["case","seed"]).sort_index()
    ref=pd.read_csv(official(PRIOR/"batch_totals.csv",p0["outputs"],inputs)).set_index(["case","seed"])
    previous=PREV/"batch/risk.csv"
    require(watch_input(inputs,previous)==p1["outputs"]["risk.csv"],"0.1.1 risk")
    before=pd.read_csv(previous).query("block==-1").set_index(["case","seed"])
    near(ref.edi_diff.sort_index(),before.edi_diff.sort_index(),1e-8)
    past=read(HIST/"ledger_1.8.1.json")
    require(past["ref_ok"],"historical receipt")
    old={r["seed"]:r for r in past["rows"]}
    records,audit=[],[]
    if args.stage=="batch":
        records.append(pd.read_parquet(root/"pilot/cars.parquet"))
        audit.extend(pd.read_csv(root/"pilot/topology.csv").to_dict("records"))
    jobs=((case,s,ref.loc[(case,s)],action.loc[(case,s)],p0["input_sha256"],old[s] if case=="main" else None)
          for s in ([240] if args.stage=="pilot" else range(241,260)) for case in LABELS)
    if args.stage=="batch":
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for ids, checks, hashes in pool.map(one,jobs):
                records.append(ids)
                audit.extend(checks)
                inputs.update(hashes)
    else:
        for ids,checks,hashes in map(one,jobs):
            records.append(ids)
            audit.extend(checks)
            inputs.update(hashes)
    files={"cars.parquet":pd.concat(records,ignore_index=True),"topology.csv":pd.DataFrame(audit)}
    for name,d in files.items():
        if name.endswith(".parquet"):
            d.to_parquet(out/name,index=False)
        else:
            d.to_csv(out/name,index=False)
    require(len(audit)==(4 if args.stage=="pilot" else 80),"arm count")
    file_write(out/"receipt.json",dict(passed=True,stage=args.stage,script=me,simulation_runs=0,
            arms=len(audit),n_vehicle_pairs=sum(len(x) for x in records),
            input_frames=sum(x["risk_rows"] for x in audit),inputs=inputs,
            outputs={name:sha(out/name) for name in files},python=platform.python_version(),
            np=np.__version__,pd=pd.__version__))


if __name__=="__main__":
    main()
