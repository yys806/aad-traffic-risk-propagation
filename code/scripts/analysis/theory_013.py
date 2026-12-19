"""Audit the closing-speed mechanism on accepted archives, without simulation."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from dynamics_011 import ARMS, CAR, DT, K, LABELS, LAST, N, PERIOD, REPLAY, load
from edi_metrics import DRAC_TH, edi_excess
from propagation_010 import near, read, require, sha, watch_input
from run_controller_007 import file_write

ROOT = REPLAY / "0.1.3"
B0, B1, B2 = (REPLAY / s for s in ("0.1.0", "0.1.1", "0.1.2"))
CLASSES = ("same_pair", "different_leader", "lane_or_segment_changed", "a0_only", "v2_only")
SUM = ("edi_a", "edi_v", "high_a", "high_v", "exposure_a", "exposure_v")
FIELDS = ("new_exceedance", "removed_exceedance", "persistent_exceedance", "closing_term", "gap_term", "rounding_residual")


def checked(path, base, manifest, seen):
    f = base / path
    require(watch_input(seen, f) == (manifest[path] if path in manifest else manifest[str(f)]), (f, "archive hash"))
    return f


def kin(gap, closing):
    return np.square(np.maximum(closing, 0)) / (2 * gap)


def factorial(ga, ca, gv, cv):
    aa, av = edi_excess(kin(ga, ca)), edi_excess(kin(ga, cv))
    va, vv = edi_excess(kin(gv, ca)), edi_excess(kin(gv, cv))
    return ((av-aa)+(vv-va))/2, ((va-aa)+(vv-av))/2, aa, vv


def episode_table(z):
    active = np.flatnonzero(z["d"] > DRAC_TH)
    s = active[np.lexsort((z["f"][active], z["i"][active]))]
    f, i, j, e = (z[key][s] for key in ("f", "i", "j", "e"))
    boundary = (np.diff(f) != 1) | (np.diff(i) != 0)
    rows = []
    for split_leader in (False, True):
        cut = boundary | ((np.diff(j) != 0) if split_leader else False)
        for ids in np.split(np.arange(len(s)), np.flatnonzero(cut)+1) if len(s) else []:
            a, b = ids[0], ids[-1]
            trunc = f[a] == K+1 or f[b] == LAST or not z["mask"][f[a]-1,i[a]] or not z["mask"][f[b]+1,i[b]]
            rows.append(dict(case=z["case"], seed=z["seed"], arm=z["arm"], split_leader=split_leader,
                             follower=i[a], first_leader=j[a], start=f[a], end=f[b], samples=len(ids),
                             observed_s=len(ids)*DT, window_or_zone_boundary=trunc, edi=e[ids].sum()*DT))
        selected = [r for r in rows if r["split_leader"] == split_leader]
        require(sum(r["samples"] for r in selected) == len(s), "episode sample partition")
        near(sum(r["edi"] for r in selected), z["cube"][:,1].sum(), 1e-8)
    return rows


def anchor_trace(z, i, j, k):
    f = np.arange(max(K,k-160),k+1)
    gap = (z["x"][f,j].astype(float)-z["x"][f,i].astype(float)) % PERIOD-CAR
    u, v = z["v"][f,i].astype(float), z["v"][f,j].astype(float)
    c = u-v
    da, db = np.diff(u), np.diff(v)
    delta = np.r_[0,np.cumsum(da-db)]
    closed = np.r_[0,np.cumsum((c[:-1]+c[1:])*DT/2)]
    near(c[0]+delta,c,2e-12)
    near(gap[0]-closed,gap,0.0025)
    idx = np.searchsorted(z["f"]*N+z["i"],f*N+i)
    valid = idx < len(z["f"])
    use = np.minimum(idx,len(z["f"])-1)
    valid &= (z["f"][use]==f)&(z["i"][use]==i)
    leader = np.where(valid,z["j"][use],np.nan)
    selected = leader == j
    d = np.where(valid,z["d"][use],np.nan)
    require((gap[selected]>0).all(), (z["p"], i, j, "selected target geometry"))
    # A fixed target followed across both arms can temporarily be beside the
    # follower. Preserve its signed longitudinal trace without inventing a DRAC.
    headroom, kinematic_drac = np.full(len(f),np.nan),np.full(len(f),np.nan)
    headroom[selected] = c[selected]-np.sqrt(2*DRAC_TH*gap[selected])
    kinematic_drac[selected] = kin(gap[selected],c[selected])
    return pd.DataFrame(dict(case=z["case"],seed=z["seed"],arm=z["arm"],follower=i,leader=j,
        frame=f,t=f*DT,follower_speed=u,leader_speed=v,follower_speed_change=u-u[0],leader_speed_change=v-v[0],
        closing=c,closing_change=delta,gap=gap,gap_from_integral=gap[0]-closed,
        gap_error=gap[0]-closed-gap,closing_margin=headroom,kinematic_drac=kinematic_drac,
        positive_fixed_gap=gap>0,selected_risk_leader=leader,selected_same_leader=selected,native_drac=d))


def accounting(a, v):
    ka, kv = (z["f"]*N+z["i"] for z in (a,v))
    _, ia, iv = np.intersect1d(ka,kv,assume_unique=True,return_indices=True)
    same_block = a["block"][ia]==v["block"][iv]
    same_id = a["j"][ia]==v["j"][iv]
    masks = (same_block&same_id,same_block&~same_id,~same_block)
    cover_a, cover_v = np.ones(len(ka),bool),np.ones(len(kv),bool)
    cover_a[ia],cover_v[iv] = False,False
    blank = np.array([],dtype=int)
    groups = [(ia[m],iv[m]) for m in masks] + [(np.flatnonzero(cover_a),blank),(blank,np.flatnonzero(cover_v))]
    rows = []
    for label,(sa,sv) in zip(CLASSES,groups):
        aphase = a["block"][sa]//9
        vphase = v["block"][sv]//9
        if label not in CLASSES[-2:]:
            require(np.array_equal(aphase,vphase), "same-clock pairing")
        for phase in (-1,0,1,2,3):
            ma,mv = (sa,sv) if phase==-1 else (sa[aphase==phase],sv[vphase==phase])
            ea,ev = a["e"][ma],v["e"][mv]
            ha,hv = a["d"][ma]>DRAC_TH,v["d"][mv]>DRAC_TH
            r = dict(case=a["case"], seed=a["seed"], phase=phase, group=label,
                     edi_a=ea.sum()*DT, edi_v=ev.sum()*DT, high_a=ha.sum()*DT, high_v=hv.sum()*DT,
                     exposure_a=len(ma)*DT, exposure_v=len(mv)*DT)
            r["edi_diff"] = r["edi_v"]-r["edi_a"]
            if label not in CLASSES[-2:]:
                r.update(new_exceedance=ev[~ha&hv].sum()*DT,removed_exceedance=-ea[ha&~hv].sum()*DT,
                         persistent_exceedance=(ev-ea)[ha&hv].sum()*DT,
                         new_exposure_s=(~ha&hv).sum()*DT,removed_exposure_s=(ha&~hv).sum()*DT)
                near(sum(r[key] for key in FIELDS[:3]),r["edi_diff"],1e-8)
            if label=="same_pair":
                terms = factorial(a["g"][ma],a["c"][ma],v["g"][mv],v["c"][mv])
                closing,gap,aa,vv = terms
                near(closing+gap,vv-aa,2e-14)
                r.update(closing_term=closing.sum()*DT,gap_term=gap.sum()*DT,
                         rounding_residual=((ev-vv)-(ea-aa)).sum()*DT,
                         excess_abs_archive_difference=((abs(ev-vv)+abs(ea-aa)).sum())*DT,
                         threshold_flag_differences=int(np.count_nonzero((aa>0)!=ha)+np.count_nonzero((vv>0)!=hv)))
                near(sum(r[key] for key in FIELDS[3:]),r["edi_diff"],1e-8)
                near((v["c"][mv]>0)&(kin(v["g"][mv],v["c"][mv])>DRAC_TH),
                     v["c"][mv]>np.sqrt(2*DRAC_TH*v["g"][mv]))
            rows.append(r)
    return pd.DataFrame(rows)


def one(job):
    case, seed, ledger, ref, fixed, prior = job
    inputs = {}
    a, v = (load(case,arm,seed,ledger,inputs,ref) for arm in ARMS)
    require(a["contact"]==v["contact"]==0, "primary archive contacts")
    require(all(np.array_equal(a[key][:K+1],v[key][:K+1]) for key in ("x","v","lane")), "pre-event equality")
    tab = accounting(a,v)
    overall = tab[tab.phase==-1]
    for ph in (-1,0,1,2,3):
        total = tab.loc[tab.phase==ph,list(SUM)].sum()
        for z,s in ((a,"a"),(v,"v")):
            c=z["cube"] if ph==-1 else z["cube"][9*ph:9*(ph+1)]
            near(total[[f"{k}_{s}" for k in ("exposure","edi","high")]],c.sum(axis=0)[:3],1e-7)
    for z,s in ((a,"a"),(v,"v")):
        key=z["i"]-1
        for name,w in (("exposure",None),("edi",z["e"]),("high",z["d"]>DRAC_TH)):
            near(np.bincount(key,weights=w,minlength=N-1)*DT,prior[f"inside_{name}_{s}"],1e-8)
    same=overall[overall.group=="same_pair"].iloc[0]
    require(same.exposure_a>0, "nonempty strict support")
    traces = []
    for z in (a,v):
        f=fixed[fixed.arm==z["arm"]].iloc[0]
        t=anchor_trace(z,int(f.veh),int(f.fixed_target),int(f.frame))
        near(t.iloc[[0,-1]].gap,[f.gap0,f.gap1],1e-9)
        near(t.iloc[[0,-1]].closing,[f.closing0,f.closing1],1e-9)
        near(t.iloc[-1][["follower_speed_change","leader_speed_change"]].to_numpy(float),[f.dv_follower,f.dv_target],1e-9)
        traces.append(t.assign(kind="first_edi"))
        if seed==240:
            i,j,k=(299,300,1380) if case=="main" else (313,314,849)
            traces.append(anchor_trace(z,i,j,k).assign(kind="other_delay_first_edi"))
    return tab,pd.concat(traces,ignore_index=True),episode_table(a)+episode_table(v),inputs


def sources(inputs):
    paths = [B0/"batch.json", B1/"batch/receipt.json", B1/"summary/verification.json",
             B2/"batch/receipt.json",B2/"batch/summary/verification.json",B2/"batch/independent_checks.json"]
    for p in paths:
        watch_input(inputs,p)
    lineage,b1,v1,b2,v2,ind=map(read,paths)
    require(lineage["passed"] and b1["passed"] and b2["passed"] and v1["verified"] and v2["verified"] and ind["passed"],"accepted receipts")
    require(v1["batch"]==inputs[str(paths[1])] and v2["input"]==ind["source_receipt"]==inputs[str(paths[3])]
            and ind["summary_receipt"]==inputs[str(paths[4])],"receipt provenance")
    ref=pd.read_csv(checked("batch_totals.csv",B0,lineage["outputs"],inputs)).set_index(["case","seed"])
    t1=[pd.read_csv(checked(p,B1/"batch",b1["outputs"],inputs)) for p in ("fixed_pair.csv","shared_frames.csv","risk.csv")]
    cars=pd.read_parquet(checked("cars.parquet",B2/"batch",b2["outputs"],inputs))
    return lineage["input_sha256"],ref,*t1,cars


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("stage",choices=("pilot","batch"))
    ap.add_argument("--root",type=Path,default=ROOT)
    ap.add_argument("--workers",type=int,default=2)
    args=ap.parse_args()
    out=args.root/args.stage
    out.mkdir(parents=True,exist_ok=True)
    inputs={}
    ledger,ref,fixed,shared,risk,cars=sources(inputs)
    rows,traces,episodes=[],[],[]
    if args.stage=="batch":
        p=args.root/"pilot"
        receipt=read(p/"receipt.json")
        require(receipt["passed"] and receipt["arms"]==4 and receipt["script"]==sha(Path(__file__)),"pilot gate")
        watch_input(inputs,p/"receipt.json")
        for f,s in receipt["inputs"].items():
            require(watch_input(inputs,Path(f))==s,(f,"pilot input drift"))
        for name,collector in (("accounting.csv",rows),("anchors.csv",traces),("episodes.csv",episodes)):
            collector.append(pd.read_csv(checked(name,p,receipt["outputs"],inputs)))
    def collect(result):
        for data,t,e,i in result:
            rows.append(data)
            traces.append(t)
            episodes.append(pd.DataFrame(e))
            inputs.update(i)
            print(data.iloc[0][["case","seed"]].to_dict(),flush=True)
    seeds=[240] if args.stage=="pilot" else range(241,260)
    jobs=((c,s,ledger,ref.loc[(c,s)],fixed.query('case==@c and seed==@s and tag=="first_edi"'),
           cars.query('case==@c and seed==@s').sort_values("veh")) for s in seeds for c in LABELS)
    if args.stage=="batch" and args.workers>1:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            collect(pool.map(one,jobs))
    else:
        collect(map(one,jobs))
    a,t,e=[pd.concat(x,ignore_index=True) for x in (rows,traces,episodes)]
    p=a[(a.phase==-1)&(a.group=="same_pair")].set_index(["case","seed"]).sort_index()
    q=shared[shared.rule=="same_frame_car_lane_segment_leader"].set_index(["case","seed"]).loc[p.index]
    near(p.edi_diff,q.edi_common_diff,1e-8)
    near(p.exposure_a,q.common_frames*DT,1e-8)
    all_total=a[a.phase==-1].groupby(["case","seed"]).edi_diff.sum()
    prior=risk[risk.block==-1].set_index(["case","seed"]).loc[all_total.index]
    near(all_total,prior.edi_diff,1e-8)
    require(len(p)==(2 if args.stage=="pilot" else 40) and not p.index.has_duplicates,"seed coverage")
    pilot=t.query('case=="main" and seed==240 and kind=="first_edi" and arm=="V2A1"')
    require(len(pilot)==161 and pilot.selected_same_leader.all() and pilot.iloc[-1].follower_speed_change<0
            and pilot.iloc[-1].closing_margin>0 and pilot.iloc[-2].closing_margin<0,"s240 313-314 trace")
    dfs={"accounting.csv":a,"anchors.csv":t,"episodes.csv":e}
    for name,d in dfs.items():
        d.to_csv(out/name,index=False)
    file_write(out/"receipt.json",dict(passed=True,arms=len(p)*2,simulation_runs=0,script=sha(Path(__file__)),
        region_frames=int(round((a[a.phase==-1].exposure_a.sum()+a[a.phase==-1].exposure_v.sum())/DT)),
        anchors=len(t),episodes=len(e),max_anchor_gap_error_m=float(abs(t.gap_error).max()),
        max_edi_residual=float(abs(all_total-prior.edi_diff).max()),inputs=inputs,
        outputs={name:sha(out/name) for name in dfs}))
    print(args.stage,"verified",len(p)*2,"arms",flush=True)


if __name__=="__main__":
    main()
