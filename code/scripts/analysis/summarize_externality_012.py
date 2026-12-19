"""Reconcile and summarize the paired risk distribution and spillovers."""
import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from externality_012 import CAT, COHORT, DT, HIST, LOC, N, NAMES, PRIOR, ROOT, near, read, require, sha
from run_controller_007 import file_write

METRICS = ("edi", "exposure", "high", "edi_rate", "high_rate", "excess_mean",
           "uncapped", "saturated", "tet_1", "tit_1", "tet_1.5", "tit_1.5", "tet_2", "tit_2",
           "tet_1_rate", "tit_1_rate", "tet_1.5_rate", "tit_1.5_rate", "tet_2_rate", "tit_2_rate")
EPS = 1e-10
BOOT = 20000
SEED = 12012
RX = ("received", "not_received")
OLD = ("rx_completed_lane", "rx_no_completed_lane", "no_rx_completed_lane", "no_rx_no_completed_lane")


def ratio(a,b):
    return float(a/b) if b>0 else np.nan


def finite_stat(values, statistic):
    valid = values[np.isfinite(values)]
    return statistic(valid) if len(valid) else np.nan


def boot(values):
    d=np.asarray(values,float)
    d=d[np.isfinite(d)]
    if not len(d):
        return dict(n=0,positive=0,negative=0,zero=0,mean=np.nan,median=np.nan,lo=np.nan,hi=np.nan)
    estimates=np.random.default_rng(SEED).choice(d,size=(BOOT,len(d)),replace=True).mean(axis=1)
    lo,hi=np.quantile(estimates,[.025,.975])
    return dict(n=len(d),positive=int((d>EPS).sum()),negative=int((d< -EPS).sum()),
                zero=int((abs(d)<=EPS).sum()),mean=float(d.mean()),median=float(np.median(d)),lo=lo,hi=hi)


def statistics(cars,loc):
    pre=f"{loc}_"
    out=dict(n_cars=len(cars))
    for suffix in ("a","v"):
        w={k:float(cars[f"{pre}{k}_{suffix}"].sum()) for k in NAMES}
        w.update(edi_rate=ratio(w["edi"],w["exposure"]),high_rate=ratio(w["high"],w["exposure"]),
                 excess_mean=ratio(w["edi"],w["high"]))
        if w["high"]>0:
            near(w["edi"],w["exposure"]*w["high_rate"]*w["excess_mean"],1e-8)
        else:
            near(w["edi"],0,1e-10)
        for q in (1.,1.5,2.):
            for v in ("tet","tit"):
                k=f"{v}_{q:g}"
                w[f"{k}_rate"]=ratio(w[k],w["exposure"])
        out.update({f"{k}_{suffix}":value for k,value in w.items()})
        out[f"n_valid_{suffix}"]=int((cars[f"{pre}exposure_{suffix}"]>0).sum())
        if loc=="outside":
            for sub in ("near","far"):
                out[f"{sub}_edi_{suffix}"]=float(cars[f"{sub}_edi_{suffix}"].sum())
            near(out[f"near_edi_{suffix}"]+out[f"far_edi_{suffix}"],w["edi"],1e-8)
    out.update({f"{k}_diff":out[f"{k}_v"]-out[f"{k}_a"] for k in METRICS})
    a=cars[f"{pre}exposure_a"].to_numpy()
    v=cars[f"{pre}exposure_v"].to_numpy()
    d=(cars[f"{pre}edi_v"]-cars[f"{pre}edi_a"]).to_numpy()
    mask=(a>0)|(v>0)
    both=(a>0)&(v>0)
    w=d[mask]
    inc=w[w>EPS]
    dec=w[w< -EPS]
    near(inc.sum()+dec.sum(),out["edi_diff"],1e-7)
    a_rate=cars.loc[both,f"{pre}edi_a"].to_numpy()/a[both]
    v_rate=cars.loc[both,f"{pre}edi_v"].to_numpy()/v[both]
    dr=v_rate-a_rate
    out.update(n_either=int(mask.sum()),n_both=int(both.sum()),n_only_a=int(((a>0)&~(v>0)).sum()),
               n_only_v=int(((v>0)&~(a>0)).sum()),n_edi_up=len(inc),n_edi_down=len(dec),
               n_edi_same=len(w)-len(inc)-len(dec),gross_increase=float(inc.sum()),gross_decrease=float(dec.sum()),
               pct_exposed_up=ratio(len(inc),len(w))*100,pct_exposed_down=ratio(len(dec),len(w))*100,
               q50_edi_delta=float(np.median(w)) if len(w) else np.nan,
               q90_edi_delta=float(np.quantile(w,.9)) if len(w) else np.nan,
               q10_edi_delta=float(np.quantile(w,.1)) if len(w) else np.nan,
               per_car_delta=ratio(out["edi_diff"],len(cars)),
               n_rate_up_both=int((dr>EPS).sum()),n_rate_down_both=int((dr< -EPS).sum()),
               pct_rate_up_both=ratio(int((dr>EPS).sum()),len(dr))*100,
               pct_rate_down_both=ratio(int((dr< -EPS).sum()),len(dr))*100,
               edi_ratio=ratio(out["edi_v"],out["edi_a"]))
    return out


def group_rows(c):
    m=c.received
    moved=c.lane_completed
    u=c.cohort=="target_at_event"
    eq=u&(abs(c.inside_exposure_a-c.inside_exposure_v)<=5+1e-10)
    yield "overall","all",c
    for labels,scheme,keys in ((c.cohort,"cohort",COHORT),(c.status,"execution",CAT),
                                (np.where(m,*RX),"receipt",RX),
                                (np.select([m&moved,m&~moved,~m&moved],OLD[:3],default=OLD[3]),
                                 "historical_role",OLD)):
        k=np.asarray(labels)
        require(np.isin(k,keys).all(),scheme)
        for label in keys:
            yield scheme,label,c[k==label]
    for receipt,keep in zip(RX,(m,~m)):
        for k in COHORT:
            yield "receipt_by_cohort",f"{receipt}:{k}",c[keep&(c.cohort==k)]
    yield "cohort_sensitivity","target_equal_dwell",c[eq]


def aggregate(all_cars):
    rows=[]
    for (case,seed),c in all_cars.groupby(["case","seed"],sort=True):
        require(len(c)==N-1 and set(c.veh)==set(range(1,N)),(case,seed))
        for scheme,key,g in group_rows(c):
            for loc in LOC:
                rows.append(dict(case=case,seed=seed,scheme=scheme,group=key,location=loc)|statistics(g,loc))
    return pd.DataFrame(rows)


def reconcile(c, table, old):
    layout=["case","seed","scheme","group"]
    values=[f"{m}_{a}" for m in NAMES for a in ("a","v")]
    u=table.set_index(layout+["location"]).sort_index()
    r,i,o=(u.xs(k,level="location")[values] for k in ("ring","inside","outside"))
    e_space=float(abs(r-i-o).max().max())
    near(r,i+o,1e-7)
    overall=table[table.scheme=="overall"].set_index(["case","seed","location"])
    e_groups={}
    for s in ("cohort","receipt","execution","historical_role","receipt_by_cohort"):
        sums=table[table.scheme==s].groupby(["case","seed","location"])[values+["n_cars"]].sum()
        agree=overall.loc[sums.index,sums.columns]
        near(sums,agree,1e-7)
        e_groups[s]=float(abs(sums-agree).max().max())
    v=overall.xs("inside",level="location")
    for k in values:
        near(v[k],old.loc[v.index,k],1e-7)
    return dict(max_space_residual=e_space,group_residual=e_groups)


def summaries(table):
    rows=[]
    for (case,scheme,group,location),c in table.groupby(["case","scheme","group","location"]):
        counts=["n_cars","n_either","n_both","n_only_a","n_only_v","n_edi_up","n_edi_down","n_edi_same"]
        z=dict(case=case,scheme=scheme,group=group,location=location)|{k:int(c[k].sum()) for k in counts}
        metrics=(*METRICS,"near_edi","far_edi") if location=="outside" else METRICS
        for metric in (*metrics,"per_car_delta","gross_increase","gross_decrease","pct_exposed_up",
                       "pct_exposed_down","pct_rate_up_both","pct_rate_down_both"):
            if metric in metrics:
                a,v=(c[f"{metric}_{suffix}"] for suffix in ("a","v"))
                row=z|dict(metric=metric)|boot(v-a)
                row.update(arm_a=finite_stat(a,np.mean),arm_v=finite_stat(v,np.mean))
            else:
                row=z|dict(metric=metric)|boot(c[metric])
            if metric=="edi":
                row.update(pooled_ratio=ratio(c.edi_v.sum(),c.edi_a.sum()),
                           median_ratio=finite_stat(c.edi_ratio,np.median),defined_ratios=int(c.edi_ratio.notna().sum()))
            rows.append(row)
    return pd.DataFrame(rows)


def shift(table):
    out=[]
    for (scheme,group,location),c in table.groupby(["scheme","group","location"]):
        for name in ("edi","exposure","high","edi_rate","high_rate","excess_mean","tet_2","tit_2"):
            w=c.pivot(index="seed",columns="case",values=f"{name}_diff")
            d=w.delay09-w.main
            out.append(dict(scheme=scheme,group=group,location=location,metric=name)|boot(d))
    return pd.DataFrame(out)


def sign_table(table):
    c=table[table.scheme=="overall"].pivot(index=["case","seed"],columns="location",values="edi_diff")
    require((abs(c.ring-c.inside-c.outside)<1e-7).all(),"paired sign cross-check")
    for scheme,group,stem in (("receipt","not_received","no_rx"),
                              ("cohort","target_at_event","fixed_cohort")):
        part=table[(table.scheme==scheme)&(table.group==group)].pivot(
            index=["case","seed"],columns="location",values="edi_diff")
        c=c.join(part.add_prefix(stem+"_"),validate="one_to_one")
    for k in list(c.columns):
        c[k+"_sign"]=np.select([c[k]>EPS,c[k]< -EPS],["up","down"],default="same")
    return c.reset_index()


def historical(table, compare):
    details=[]
    main=table[table.case=="main"]
    prev=read(HIST/"ledger_1.8.1.json")
    old_keys=list(prev["classes"])
    for a,b in zip(OLD,old_keys):
        g=main[(main.scheme=="historical_role")&(main.group==a)&(main.location=="inside")]
        delta=g.edi_diff.sum()
        details.append(dict(history="1.8.1",group=a,archived=prev["classes"][b],reconstructed=delta,
                            count_archived=prev["counts"][b],count_current=int(g.n_cars.sum()),
                            discrepancy=delta-prev["classes"][b]))
    r=compare.read_text(encoding="utf-8-sig") if compare else ""
    if r:
        saved=read(compare)
        cols={"queue":"d_queue","upstream":"d_up","ring":"d_total"}
        for rule,key in cols.items():
            old=pd.DataFrame(saved["rows"]).set_index("seed")[key]
            if rule=="ring":
                c=main[(main.location=="ring")&(main.scheme=="overall")]
            else:
                grp=COHORT[:2] if rule=="queue" else COHORT[2:]
                c=main[(main.location=="ring")&(main.scheme=="cohort")&main.group.isin(grp)]
            new=c.groupby("seed").edi_diff.sum()
            require(set(new.index)<=set(old.index),"historical transfer compare")
            old=old.loc[new.index]
            details.append(dict(history="1.1.0 (legacy gap mask)",group=rule,archived=old.mean(),
                reconstructed=new.mean(),discrepancy=(new-old).mean(),max_seed_abs=float((new-old).abs().max())))
    return pd.DataFrame(details)


def plots(table, signs, out):
    if len(signs)!=40:
        return
    fig,axes=plt.subplots(2,2,figsize=(12,8.3),layout="constrained")
    colors={"main":"#b35d38","delay09":"#347593"}
    ordered=[("overall","all","inside","Target region"),("overall","all","outside","Outside region"),
             ("overall","all","ring","Whole ring"),("cohort","target_at_event","ring","Fixed cohort, whole ring")]
    role=[("receipt","received","inside","Received / region"),("receipt","not_received","inside","Not received / region"),
          ("receipt","received","ring","Received / ring"),("receipt","not_received","ring","Not received / ring")]
    for ax,seq,title in ((axes[0,0],ordered,"Where the risk changed"),(axes[0,1],role,"Who carried the risk")):
        for c,label,offset in (("main","1.0 s",-.13),("delay09","0.9 s",.13)):
            for n,(scheme,group,loc,name) in enumerate(seq):
                f=table[(table.case==c)&(table.scheme==scheme)&(table.group==group)&(table.location==loc)]
                z=boot(f.edi_diff)
                ax.errorbar(z["mean"],n+offset,xerr=[[z["mean"]-z["lo"]],[z["hi"]-z["mean"]]],
                            fmt="o",ms=5,color=colors[c],capsize=3,label=label if n==0 else None)
        ax.axvline(0,color="#666666",lw=.7)
        ax.set_yticks(range(len(seq)),[x[3] for x in seq])
        ax.invert_yaxis()
        ax.set(xlabel="Paired message effect on EDI (m/s)",title=title)
        ax.legend(fontsize=8)
    for ax,c,title in ((axes[1,0],"main","1.0 s"),(axes[1,1],"delay09","0.9 s")):
        part=signs[signs.case==c]
        ax.scatter(part.inside,part.ring,color=colors[c],s=25,alpha=.82)
        for row in part.itertuples():
            if row.seed in (240,245,255) or (row.inside<0<row.ring):
                ax.annotate(str(row.seed),(row.inside,row.ring),xytext=(3,3),textcoords="offset points",fontsize=7)
        ax.axhline(0,color="#666666",lw=.7)
        ax.axvline(0,color="#666666",lw=.7)
        ax.set(xlabel="Regional EDI effect (m/s)",ylabel="Whole-ring EDI effect (m/s)",title=title)
    fig.savefig(out/"edi_spillover.png",dpi=170)
    plt.close(fig)


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("stage",choices=("pilot","batch"))
    ap.add_argument("--root",type=Path,default=ROOT)
    args=ap.parse_args()
    stage=args.root/args.stage
    out=stage/"summary"
    out.mkdir(parents=True,exist_ok=True)
    receipt=read(stage/"receipt.json")
    n_arms=4 if args.stage=="pilot" else 80
    require(receipt["passed"] and receipt["arms"]==n_arms and receipt["simulation_runs"]==0,
            "valid offline receipt")
    require(receipt["script"]==sha(Path(__file__).with_name("externality_012.py")),"analysis version")
    for file,hash in receipt["outputs"].items():
        require(sha(stage/file)==hash,file)
    raw=pd.read_parquet(stage/"cars.parquet")
    cols=["case","seed","veh"]
    require(len(raw)==receipt["n_vehicle_pairs"]==n_arms//2*(N-1) and not raw.duplicated(cols).any(),
            "vehicle pair registry")
    audit=pd.read_csv(stage/"topology.csv")
    require(len(audit)==n_arms and audit.risk_rows.sum()==receipt["input_frames"]
            and audit.ttc_method.value_counts().to_dict()=={"topology_reconstructed":n_arms//2,
                                                            "native_ttc_checked":n_arms//2},
            "full scope and TTC origins")
    refs=pd.read_csv(PRIOR/"batch_totals.csv").set_index(["case","seed"])
    table=aggregate(raw)
    checks=reconcile(raw,table,refs)
    hfile=HIST/"transfer_account_fixed.json"
    historical_check=historical(table,hfile) if args.stage=="batch" else None
    if args.stage=="batch":
        h=historical_check[historical_check.history=="1.8.1"]
        require(np.array_equal(h.count_archived,h.count_current),"native historical group counts")
        require((abs(h.discrepancy)<3e-4).all(), "historical 1.8.1 grouped EDI not reproduced")
    signs=sign_table(table)
    tables={"paired_ledger":table,"intervals":summaries(table),"delay_effect_change":shift(table),
            "spatial_signs":signs}
    if historical_check is not None:
        tables["historical_compare"]=historical_check
    for name,tab in tables.items():
        tab.to_csv(out/f"{name}.csv",index=False)
    plots(table,signs,out)
    file_write(out/"verification.json",dict(verified=True,arms=n_arms,n_cars=len(raw),bootstrap=BOOT,
        seed=SEED,input=sha(stage/"receipt.json"),script=sha(Path(__file__)),checks=checks,
        history={str(p):sha(p) for p in (HIST/"ledger_1.8.1.json",hfile) if p.exists()} if historical_check is not None else {},
        outputs={p.name:sha(p) for p in [*(out/f"{name}.csv" for name in tables),
                                        *([out/"edi_spillover.png"] if len(signs)==40 else [])]}))
    print(args.stage,n_arms,"arms verified",checks,flush=True)


if __name__=="__main__":
    main()
