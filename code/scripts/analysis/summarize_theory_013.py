"""Reconcile theory diagnostics against the original joint and spatial ledgers."""
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from edi_metrics import DRAC_CAP, DRAC_TH, zone_mask
from propagation_010 import near, read, require, sha
from run_controller_007 import file_write
from summarize_externality_012 import boot
from theory_013 import B1, B2, CLASSES, DT, FIELDS, K, LAST, PERIOD, ROOT, SUM, factorial, kin


def math_checks():
    # Linear relative acceleration: the integrated and closed-form margins agree.
    t = np.linspace(0,2,401)
    qa = 2.4
    c = 3+qa*t
    g = 30-3*t-qa*t*t/2
    near(g,30-np.r_[0,np.cumsum((c[:-1]+c[1:])*np.diff(t)/2)],1e-12)
    near((kin(g,c)>DRAC_TH),c>np.sqrt(2*DRAC_TH*g),0)
    # Closing doubles while gap doubles, so DRAC doubles. A nonclosing case
    # must not enter the DRAC tail, and a capped case cannot rise further.
    near(kin(20,16)/kin(10,8),2)
    ga,ca,gv,cv=map(np.array,([10,10,1,10],[8,-50,20,10],[20,10,1,20],[16,4,40,8]))
    cterm,gterm,ea,ev=factorial(ga,ca,gv,cv)
    near(cterm+gterm,ev-ea)
    near(ea,[0,0,5.6,1.6])
    near(ev,[3,0,5.6,0])


def paired_joint(path, base):
    j=pd.read_csv(path).query("phase == -1").copy()
    # Respect native closing bins. The inclusive lower-bound convention is
    # documented alongside the independent conditional (>12) statistic.
    j["closing_range"]=pd.cut(j.closing_lo,[-np.inf,8,12,16,np.inf],right=False,
                              labels=["lt8","8to12","12to16","ge16"])
    j.loc[j.closing_lo==-np.inf,"closing_range"]="lt8"
    table=j.groupby(["case","seed","arm","closing_range"],observed=True)[["exposure","high","edi"]].sum().unstack("arm")
    tab=(table.xs("V2A1",axis=1,level=1)-table.xs("A0",axis=1,level=1)).reset_index()
    near(tab.groupby(["case","seed"])[["exposure","high","edi"]].sum().reindex(base.index),
         base[["exposure_diff","high_diff","edi_diff"]],1e-7)
    return tab


def episode_stats(e):
    a=e.groupby(["case","seed","arm","split_leader"]).agg(
        count=("observed_s","size"),high=("observed_s","sum"),max_s=("observed_s","max"),
        mean_s=("observed_s","mean"),edi=("edi","sum"),boundary_count=("window_or_zone_boundary","sum"))
    a["p90_s"]=e.groupby(["case","seed","arm","split_leader"]).observed_s.quantile(.9)
    return a


def threshold_area(inputs, base):
    archives = {}
    for name,digest in inputs.items():
        p=Path(name)
        fields=p.stem.split("_")
        if p.suffix!=".npz" or len(fields)!=2 or fields[0] not in ("A0","V2A1") or not fields[1].isdigit():
            continue
        if p.parent.name not in ("pilot","batch","delay09"):
            continue
        case="delay09" if p.parent.name=="delay09" else "main"
        key=(case,int(fields[1]),fields[0])
        require(key not in archives,key)
        archives[key]=(p,digest)
    require(len(archives)==80,"raw DRAC archive scope")
    threshold=DRAC_TH
    upper=threshold+DRAC_CAP
    rows=[]
    for (case,seed), row in base.iterrows():
        tails=[]
        for arm,suffix in (("A0","a"),("V2A1","v")):
            p,digest=archives[(case,seed,arm)]
            require(sha(p)==digest,(p,"raw DRAC hash"))
            with np.load(p,allow_pickle=False) as f:
                x=f["x"]
                mask=zone_mask(x[K+1:LAST+1,1:],float(x[K,0]),PERIOD)
                d=f["drac"][K+1:LAST+1,1:][mask].astype(float)
            t=np.sort(np.minimum(d[d>threshold],upper))
            near(len(d)*DT,row[f"exposure_{suffix}"],1e-8)
            near(t.size*DT,row[f"high_{suffix}"],1e-8)
            tails.append(t)
        cuts=np.unique(np.r_[threshold,upper,*tails])
        widths=np.diff(cuts)
        aa,vv=[(len(x)-np.searchsorted(x,cuts[:-1],side="right"))*DT for x in tails]
        near(np.dot(aa,widths),row.edi_a,1e-8)
        near(np.dot(vv,widths),row.edi_v,1e-8)
        diff=vv-aa
        pos=float(np.dot(np.maximum(diff,0),widths))
        neg=float(np.dot(np.minimum(diff,0),widths))
        near(pos+neg,row.edi_diff,1e-8)
        rows.append(dict(case=case,seed=seed,threshold_area_positive=pos,threshold_area_negative=neg,
                         threshold_area_net=pos+neg,max_abs_exposure_difference=float(np.max(abs(diff))),
                         integration_intervals=len(widths)))
    return pd.DataFrame(rows).set_index(["case","seed"])


def plot(t, p, path):
    fig,ax=plt.subplots(1,2,figsize=(11.5,4.5),layout="constrained")
    sel=t[(t.seed==240)&(t.follower==313)]
    for (case,arm),z in sel.groupby(["case","arm"]):
        ax[0].plot(z.t,z.closing_margin,label=f'{"1.0" if case=="main" else "0.9"} s {arm}',
                   ls=":" if arm=="A0" else "-")
    ax[0].axhline(0,color="#666666",lw=.7)
    ax[0].set(xlabel="Simulation time (s)",ylabel="Closing-speed margin (m/s)",title="s240, follower 313 and leader 314")
    ax[0].legend(fontsize=8)
    for case,c in (("main","#b35d38"),("delay09","#347593")):
        z=p.xs(case,level="case")
        ax[1].scatter(z.same_pair_edi,z.edi_diff,label=f'{"1.0" if case=="main" else "0.9"} s',color=c,s=24)
        for seed,y in z.iterrows():
            if case=="delay09" and seed in (245,251,255):
                offset={245:(16,16),251:(18,-14),255:(-24,24)}[seed]
                ax[1].annotate(str(seed),(y.same_pair_edi,y.edi_diff),xytext=offset,
                               textcoords="offset points",fontsize=8,ha="center",
                               arrowprops=dict(arrowstyle="-",color="#555555",lw=.6))
    z=[min(p.same_pair_edi.min(),p.edi_diff.min()),max(p.same_pair_edi.max(),p.edi_diff.max())]
    ax[1].plot(z,z,color="#999999",lw=.7,ls="--")
    ax[1].axhline(0,color="#666666",lw=.7)
    ax[1].axvline(0,color="#666666",lw=.7)
    ax[1].set(xlabel="EDI effect on the common-pair subset (m/s)",ylabel="Regional EDI effect (m/s)",
              title="Common pairs recover the mean sign, with exceptions")
    ax[1].legend(fontsize=8)
    fig.savefig(path,dpi=170)
    plt.close(fig)


def main():
    math_checks()
    base=ROOT/"batch"
    out=base/"summary"
    out.mkdir(exist_ok=True)
    r=read(base/"receipt.json")
    require(r["passed"] and r["arms"]==80 and r["simulation_runs"]==0 and r["region_frames"]==31870884,
            "accepted coverage")
    for path,digest in ([(Path(f),s) for f,s in r["inputs"].items() if f.endswith((".csv",".parquet",".json"))]
                        +[(base/f,s) for f,s in r["outputs"].items()]):
        require(sha(path)==digest,(path,"manifest"))
    raw=pd.read_csv(base/"accounting.csv")
    require(len(raw)==40*5*len(CLASSES) and not raw.duplicated(["case","seed","phase","group"]).any(),"spatial registry")
    full=raw[raw.phase==-1].set_index(["case","seed"])
    allsum=full.groupby(level=[0,1])[list(SUM)].sum()
    for k in ("edi","high","exposure"):
        allsum[k+"_diff"]=allsum[k+"_v"]-allsum[k+"_a"]
    src=B1/"summary/joint_gap_closing.csv"
    require(sha(src)==read(B1/"summary/verification.json")["outputs"][src.name],"joint report")
    j=paired_joint(src,allsum)
    pieces=full.pivot(columns="group",values="edi_diff").reindex(allsum.index)
    allsum=allsum.join(pieces.add_suffix("_edi"))
    s=full[full.group=="same_pair"].drop(columns=["phase","group","edi_diff",*SUM])
    allsum=allsum.join(s)
    for arm in ("a","v"):
        allsum[f"common_fraction_{arm}"]=full[full.group=="same_pair"][f"exposure_{arm}"]/allsum[f"exposure_{arm}"]
    allsum=allsum.join(j.pivot(index=["case","seed"],columns="closing_range",values="edi").add_prefix("closing_bin_"))
    allsum["common_remainder"]=allsum.edi_diff-allsum.same_pair_edi
    near(allsum[list(FIELDS[3:])].sum(axis=1),allsum.same_pair_edi,1e-8)
    near(allsum[list(FIELDS[:3])].sum(axis=1),allsum.same_pair_edi,1e-8)
    h=full[full.group=="same_pair"].high_v-full[full.group=="same_pair"].high_a
    near(s.new_exposure_s-s.removed_exposure_s,h,1e-8)

    v2=read(B2/"batch/summary/verification.json")
    hpath=B2/"batch/summary/paired_ledger.csv"
    require(sha(hpath)==v2["outputs"][hpath.name],"spatial report")
    s2=pd.read_csv(hpath)
    compare = (("overall","all","inside","region"),("overall","all","outside","outside"),
               ("overall","all","ring","ring"),("cohort","target_at_event","ring","fixed_cohort_ring"),
               ("cohort","target_at_event","inside","fixed_cohort_inside"),
               ("receipt","not_received","ring","not_received_ring"))
    for scope,group,loc,label in compare:
        allsum[label]=s2.query("scheme==@scope and group==@group and location==@loc").set_index(["case","seed"]).edi_diff
    near(allsum.region,allsum.edi_diff,1e-8)
    near(allsum.region+allsum.outside,allsum.ring,1e-8)

    e=episode_stats(pd.read_csv(base/"episodes.csv"))
    for arm,suffix in (("A0","a"),("V2A1","v")):
        y=e.xs((arm,False),level=("arm","split_leader")).reindex(allsum.index)
        near(y.high,allsum[f"high_{suffix}"],1e-8)
        near(y.edi,allsum[f"edi_{suffix}"],1e-8)
    ep=e.xs("V2A1",level="arm")-e.xs("A0",level="arm")
    ep=ep.add_prefix("episode_")
    allsum=allsum.join(ep.xs(False,level="split_leader"))
    areas=threshold_area(r["inputs"],allsum)
    allsum=allsum.join(areas[["threshold_area_positive","threshold_area_negative"]])
    anchors=pd.read_csv(base/"anchors.csv")
    fixed=anchors[anchors.kind=="first_edi"].groupby(["case","seed","arm"])
    anchor_end=fixed.tail(1).copy()
    anchor_end=anchor_end.merge(fixed.selected_same_leader.agg(["sum","count"]).reset_index(),on=["case","seed","arm"])
    require(len(anchor_end)==80,"anchor completeness")
    bad=int((~anchors.positive_fixed_gap).sum())
    require(anchors.loc[~anchors.positive_fixed_gap,"kinematic_drac"].isna().all(),"unusable fixed-pair rows are missing")
    measures=[*allsum.columns.difference(["edi_a","edi_v","high_a","high_v","exposure_a","exposure_v","region","episode_edi","episode_high"])]
    stats=[]
    for col in measures:
        x=allsum[col].unstack("case")
        for scope,d in (("main",x.main),("delay09",x.delay09),("delay09_minus_main",x.delay09-x.main)):
            stats.append(dict(metric=col,scope=scope)|boot(d))
    tables={"paired_evidence":allsum.reset_index(),"intervals":pd.DataFrame(stats),"by_closing_band":j,
            "threshold_areas":areas.reset_index(),
            "paired_episodes":ep.reset_index(),"anchor_endpoints":anchor_end}
    for name,table in tables.items():
        table.to_csv(out/(name+".csv"),index=False)
    plot(anchors,allsum,out/"motion_and_edi.png")
    file_write(out/"verification.json",dict(verified=True,source=sha(base/"receipt.json"),
        script=sha(Path(__file__)),kinematic_selftest=True,n_pairs=len(allsum),
        fixed_pair_nonpositive_gap_rows=bad,archive_threshold_disagreements=int(s.threshold_flag_differences.sum()),
        max_pair_closure_error_m=r["max_anchor_gap_error_m"],joint_source=sha(src),spatial_source=sha(hpath),
        outputs={p.name:sha(p) for p in [*(out/(name+".csv") for name in tables),out/"motion_and_edi.png"]}))
    print("Verified theory evidence",len(allsum),"pairs and",bad,"invalid fixed-target frame diagnostics",flush=True)


if __name__=="__main__":
    main()
