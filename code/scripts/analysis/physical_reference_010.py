"""Audit the s240 physical-only counterfactual and its detection clock."""
import argparse
from pathlib import Path
import json

import numpy as np

from propagation_010 import PHYS, K, LAST, N, PERIOD, DT, TOLS, EDGES, signed, near, require
from physical_arrival import first_divergence
from run_controller_007 import cached, file_write, hashfile, read


def path(arm,suffix):
    return PHYS/arm.lower()/f"{arm}_240{suffix}"


def receipt(arm):
    p=path(arm,".npz").parent/"batch.jsonl"
    rows=[json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()]
    require(len(rows)==1 and rows[0]["arm"]==arm and rows[0]["seed"]==240 and not rows[0].get("error"), p)
    r=rows[0]
    require(r["run_arm"]=={"A0":"10","B0":"00"}[arm] and r["contact"]==0 and
            r["cfg"]==dict(hw=45.,hw_side=80.,warm=20.,obs=300.,hold=120.,lc_ttc_min=8.,n_veh=N)
            and read(path(arm,"_v2log.json"))==[], p)
    return r


def load(p):
    with np.load(p,allow_pickle=False) as z:
        arrays={k:z[k] for k in ("x","v","lane","drac")}
    require(all(v.shape==(LAST+1,N) and np.isfinite(v).all() for v in arrays.values()),p)
    return arrays


def check_a0():
    r=receipt("A0")
    p=cached(240)
    old=load(p)
    new=load(path("A0",".npz"))
    require(all(np.array_equal(old[k],new[k]) for k in old), "A0 failed archive trajectory reproduction")
    require(read(p.with_name(p.stem+"_events.json"))==read(path("A0","_events.json")),
            "A0 failed archive event reproduction")
    cfg=read(path("A0","_events.json"))
    require(len(cfg)==r["n_lc_events"]==31 and abs(r["edi_far"]-96.3504)<1e-6, r)
    ip=PHYS/"draws"/"innov_240.npz"
    with np.load(ip,allow_pickle=False) as f:
        z=f["z"]
    require(z.shape==(LAST,N,2) and np.isfinite(z[:,1:]).all(), "draw coverage for non-source vehicles")
    require(np.isfinite(z[:K,0]).all() and np.isnan(z[K,0]).all(), "source draw schedule")
    inputs={str(f):hashfile(f) for f in (p,p.with_name(p.stem+"_events.json"),
              path("A0",".npz"),path("A0","_events.json"),path("A0","_v2log.json"),
              path("A0",".npz").parent/"batch.jsonl",ip)}
    test=dict(verified=True,seed=240,trajectory_bitwise_equal=list(old),n_draws_finite=int(np.isfinite(z).sum()),
              n_non_source_missing=0,n_source_missing=int(np.isnan(z[:,0]).sum()),
              inputs=inputs,config=r["cfg"])
    return new,test


def first(active, dx, distances):
    f = np.flatnonzero(active.any(axis=1))
    if not len(f):
        return dict(t=None,k=None,veh=None,dist=None,dx=None,censored=True)
    k=int(f[0])
    i=1+int(np.argmax(np.where(active[k],np.abs(dx[k]),-np.inf)))
    return dict(t=k*DT,k=k,veh=i,dist=float(distances[k,i-1]),dx=float(dx[k,i-1]),censored=False)


def check_b0():
    a, test=check_a0()
    receipt("B0")
    b=load(path("B0",".npz"))
    require(np.array_equal(a["lane"][:K+1],b["lane"][:K+1]),"pre-event lanes")
    dx=signed(a["x"][:,1:],b["x"][:,1:])
    # Distances use A0 vehicle membership, as in the archived detector.
    distances=signed(float(a["x"][K,0]),a["x"][:,1:])
    warm_x=float(np.max(np.abs(dx[:K+1])))
    warm_v=float(np.max(np.abs(a["v"][:K+1,1:]-b["v"][:K+1,1:])))
    require(warm_x<=.002 and warm_v<=1e-4, ("pre-event numeric agreement",warm_x,warm_v))
    require(np.array_equal(a["x"][0],b["x"][0]) and np.array_equal(a["v"][0],b["v"][0]), "initial states")
    cross=np.abs(dx)
    thresholds={}
    for tol in TOLS:
        active=(distances>EDGES[0])&(distances<=EDGES[-1])&(cross>tol)
        active[:K+1]=False
        p=first(active,dx,distances)
        old=first_divergence(a["x"],b["x"],float(a["x"][K,0]),tol)
        require(p["censored"]==old["censored"],tol)
        if not p["censored"]:
            require((p["k"],p["veh"])==(old["k"],old["veh"]),tol)
        thresholds[str(tol)]=p
    active=cross>.01
    active[:K+1]=False
    r_global=first(active,dx,distances)
    require(not r_global["censored"] and -1e-9 < r_global["dist"] < 100.,r_global)
    dv=np.abs(a["v"][:,0].astype(float)-b["v"][:,0].astype(float))
    src=np.flatnonzero((dv>1e-4)&(np.arange(len(dv))>=K))
    require(len(src) and src[0]<r_global["k"],"source and downstream ordering")
    r_source=dict(t=int(src[0])*DT,k=int(src[0]),dv=float(dv[src[0]]),threshold=1e-4)
    subregion=[]
    for lo,hi in zip(EDGES[:-1],EDGES[1:]):
        for lane in range(3):
            cell=active & (distances>lo)&(distances<=hi)&(a["lane"][:,1:]==lane)
            subregion.append(dict(lo=lo,hi=hi,lane=lane,**first(cell,dx,distances)))
    physical=thresholds["0.01"]
    pre_region=cross[(distances[:]>=400)&(distances<=1500)&
                     (np.arange(LAST+1)[:,None]>K)&
                     (np.arange(LAST+1)[:,None]<(physical["k"] or LAST+1))]
    test["inputs"].update({str(f):hashfile(f) for f in (path("B0",".npz"),path("B0","_events.json"),
                    path("B0","_v2log.json"),path("B0",".npz").parent/"batch.jsonl")})
    test.update(regional=physical,regional_status="right_censored" if physical["censored"] else "observed",
                global_1cm=r_global,source_velocity=r_source,subregion_1cm=subregion,thresholds=thresholds,
                pre_event_dx_max=warm_x,pre_event_dv_max=warm_v,
                pre_detection_in_region_dx_max=float(pre_region.max()) if len(pre_region) else None)
    return test


def main():
    p=argparse.ArgumentParser()
    p.add_argument("stage",choices=("a0","pair"))
    args=p.parse_args()
    try:
        if args.stage=="a0":
            _,r=check_a0()
            file_write(PHYS/"a0_verified.json",r)
            print("Stored A0 reproduced bitwise with complete non-source draw coverage.")
        else:
            r=check_b0()
            file_write(PHYS/"verification.json",r)
            print(json.dumps({k:r[k] for k in ("regional","global_1cm","source_velocity",
                                               "pre_event_dx_max","pre_event_dv_max")}),flush=True)
    except Exception as err:
        file_write(PHYS/f"{args.stage}_verification_failure.json",dict(error=str(err)))
        raise


if __name__=="__main__":
    main()
