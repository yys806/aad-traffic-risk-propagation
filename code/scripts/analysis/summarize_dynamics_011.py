"""Paired, common-support, and congestion summaries for Y5.4.2."""
import argparse
from itertools import product
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import TwoSlopeNorm
import numpy as np
import pandas as pd

from dynamics_011 import (
    CUTS, DT, GAP, CLOSE, PHASE, PRIOR, ROOT, SPACE, TAIL, intervals, lead_index, load,
    near, prepare_micro, read, require, sha, tick,
)
from run_controller_007 import file_write

ORDER=[("main","A0"),("main","V2A1"),("delay09","A0"),("delay09","V2A1")]
MINS=(20,100)
STEPS=(400,750,1100,1500)


def boot(values):
    d=np.asarray(values,float)
    d=d[np.isfinite(d)]
    if not len(d):
        return dict(n=0,positive=0,negative=0,mean=np.nan,median=np.nan,lo=np.nan,hi=np.nan)
    res=np.random.default_rng(35011).choice(d,(10000,len(d)),replace=True).mean(axis=1)
    lo,hi=np.quantile(res,[.025,.975])
    return dict(n=len(d),positive=int((d>1e-12).sum()),negative=int((d< -1e-12).sum()),
                mean=float(np.mean(d)),median=float(np.median(d)),lo=lo,hi=hi)


def pair_table(table,group,cols):
    records=[]
    for keys, rows in table.groupby(group,dropna=False):
        tag=dict(zip(group,keys if isinstance(keys,tuple) else (keys,)))
        for k in cols:
            q=rows.pivot(index="seed",columns=["case","arm"],values=k)
            require(list(q.index)==list(range(240,260)), (tag,k,"paired seed reuse"))
            main=q[ORDER[1]]-q[ORDER[0]]
            delay=q[ORDER[3]]-q[ORDER[2]]
            for s in q.index:
                records.append(tag|dict(seed=s,metric=k,main_a=q.loc[s,ORDER[0]],main_v=q.loc[s,ORDER[1]],
                                        delay_a=q.loc[s,ORDER[2]],delay_v=q.loc[s,ORDER[3]],
                                        main=main[s],delay09=delay[s],shift=delay[s]-main[s]))
    return pd.DataFrame(records)


def summarize_pairs(pairs, fields):
    result=[]
    for keys, rows in pairs.groupby(fields):
        tag=dict(zip(fields,keys if isinstance(keys,tuple) else (keys,)))
        for case in ("main","delay09","shift"):
            result.append(tag|dict(contrast=case)|boot(rows[case]))
    return pd.DataFrame(result)


def support(cells,index):
    """Use a common empirical distribution on cells occupied in all four arms.

    Counts are repeated frames, used only for support. Seeds are the inference units.
    An additional minimum count and a source-lane subset are simple sensitivities.
    """
    records,joint=[],[]
    for s,labels in index.groupby("seed"):
        idx=[labels[(labels.case==c)&(labels.arm==a)].index.item() for c,a in ORDER]
        for name,edges,cols in (
            ("by_gap",GAP,[*(f"gt{x}_rate" for x in TAIL),"positive_closing_mean","high_rate","edi_rate"]),
            ("by_close",CLOSE,["gap_lt5_rate","gap_lt10_rate","gap_mean","high_rate","edi_rate"])):
            data=cells[name][idx].reshape(4,36,len(edges),len(cols)+1)
            for rule,lane in (("all",None),("source",0)):
                relevant=data if lane is None else data[:,np.arange(36)//3%3==lane]
                for phase in (-1,0,1,2,3):
                    local=relevant if phase==-1 else relevant[:,phase*(relevant.shape[1]//4):(phase+1)*(relevant.shape[1]//4)]
                    local=local.reshape(4,-1,len(cols)+1)
                    n=local[:,:,0]
                    for count in MINS:
                        m=n.min(axis=0)
                        overlap=m>=count
                        weighted=m[overlap]
                        matched=int(weighted.sum())
                        standardized=np.full((4,len(cols)),np.nan)
                        if matched:
                            standardized=((local[:,overlap,1:]/n[:,overlap,None])*weighted[None,:,None]).sum(axis=1)/matched
                        for j,(case,arm) in enumerate(ORDER):
                            records.append(dict(seed=s,case=case,arm=arm,conditioning=name,
                                lane=rule,phase=phase,min_frames=count,n_common_cells=int(overlap.sum()),
                                frame_weight=matched,n_frames=int(n[j].sum()),
                                common_weight_share=matched/n[j].sum() if n[j].sum() else np.nan,
                                support_share=n[j,overlap].sum()/n[j].sum() if n[j].sum() else np.nan,
                                **dict(zip(cols,standardized[j]))))
        raw=cells["joint"][idx].reshape(4,4,3,3,len(GAP),len(CLOSE),3)
        for phase, g,c in product(range(-1,4),range(len(GAP)),range(len(CLOSE))):
            z=(raw.sum(axis=(1,2,3)) if phase==-1 else raw[:,phase].sum(axis=(1,2)))[:,g,c]
            for (case,arm), r in zip(ORDER,z):
                joint.append(dict(seed=s,case=case,arm=arm,phase=phase,gap_bin=g,close_bin=c,
                               gap_lo=GAP[g],gap_hi=GAP[g+1] if g+1<len(GAP) else np.inf,
                               closing_lo=CLOSE[c],closing_hi=CLOSE[c+1] if c+1<len(CLOSE) else np.inf,
                               exposure=r[0]*.05,high=r[1]*.05,edi=r[2]*.05))
    return pd.DataFrame(records),pd.DataFrame(joint)


def tail_onset(df, distance):
    tails=df["tail"].to_numpy()
    for a,b in intervals(tails>=distance):
        if b-a>=3:
            return float(df["t"].iloc[a]-.5)
    return np.nan


def fit_tail(df,lo,hi):
    block=df[df.t.between(lo,hi,inclusive="left")]
    available=block["tail"].notna() & ~block["tail_censored"] & (block.components==1)
    runs=intervals(available.to_numpy())
    a,b=max(runs,key=lambda ab:ab[1]-ab[0],default=(0,0))
    if b-a<20:
        return np.nan,b-a,np.nan,np.nan,np.nan
    part=block.iloc[a:b]
    t, d = part["t"].to_numpy(),part["tail"].to_numpy()
    slope, intercept=np.polyfit(t,d,1)
    sse=np.sum((d-(intercept+slope*t))**2)
    sst=np.sum((d-d.mean())**2)
    return slope,b-a,t[0],t[-1],float(1-sse/sst) if sst else np.nan


def front_and_clear(df, row):
    # Onset uses the persistent linked-tail envelope, not a selected trajectory.
    x=np.array(STEPS[:3],float)
    t=np.array([row[f"onset_{d}"] for d in x.astype(int)])
    row["envelope_400_1100_speed"]=(x[-1]-x[0])/(t[-1]-t[0]) if (
        np.isfinite(t).all() and np.all(np.diff(t)>0)) else np.nan
    v=df["tail"].to_numpy()
    for d in STEPS:
        sel=np.flatnonzero(v>=d)
        status="not_reached"
        at=np.nan
        if len(sel):
            last=int(sel[-1])
            # Missing connected components never imply a clearance.
            b=last+1
            if b+5<=len(v) and np.all(np.isfinite(v[b:b+5])&(v[b:b+5]<d)):
                status="observed"
                at=float(df["t"].iloc[b]-.5)
            else:
                status="end_censored" if last>=len(v)-5 else "unresolved_after_gap"
        row[f"tail_retreat_{d}"]=at
        row[f"tail_retreat_status_{d}"]=status


def queue_summary(q):
    out=[]
    for keys, part in q.groupby(["seed","case","arm","grid","threshold"]):
        seed,case,arm,grid,threshold=keys
        part=part.sort_values("t")
        require(len(part)==300 and (part.t.diff().iloc[1:]==1).all(),keys)
        row=dict(seed=seed,case=case,arm=arm,grid=grid,threshold=threshold,
                 linked_s=int(part["tail"].notna().sum()),unlinked_s=int((part.unlinked>0).sum()),
                 multiple_s=int((part.components>1).sum()),boundary_censored_s=int(part.tail_censored.sum()),
                 max_tail=float(part["tail"].max()))
        for distance in STEPS:
            row[f"onset_{distance}"]=tail_onset(part,distance)
            row[f"seconds_{distance}"]=int((part["tail"]>=distance).sum())
        for tag, lo,hi in (("formation",40.,140.),("late",160.,300.)):
            slope,n,start,stop,r2=fit_tail(part,lo,hi)
            row.update({f"{tag}_{k}":v for k,v in
                        zip(("slope","n","start","stop","r2"),(slope,n,start,stop,r2))})
        front_and_clear(part,row)
        out.append(row)
    rows=pd.DataFrame(out)
    cols=["linked_s","max_tail","formation_slope","late_slope","envelope_400_1100_speed",
          *(f"{tag}_{x}" for x in STEPS for tag in ("onset","seconds"))]
    return rows,pair_table(rows,["grid","threshold"],cols)


def macro_summary(cube,index):
    band=(SPACE[:-1]>=400)&(SPACE[1:]<=1500)
    output=[]
    for j,r in enumerate(index.itertuples(index=False)):
        for lane,ll in (("all",slice(None)),("source",slice(0,1)),("side",slice(1,None))):
            for p in range(-1,4):
                lo,hi=(int(PHASE[p]-20),int(PHASE[p+1]-20)) if p>=0 else (0,300)
                z=cube[j,lo:hi,ll][:,:,band,:]
                occ,dist,ex,edi=z.sum(axis=(0,1,2))
                area=(hi-lo)*1.1
                output.append(dict(seed=r.seed,case=r.case,arm=r.arm,lane=lane,phase=p,
                                  density=occ/area,flow=dist/area*3.6,speed=dist/occ*3.6,
                                  edi=edi,exposure=ex))
    rows=pd.DataFrame(output)
    pairs=pair_table(rows,["lane","phase"],["density","flow","speed","edi","exposure"])
    # Partition paired EDI shifts by the A0 slow-state mask. Same cells are used for
    # both arms, and a separate column counts unmatched or empty baseline cells.
    states=[]
    for (seed,case), idx in index.groupby(["seed","case"]):
        a=idx[idx.arm=="A0"].index.item()
        b=idx[idx.arm=="V2A1"].index.item()
        base=cube[a,:,0][:,band,:]
        diff=(cube[b,:,0][:,band,3]-base[:,:,3])
        n=base[:,:,0]
        v=np.divide(base[:,:,1],n,where=n>0,out=np.full_like(n,np.nan))
        for cut in CUTS:
            mask=[(n>=.5)&(v<cut),(n>=.5)&(v>=cut),n<.5]
            for phase in range(-1,4):
                lo,hi=(int(PHASE[phase]-20),int(PHASE[phase+1]-20)) if phase>=0 else (0,300)
                co=[float(diff[lo:hi][k[lo:hi]].sum()) for k in mask]
                near(sum(co),diff[lo:hi].sum(),1e-8)
                states.append(dict(seed=seed,case=case,threshold=cut,phase=phase,slow=co[0],
                                   not_slow=co[1],sparse=co[2],source_delta=sum(co)))
    return rows,pairs,pd.DataFrame(states)


def trace_summary(result):
    trace=pd.read_parquet(result/"trace.parquet")
    z=trace[trace.role=="focus"].copy()
    out=[]
    for keys, data in z.groupby(["seed","case","arm","tag"]):
        end=data[data.frame==np.rint(data.anchor/.05)]
        require(len(end)==1,(keys,"anchor uniqueness"))
        focus=end.iloc[0].to_dict()
        prev=data[data.t<=focus["anchor"]]
        switches=prev.origin_candidate.ne(prev.origin_candidate.shift())[1:]
        focus.update(n_origin_switches=int(switches.sum()),n_active_frames=int(prev.active_for_acc.sum()),
                     pre_origin_ids=",".join(str(int(x)) for x in sorted(prev.origin_candidate.dropna().unique())),
                     pre_target_ids=",".join(str(int(x)) for x in sorted(prev.target_candidate.dropna().unique())))
        out.append(focus)
    return pd.DataFrame(out)


def s240_chain(out):
    """Check whether the same local vehicle sequence carries strong or weak speed changes."""
    catalog=read(PRIOR/"batch.json")
    ap=PRIOR/"batch_actions.csv"
    require(sha(ap)==catalog["outputs"][str(ap)],"accepted action ledger")
    acts=pd.read_csv(ap)
    acts=acts[acts.seed==240].set_index(["case","vid"])
    prior=pd.read_csv(PRIOR/"batch_totals.csv").set_index(["case","seed"])
    rows=[]
    fig,axs=plt.subplots(1,2,figsize=(12,4.1),sharey=True,layout="constrained")
    for ax,case in zip(axs,("main","delay09")):
        a,b=(load(case,arm,240,catalog["input_sha256"],{},prior.loc[(case,240)])
             for arm in ("A0","V2A1"))
        for z in (a,b):
            prepare_micro(z)
        lo,hi,marked=tick(30),tick(50),tick(42.45)
        curves=b["v"].astype(float)-a["v"].astype(float)
        for i in range(311,321):
            action=acts.loc[(case,i)] if (case,i) in acts.index else pd.Series(dtype=float)
            for th in (.25,.5,1.):
                above=np.abs(curves[lo:hi+1,i])>=th
                onset=next((lo+l for l,r in intervals(above) if r-l>=round(.5/DT)),None)
                rec=dict(case=case,veh=i,threshold=th,onset_s=onset*DT if onset else np.nan,
                         first_logged_lc=action.get("start_s"),fallback=action.get("fallback_s"),
                         speed_at_42_a=a["v"][marked,i],speed_at_42_v=b["v"][marked,i],
                         signed_diff_at_42=curves[marked,i],
                         diff_at_onset=curves[onset,i] if onset else np.nan)
                for label, z in (("a",a),("v",b)):
                    if onset:
                        idx,active,target,_,_=lead_index(z,onset)
                        rec[f"origin_{label}"]=idx.get_leader(i)
                        rec[f"target_{label}"]=idx.get_leader(i,lane_id=target[i]) if active[i] else None
                rows.append(rec)
            if 313<=i<=318:
                ax.plot(DT*np.arange(lo,hi+1),curves[lo:hi+1,i],label=str(i),lw=1.2)
        ax.axvline(42.45,color="#777777",ls="--",lw=.7)
        ax.axhline(0,color="#555555",lw=.55)
        ax.set(xlabel="Simulation time (s)",title="1.0 s" if case=="main" else "0.9 s")
        ax.legend(ncols=3,fontsize=8)
    axs[0].set_ylabel("V2A1 minus A0 speed (m/s)")
    fig.suptitle("s240 | One local following sequence under both response delays")
    fig.savefig(out/"s240_following_sequence.png",dpi=165)
    plt.close(fig)
    return pd.DataFrame(rows)


def figure(cube,index,q,pairs,out):
    s=240
    fig,axs=plt.subplots(3,2,figsize=(13,11),sharex=True,sharey=True,layout="constrained")
    d=SPACE[1:]
    choose=(d>0)&(d<=2300)
    s240grid=cube[index.seed==s]
    a_diff=np.abs(s240grid[[1,3],:,0,:,3]-s240grid[[0,2],:,0,:,3])
    width=max(.01,float(np.quantile(a_diff[a_diff>0],.98)))
    risk_norm=TwoSlopeNorm(vmin=-width,vcenter=0,vmax=width)
    for j,c in enumerate(("main","delay09")):
        ia=index[(index.seed==s)&(index.case==c)&(index.arm=="A0")].index.item()
        iv=index[(index.seed==s)&(index.case==c)&(index.arm=="V2A1")].index.item()
        a,b=(cube[i,:,0][:,choose,:] for i in (ia,iv))
        for k,m in enumerate((a,b)):
            occ=m[:,:,0]
            v=np.divide(m[:,:,1],occ,where=occ>=.5,out=np.full_like(occ,np.nan))
            ax=axs[k,j]
            img=ax.imshow(v.T,origin="lower",aspect="auto",interpolation="nearest",extent=(20,320,0,2300),
                          vmin=0,vmax=28,cmap="viridis")
            arm=("A0","V2A1")[k]
            qq=q[(q.seed==s)&(q.case==c)&(q.arm==arm)&(q["grid"]=="primary")&(q.threshold==10)]
            ax.plot(qq.t,qq["tail"],c="white",lw=.85,label="tracked queue tail")
            ax.set_title(f"{c} / {arm}: lane 0 speed (m/s)")
            ax.legend(loc="upper left",fontsize=8)
            fig.colorbar(img,ax=ax,shrink=.85)
        diff=b[:,:,3]-a[:,:,3]
        ax=axs[2,j]
        img=ax.imshow(diff.T,origin="lower",aspect="auto",interpolation="nearest",
                      extent=(20,320,0,2300),cmap="RdBu_r",norm=risk_norm)
        for arm,style,color in (("A0","--","#3a3c42"),("V2A1","-","#585b65")):
            qq=q[(q.seed==s)&(q.case==c)&(q.arm==arm)&(q["grid"]=="primary")&(q.threshold==10)]
            ax.plot(qq.t,qq["tail"],c=color,ls=style,lw=.75,label=f"{arm} queue tail")
        ax.legend(loc="upper left",fontsize=8)
        ax.set_title(f"{c}: EDI difference (m/s per cell)")
        fig.colorbar(img,ax=ax,shrink=.85,extend="both")
        ax.set_xlabel("Simulation time (s)")
    for ax in axs.flat:
        for line in (400,750,1100,1500):
            ax.axhline(line,color="#8e9197",ls="--",lw=.45)
        ax.set_ylim(0,2300)
        ax.set_ylabel("Upstream from event anchor (m)")
    fig.suptitle("s240 | Source-lane speed, congestion boundary, and regional risk")
    fig.savefig(out/"speed_queue_risk_s240.png",dpi=165)
    plt.close(fig)
    fig,axs=plt.subplots(3,2,figsize=(12,9),sharex=True,sharey=True,layout="constrained")
    loc=(SPACE[:-1]>=400)&(SPACE[1:]<=1500)
    diff=(s240grid[[1,3]]-s240grid[[0,2]])[:,:,:,loc,0]*20
    cap=max(1.,float(np.quantile(abs(diff),.99)))
    for lane,col in product(range(3),range(2)):
        ax=axs[lane,col]
        p=ax.imshow(diff[col,:,lane].T,origin="lower",aspect="auto",interpolation="nearest",
                    extent=(20,320,400,1500),cmap="RdBu_r",vmin=-cap,vmax=cap)
        if lane==0:
            ax.set_title(("1.0 s","0.9 s")[col])
        ax.set_ylabel(f"Lane {lane} / distance (m)")
        if lane==2:
            ax.set_xlabel("Simulation time (s)")
    fig.colorbar(p,ax=axs.ravel().tolist(),shrink=.78,extend="both",label="V2A1 − A0 (vehicles/km)")
    fig.suptitle("s240 | Density change by lane")
    fig.savefig(out/"s240_density_by_lane.png",dpi=165)
    plt.close(fig)
    # 20 seed contrasts, with no frame-level sampling as independent evidence.
    selected=pairs[(pairs.conditioning=="by_gap")&(pairs.lane=="all")&(pairs.min_frames==20)
                   &(pairs.phase==-1)&pairs.metric.isin(["gt8_rate","gt12_rate"])]
    fig,axs=plt.subplots(1,2,figsize=(12,4),layout="constrained")
    for ax,(metric,rows) in zip(axs,selected.groupby("metric",sort=False)):
        for r in rows.itertuples(index=False):
            flag=r.seed in (245,255)
            ax.plot([1,2],[r.main*100,r.delay09*100],lw=1.1,color="#bc5d25" if flag else "#70839a",
                    alpha=1 if flag else .48,marker="o",ms=3)
            if flag:
                ax.text(2.025,r.delay09*100,str(r.seed),fontsize=7)
        ax.axhline(0,color="#262a30",lw=.6,ls="--")
        ax.set_xticks([1,2],["1.0 s","0.9 s"])
        ax.set(xlim=(.85,2.21),title=f"Closing speed > {metric[2:].split('_')[0]} m/s",ylabel="Message effect (percentage points)")
    fig.suptitle("Same gap, lane, time band, and distance segment distribution")
    fig.savefig(out/"matched_closing_by_seed.png",dpi=165)
    plt.close(fig)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--root",type=Path,default=ROOT)
    args=parser.parse_args()
    result=args.root/"batch"
    out=args.root/"summary"
    out.mkdir(parents=True,exist_ok=True)
    receipt=read(result/"receipt.json")
    require(receipt["passed"] and receipt["arms"]==80 and receipt["simulation_runs"]==0,"batch gate")
    for p,d in receipt["outputs"].items():
        require(sha(result/p)==d,(p,"result hash"))
    idx=pd.read_csv(result/"index.csv")
    require(len(idx)==80 and not idx.duplicated().any(),"index")
    with np.load(result/"cells.npz",allow_pickle=False) as z:
        c,j=support({k:z[k] for k in ("by_gap","by_close","joint")},idx)
    risk=pd.read_csv(result/"risk.csv")
    base=risk[risk.block==-1].set_index(["seed","case"])
    original=pd.read_csv(PRIOR/"batch_totals.csv").set_index(["seed","case"])
    require(base.index.is_unique and set(base.index)==set(original.index),"prior scope")
    near(base.edi_diff,original.loc[base.index,"edi_diff"],1e-8)
    for arm,key in (("A0","a"),("V2A1","v")):
        x=j[(j.phase==-1)&(j.arm==arm)].groupby(["seed","case"])["edi"].sum()
        near(x,base.loc[x.index,f"edi_{key}"],1e-8)
    tail=pd.read_csv(result/"queue.csv")
    que,qpairs=queue_summary(tail)
    with np.load(result/"grids.npz",allow_pickle=False) as z:
        grid=z["values"]
    macro,mpairs,states=macro_summary(grid,idx)
    cond_group=["conditioning","lane","phase","min_frames"]
    pairs_list=[]
    for label,variables in (
        ("by_gap",[*(f"gt{x}_rate" for x in TAIL),"positive_closing_mean","edi_rate","high_rate"]),
        ("by_close",["gap_lt5_rate","gap_lt10_rate","gap_mean","edi_rate","high_rate"])):
        pairs_list.append(pair_table(c[c.conditioning==label],cond_group,variables))
    cpairs=pd.concat(pairs_list,ignore_index=True)
    effects=[]
    corecols=["edi_diff","exposure_diff","high_rate_diff","excess_mean_diff","edi_rate_diff",
              "tet_1_diff","tet_1.5_diff","tet_2_diff","tit_1_diff","tit_1.5_diff","tit_2_diff",
              "exposure_term","exceedance_term","intensity_term"]
    for metric in corecols:
        w=base[metric].unstack("case")
        for s in w.index:
            effects.append(dict(seed=s,metric=metric,main=w.loc[s,"main"],
                                delay09=w.loc[s,"delay09"],shift=w.loc[s,"delay09"]-w.loc[s,"main"]))
    effects=pd.DataFrame(effects)
    m=pd.read_csv(result/"shared_frames.csv")
    effect_tables=[effects]
    for rule, group in m.groupby("rule"):
        for prefix in ("edi_common_diff","edi_outside_diff"):
            w=group.pivot(index="seed",columns="case",values=prefix)
            p=w.assign(shift=w.delay09-w.main,metric=f"{prefix}_{rule}")
            effect_tables.append(p.reset_index())
    effects=pd.concat(effect_tables,ignore_index=True)
    tr=trace_summary(result)
    chain=s240_chain(out)
    counter=base.loc[([245,255],slice(None)),["edi_diff","exposure_diff","high_rate_diff","excess_mean_diff",
                                            "exposure_term","exceedance_term","intensity_term"]].reset_index()
    output={
        "common_support":c,"conditioned_pairs":cpairs,"conditioned_intervals":summarize_pairs(cpairs,cond_group+["metric"]),
        "joint_gap_closing":j,"queue_metrics":que,"queue_pairs":qpairs,
        "queue_intervals":summarize_pairs(qpairs,["grid","threshold","metric"]),
        "traffic_metrics":macro,"traffic_pairs":mpairs,
        "traffic_intervals":summarize_pairs(mpairs,["lane","phase","metric"]),
        "baseline_traffic_state_risk":states,"effects_by_seed":effects,
        "effects_intervals":summarize_pairs(effects,["metric"]),"trace_anchors":tr,"counterexamples":counter,
        "s240_following_sequence":chain,
    }
    for name,table in output.items():
        table.to_csv(out/f"{name}.csv",index=False)
    figure(grid,idx,tail,cpairs,out)
    file_write(out/"verification.json",dict(verified=True,batch=sha(result/"receipt.json"),
        script=sha(Path(__file__)),n_seed=20,n_arms=80,frame_count=receipt["frames"],
        outputs={p.name:sha(p) for p in out.iterdir() if p.suffix in (".png",".csv")}))
    print("Y5.4.2 results verified:",len(output),"tables, 4 figures, 20 four-arm seeds",flush=True)


if __name__=="__main__":
    main()
