"""Rebuild replay outcomes from trajectories and compare planned and realized actions."""

import argparse
from pathlib import Path
import subprocess

import numpy as np
import pandas as pd

from controller_results_007 import time_risk
from edi_metrics import DRAC_TH, DT, edi_excess, zone_mask
from eta_attribution_009 import ACCEPTED, ANCHOR, DISTANCES, OUT, PERIOD, TIMES, sidecar, same, signed_distance
from risk_crosscheck_003 import event_frames
from run_controller_007 import cached, file_write, hashfile, read
from run_eta_009 import DESIGN, MICRO, RUNS, gate, saved, version

COMPARISONS=[
    ("Count-L3","Count","L3"),
    ("L2-Count","L2","Count"),
    ("Late-Early","Late","Early"),
    ("Inside-Near","Inside","Near"),
    ("Content-L2","Content","L2"),
    ("Adopt-L2","Adopt","L2"),
    ("Early-A0","Early","A0"),
    ("Late-A0","Late","A0"),
    ("Near-A0","Near","A0"),
    ("Inside-A0","Inside","A0"),
    ("Content-A0","Content","A0"),
]


def independent(arm,seed):
    tag=f"{arm}_{seed}"
    row=saved(arm,seed)
    path=RUNS/f"{tag}.npz"
    with np.load(path) as z:
        lanes,raw=z["lane"],z["drac"]
    with np.load(sidecar(path,"_decisions.npz")) as n:
        x,v=n["x64"],n["v64"]
    with np.load(sidecar(path,"_detail.npz")) as detail:
        d=dict(detail)
    f,i,lead,drac,tt,same_tt,bad=[d[k] for k in ("frames","cars","risk_leader","drac","ttc","ttc_same","bad")]
    fixed=zone_mask(x,x[ANCHOR,0],PERIOD)
    fixed[:ANCHOR+1]=False
    fixed[:,0]=False
    f0,i0=np.nonzero(fixed)
    assert np.array_equal(f,f0) and np.array_equal(i,i0)
    assert np.array_equal(raw[f,i],drac.astype("f4"))
    gap=(x[f,lead]-x[f,i])%PERIOD-5.
    closing=v[f,i]-v[f,lead]
    valid=(gap>0)&(closing>0)
    rebuilt=np.divide(closing**2,2*gap,out=np.zeros(len(f)),where=valid)
    same(drac,rebuilt)
    same(np.divide(gap,closing,out=np.full(len(f),np.inf),where=valid),same_tt)
    edi=float(edi_excess(drac).sum()*DT)
    assert abs(edi-row["edi_far"])<0.000051
    exposure=float(len(f)*DT)
    actions=read(sidecar(path,"_actions.json"))
    actual={(o["veh_id"],o["t_start"]) for o in actions["completed_or_started"]}
    history=read(sidecar(path,"_events.json"))
    active=event_frames(history,lanes)
    issued={o["vid"]:o for o in actions["requests"]}
    if not actual and row["n_rx"] and arm in ("Content","Adopt","Count"):
        with np.load(cached(seed)) as base:
            assert np.array_equal(x.astype("f4"),base["x"])
            assert np.array_equal(v.astype("f4"),base["v"])
            assert np.array_equal(lanes,base["lane"])
        if row.get("original_zero_state"):
            proof=row["original_zero_state"]
            assert proof["matches"] and hashfile(OUT/proof["file"])==proof["sha256"]
    if arm in ("Content","Adopt"):
        dx=read(DESIGN)["payload_offset"] if arm=="Content" else 0.
        for who,o in issued.items():
            t=o["t"]
            k=round(t/DT)-1
            distance=(x[399,0]+dx-3.18*(t-20.)-x[k,who])%PERIOD
            same((distance,distance/(v[k,who]+3.18)),(o["D"],o["eta"]),1.e-9)
    minimum_gap=np.inf
    minimum_ttc=np.inf
    current=None
    for e in history:
        if (e["veh_id"],e["t_start"]) not in actual:continue
        who=int(e["veh_id"])
        k=round(e["t_start"]/DT)
        assert e["from_lane"]==lanes[k,who]==0 and e["to_lane"]==1
        assert e["t_start"]+1.e-9>=issued[who]["t"]+1.
        same(e["x_start"],x[k,who])
        if current!=k:
            current=k
            lane_at_start=lanes[k].copy()
            for j,target,_ in active[k]:
                lane_at_start[j]=target
        target=lane_at_start==1
        rel=signed_distance(x[k,target],x[k,who])
        rel_v=v[k,target]-v[k,who]
        behind=(rel<0)&(rel_v>0)
        min_gap=float(np.abs(rel).min())
        min_ttc=float(np.min(-rel[behind]/rel_v[behind],initial=np.inf))
        assert min_gap>=25.-1.e-9 and min_ttc>=8.-1.e-9,(tag,e,min_gap,min_ttc)
        lane_at_start[who]=1
        minimum_gap=min(minimum_gap,min_gap)
        minimum_ttc=min(minimum_ttc,min_ttc)
    weights=edi_excess(drac)
    hits=row["contact"]
    full_edi=float((edi_excess(raw[ANCHOR+1:,1:].astype(float))).sum()*DT)
    # Preserve an exact sum within the fixed corridor and single precision elsewhere.
    full_edi+=edi-float(edi_excess(raw[f,i].astype(float)).sum()*DT)
    zone=sum((400<signed_distance(x[400,0],e["x_start"])<=1500) for e in actions["completed_or_started"])
    tbin=np.searchsorted(TIMES[1:],f*DT,side="right")
    dbin=np.searchsorted(DISTANCES[1:],signed_distance(x[400,0],x[f,i]),side="left")
    phase=np.bincount(tbin,weights=weights*DT,minlength=len(TIMES)-1)
    lane=np.bincount(lanes[f,i],weights=weights*DT,minlength=3)
    distance=np.bincount(dbin,weights=weights*DT,minlength=3)
    for observed in (phase,lane,distance):same(observed.sum(),edi)
    terms={f"phase_{j}":p for j,p in enumerate(phase)}|{f"lane_{j}":p for j,p in enumerate(lane)}
    terms.update({f"band_{j}":p for j,p in enumerate(distance)})
    return dict(arm=arm,seed=seed,edi=edi,full_edi=full_edi,exposure=exposure,
        edi_rate=edi/exposure,valid_gap_edi=float(weights[~bad].sum()*DT),high_time=float((drac>DRAC_TH).sum()*DT),
        uncapped=float(np.maximum(drac-DRAC_TH,0.).sum()*DT),dose=actions["observation"]["impulse_mps"],
        contact=hits,issued=len(issued),started=len(actual),zone=zone,natural=len(history)-len(actual),
        min_safety_gap=minimum_gap,min_safety_ttc=minimum_ttc,**terms,**time_risk(tt,same_tt,exposure))


def combine(stage):
    if stage=="replay_batch":
        from run_eta_batch_009 import records
        rec=records()
    else:
        rec=gate(stage)
    plan=read(DESIGN)
    audited={}
    rows=[]
    for r in rec["rows"]:
        key=(r.get("reused_from",r["arm"]),r["seed"])
        if key not in audited:
            audited[key]=independent(*key)
        rows.append(audited[key] | dict(arm=r["arm"],source_arm=key[0]))
    rebuilt=pd.DataFrame(rows)
    files={}
    def write(name,frame):
        file=OUT/(stage+"_"+name+".csv")
        frame.to_csv(file,index=False)
        files[file.name]=hashfile(file)
    write("outcomes",rebuilt)
    known=pd.read_csv(ACCEPTED/"metrics.csv").query("arm in ['A0','L2','L3']").copy()
    actions=pd.read_csv(ACCEPTED/"actions.csv").rename(
        columns={"zone_starts":"zone","applied":"brake_applied"})
    shared=["seed","arm","issued","started","zone","natural","dose"]
    known=known.merge(actions[shared],on=["arm","seed"],how="left",validate="one_to_one")
    for key in ("issued","started","zone","dose"):
        known.loc[known.arm=="A0",key]=0
    known.loc[known.arm=="A0","natural"]=known.loc[known.arm=="A0","n_lc_events"]
    offline_space=pd.read_csv(OUT/"offline_space.csv").query("pair=='L2-L3'")
    term_names=[]
    for dimension,name in [("tbin","phase"),("dbin","band"),("lane","lane")]:
        split=offline_space.groupby(["seed",dimension])[["edi_eta","edi_open"]].sum().unstack(fill_value=0.)
        for col in range(6 if name=="phase" else 3):
            key=f"{name}_{col}"
            term_names.append(key)
            known.loc[known.arm=="L2",key]=known.loc[known.arm=="L2","seed"].map(split["edi_eta"][col])
            known.loc[known.arm=="L3",key]=known.loc[known.arm=="L3","seed"].map(split["edi_open"][col])
    index=pd.read_csv(ACCEPTED/"index.csv").set_index(["arm","seed"])
    for i in known.index:
        row=known.loc[i]
        path=Path(index.loc[(row.arm,row.seed),"path"])
        with np.load(path) as z:
            raw=z["drac"]
        full=float(edi_excess(raw[401:,1:].astype(float)).sum()*DT)
        if row.arm!="A0":
            with np.load(sidecar(path,"_detail.npz")) as detail:
                full+=row.edi-float(edi_excess(raw[detail["frames"],detail["cars"]].astype(float)).sum()*DT)
        known.loc[i,"full_edi"]=full
    outcomes=pd.concat([rebuilt,known],ignore_index=True).set_index(["arm","seed"],verify_integrity=True)
    cols=["edi","full_edi","edi_rate","valid_gap_edi","exposure","high_time","uncapped","issued",
          "started","zone","natural","dose","contact",*[f"{m}_{tau}" for tau in ("1","1.5","2") for m in ("tet","tit")]]
    pairs=[]
    results=[]
    rng=np.random.default_rng(80091)
    for label,a,b in COMPARISONS:
        if a not in outcomes.index.get_level_values("arm"):continue
        metrics=cols if b=="A0" else cols+term_names
        target=outcomes.loc[a,metrics].join(outcomes.loc[b,metrics],lsuffix="_a",rsuffix="_b",how="inner")
        target=target.assign(contrast=label,left=a,right=b)
        for col in metrics:
            target[col+"_diff"]=target[col+"_a"]-target[col+"_b"]
        if label=="Late-Early":
            assert ((target.started_a==1)&(target.started_b==1)&(target.zone_a==1)&(target.zone_b==1)).all()
        if label=="Inside-Near":
            assert ((target.started_a==1)&(target.started_b==1)&(target.zone_a==1)&(target.zone_b==0)).all()
        if stage=="replay_batch" and (a in MICRO or b in MICRO):
            selected={int(s) for s,item in plan["planned"].items() if (a not in MICRO or a in item["micro"])
                and (b not in MICRO or b in item["micro"])}
            assert set(target.index)==selected
        if stage=="replay_batch" and a in ("Count","Content","Adopt"):
            assert len(target)==20
        pairs.append(target.reset_index())
        for sample,sub in [("all",target),("no_contact",target[(target.contact_a==0)&(target.contact_b==0)])]:
            if sub.empty:continue
            ix=rng.integers(0,len(sub),size=(20000,len(sub)))
            for col in metrics:
                v=sub[col+"_diff"].to_numpy()
                lo,hi=np.quantile(v[ix].mean(axis=1),[.025,.975])
                ratios=(sub[col+"_a"]/sub[col+"_b"].where(sub[col+"_b"]>0)).dropna()
                results.append(dict(contrast=label,sample=sample,metric=col,n=len(v),mean=v.mean(),
                    mean_a=float(sub[col+"_a"].mean()),mean_b=float(sub[col+"_b"].mean()),
                    median=np.median(v),lo=lo,hi=hi,up=int((v>1.e-9).sum()),down=int((v<-1.e-9).sum()),
                    defined_ratios=len(ratios),ratio_median=ratios.median(),contact_seeds=int(((sub.contact_a>0)|(sub.contact_b>0)).sum())))
    write("pairs",pd.concat(pairs,ignore_index=True))
    summary=pd.DataFrame(results)
    write("estimates",summary)
    balance=[]
    original_actions=pd.read_csv(ACCEPTED/"people.csv").set_index(["arm","seed"])
    for r in rec["rows"]:
        if r["arm"]!="Count":continue
        s=r["seed"]
        current=pd.DataFrame(r["starts"]).set_index("vid")
        before=original_actions.loc[("L3",s)].set_index("vid").query("started==True")
        joint=current.join(before[["start_s","dist"]],how="outer",lsuffix="_new",rsuffix="_before")
        both=joint.dropna()
        dt=both.time-both.start_s
        dx=signed_distance(both.dist_new,both.dist_before)
        balance.append(dict(seed=s,n_planned=r["slots"],n_ordered=r["n_orders"],
            count_starts=r["started"],L3_starts=len(before),native_matched=len(both),
            matched_start_same=int((dt.abs()<1.e-8).sum()),matched_dist_close=int((dx.abs()<85).sum()),
            median_abs_time_s=float(dt.abs().median()),median_abs_dist_m=float(dx.abs().median()),
            starts_only_count=int((joint.start_s.isna()&joint.time.notna()).sum()),
            starts_only_open=int((joint.start_s.notna()&joint.time.isna()).sum())))
    if balance:write("quantity_balance",pd.DataFrame(balance))
    file_write(OUT/f"{stage}_results.json",dict(verified=True,stage=stage,version=version(),
        spec=hashfile(DESIGN),script=hashfile(Path(__file__)),files=files,
        phase=hashfile(OUT/f"{stage}.json"),git=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),
        rows=len(rebuilt),n_replay_seeds=rebuilt.seed.nunique()))
    print(summary.query("sample=='all' and metric in ['edi','started','zone']").to_string(index=False),flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=["replay_pilot","replay_contact","replay_batch"])
    combine(parser.parse_args().stage)
