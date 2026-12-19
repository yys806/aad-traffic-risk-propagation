"""Summarize the 0.1.0 analysis and render its reproducible audit figures."""
from pathlib import Path
import json

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import TwoSlopeNorm
from matplotlib.lines import Line2D
import numpy as np
import pandas as pd

from edi_metrics import edi_excess, zone_mask
from propagation_010 import (
    DT, EDGES, FIELDS, K, LAST, OUT, PHYS, PERIOD, REPLAY, TOLS, near, require, signed, tick
)
from run_controller_007 import cached, file_write, hashfile, read

CASE_NAMES={"main":"Main configuration (1.0 s HDM delay)","delay09":"Comparison (0.9 s HDM delay)"}
COLORS={"main":"#a73127","delay09":"#196e9b"}
ETA=REPLAY/"0.0.9"
ORIGIN=REPLAY/"0.0.8"/"origin_guard"


def load_eta():
    receipt=read(ETA/"offline.json")
    scope=read(ORIGIN/"final_checks.json")
    require(receipt["passed"] and receipt["runs"]==80 and scope["verified"],"ETA archive gate")
    def checked(directory,name,expected):
        p=directory/name
        require(hashfile(p)==expected[name], p)
        return pd.read_csv(p)
    tables={k:checked(ETA,f"offline_{k}.csv",receipt["saved"])
            for k in ("actions","phases","space","run_pairs")}
    origin=checked(ORIGIN,"states.csv",scope["artifacts"])
    people=checked(ORIGIN,"people.csv",scope["artifacts"])
    r=tables["run_pairs"].set_index(["seed","pair"])
    for k in ("phases","space"):
        g=tables[k].groupby(["seed","pair"]).edi_diff.sum()
        near(g,r.loc[g.index,"edi_diff"])
    rows=[]
    for pair, group in tables["actions"].groupby("pair"):
        eta,open_=pair.split("-")
        group=group.set_index(["seed","vid"]).sort_index()
        for mode,arm in (("eta",eta),("open",open_)):
            ref=people[people.arm==arm].set_index(["seed","vid"]).sort_index()
            require(group.index.equals(ref.index),arm)
            require(np.array_equal(ref.started,group[f"started_{mode}"]),arm)
            for col in ("t","start_s","cancel_s","order_s","dist"):
                near(ref[col],group[f"{col}_{mode}"])
            st=origin[origin.arm==arm].set_index(["seed","vid","stage"]).sort_index()
            for stage,col in (("rx","t"),("order","order_s"),("start","start_s")):
                z=st.xs(stage,level="stage")
                tt=ref.loc[z.index,col]
                of=1 if stage!="start" else 0
                near(z.k, np.rint(tt/DT)-of)
            rows.append(dict(pair=pair,arm=arm,mode=mode,n_rx=len(ref),n_order=int(ref.issued.sum()),
                             n_start=int(ref.started.sum()),n_start_zone=int(ref.in_zone.sum()),
                             n_cancel=int(ref.revoked.sum()),n_origin_expired=int(ref.origin_expired.sum()),
                             n_active_brake=int(ref.applied.sum())))
    summary=[]
    for pair, ref in r.groupby(level="pair"):
        a=tables["phases"][tables["phases"].pair==pair]
        z=tables["space"][tables["space"].pair==pair]
        near(a.edi_diff.sum(), ref.edi_diff.sum())
        per_seed_t=a[(a.start>=80)&(a.end<=200)].groupby("seed").edi_diff.sum()
        per_seed_x=z[(z.dbin==0)&(z.lane==0)].groupby("seed").edi_diff.sum()
        summary.append(dict(pair=pair,n=len(ref),edi_diff_mean=float(ref.edi_diff.mean()),
                            mean_80_200=float(per_seed_t.mean()),mean_source_near=float(per_seed_x.mean()),
                            mean_source_all=float(z[z.lane==0].groupby("seed").edi_diff.sum().mean()),
                            physical_status="no_matched_reference_for_strategy_comparison"))
    pd.DataFrame(rows).to_csv(OUT/"eta_action_checks.csv",index=False)
    return tables, origin, summary


def check_s240_clocks(clocks, phases):
    p=read(PHYS/"verification.json")
    t=clocks.query('case=="main" and seed==240').iloc[0]
    q=phases.query("arrival_tol_m==0.01").sort_values("segment")
    t0, tp=tick(t.first_zone_direct_s),tick(t.physical_s)
    # Cross-check by independent per-arm slices of original NPZ arrays, without
    # the time-distance bins or the frame aggregation used in propagation_010.
    vals=[]
    snapshots=[]
    event=tick(t.first_edi_positive_s)
    for arm in ("A0","V2A1"):
        path=cached(240,arm)
        with np.load(path,allow_pickle=False) as z:
            x,v,d,lane=[z[k] for k in ("x","v","drac","lane")]
        anchor=float(x[K,0])
        zones=[]
        for lo,hi in ((K+1,t0),(t0,tp),(tp,LAST+1)):
            m=zone_mask(x[lo:hi],anchor,PERIOD); m[:,0]=False
            zones.append([float(edi_excess(d[lo:hi][m]).sum())*DT,int(m.sum())*DT])
        vals.append(zones)
        framep=REPLAY/"0.0.3"/"frames"/path.name
        with np.load(framep,allow_pickle=False) as z:
            j=(z["frame"]==event)
            cars=z["car"][j]
            lead=z["leader"][j]
        rx=zone_mask(x[event],anchor,PERIOD)
        require(np.array_equal(np.flatnonzero(rx),cars),arm)
        for car, ll in zip(cars,lead):
            snapshots.append(dict(arm=arm,t=event*DT,veh=int(car),lane=int(lane[event,car]),
                                  dist=float(signed(anchor,x[event,car])), drac=float(d[event,car]),
                                  leader=int(ll),gap_m=float((float(x[event,ll])-float(x[event,car]))%PERIOD-5),
                                  closing=float(v[event,car])-float(v[event,ll])))
    near(np.array(vals)[:,:,0],q[["edi_a","edi_v"]].values.T)
    near(np.array(vals)[:,:,1],q[["exposure_a","exposure_v"]].values.T)
    df=pd.DataFrame(snapshots)
    ids=set(df[df.drac>3.4].veh)
    df[df.veh.isin(ids)].sort_values(["veh","arm"]).to_csv(OUT/"s240_first_edi_pairs.csv",index=False)
    return dict(phase_sum=float(q.edi_diff.sum()),before_arrival=float(q.iloc[:2].edi_diff.sum()),
                first_frame_over_threshold_car=sorted(ids),
                before_initial_zone_action=float(q.iloc[0].edi_diff),
                thresholds_and_phases=json.loads(phases.to_json(orient="records", double_precision=15)),
                spatial_arrivals=p["subregion_1cm"])


def cover(clocks,totals,tiles,actions):
    good=clocks[(clocks.contact_a==0)&(clocks.contact_v==0)]
    phase_map=[(20.,50.),(50.,80.),(80.,200.),(200.,320.)]
    areas=[]; result={}
    for case,group in good.groupby("case"):
        b=totals[(totals.case==case)&(totals.seed.isin(group.seed))]
        u=tiles[(tiles.case==case)&(tiles.seed.isin(group.seed))]
        acts=actions[(actions.case==case)&(actions.seed.isin(group.seed))]
        near(u.groupby("seed").edi_diff.sum(), b.set_index("seed").edi_diff)
        near(u.groupby("seed").exposure_diff.sum(), b.set_index("seed").exposure_diff)
        for lo,hi in phase_map:
            r=u[(u.start_s>=lo)&(u.end_s<=hi)]
            for (distance,lane),d in r.groupby(["lower_m","lane"]):
                zz=d.groupby("seed")[["edi_diff","tet_2_diff","exposure_diff"]].sum()
                areas.append(dict(case=case,start_s=lo,end_s=hi,lower_m=distance,lane=int(lane),
                                  n=len(zz),**zz.mean().to_dict()))
        result[case]=dict(
          total_n=int((clocks.case==case).sum()),clean_n=len(group),
          excluded_seeds=sorted(set(clocks[clocks.case==case].seed)-set(group.seed)),
          rx_count=int(group.n_rx.sum()),n_fallback=int(group.n_confirmed_fallback.sum()),
          n_requests=int(group.requests_lc.sum()),n_matched=int(group.n_trigger_starts.sum()),
          n_starts_other_origin=int(group.n_starts_other_origin.sum()),
          n_no_zone_action=int(group.first_zone_direct_s.isna().sum()),
          n_first_edi_before_zone_action=int((group.first_edi_any_s < group.first_zone_direct_s).sum()),
          n_first_historical_before_attributed=int((group.first_historical_qualifying_lc_s < group.first_zone_lc_s).sum()),
          n_region_clock=int((group.physical_status=="observed").sum()),
          first_edi_median=float(group.first_edi_any_s.median()),
          first_zone_lc_median=float(group.first_zone_lc_s.median()),
          first_frame_population_median_s=float(group.first_edi_any_s.median()),
          first_edi_no_earlier_than_50=int((group.first_edi_any_s>=50).sum()),
          early80_diff_mean=float(group.pre80_edi.mean()),
          edi_positive=b[b.edi_diff>0].seed.astype(int).tolist(),
          edi_negative=b[b.edi_diff<0].seed.astype(int).tolist(),
          action_unresolved_count=int((acts.status=="logged_no_matched_start").sum()),
          fallback_unresolved_count=int((acts.status=="fallback_logged_only").sum()),
          phases=[dict(lo=lo,hi=hi,average_edi_diff=float(u[(u.start_s>=lo)&(u.end_s<=hi)]
                        .groupby("seed").edi_diff.sum().mean())) for lo,hi in phase_map],
          space=[dict(lo=float(lo),lane=int(lane),average_edi_diff=float(chunk.groupby("seed").edi_diff.sum().mean()))
                 for (lo,lane),chunk in u.groupby(["lower_m","lane"])])
    pd.DataFrame(areas).to_csv(OUT/"time_distance_summary.csv",index=False)
    return result


def onset_checks(clocks, tiles):
    w = clocks.pivot(index="seed",columns="case",values=["first_zone_lc_s","first_edi_any_s","first_tet_2_any_s"])
    pairs=[]
    for metric in w.columns.levels[0]:
        lag=w[metric]["delay09"]-w[metric]["main"]
        for seed in w.index:
            pairs.append(dict(seed=int(seed),clock=metric,main_s=w[metric]["main"].loc[seed],
                              delay09_s=w[metric]["delay09"].loc[seed],lag_s=lag.loc[seed]))
    a=pd.DataFrame(pairs)
    a.to_csv(OUT/"paired_clock_differences.csv",index=False)
    b=[]
    for (case, distance), s in tiles[tiles.lane==0].groupby(["case","lower_m"]):
        for sign, sub in (("any",s[s.edi_diff.abs()>1e-9]),("positive",s[s.edi_diff>1e-9]),
                          ("negative",s[s.edi_diff < -1e-9])):
            onset=sub.groupby("seed").end_s.min().reindex(sorted(s.seed.unique()))
            b.extend(dict(seed=int(seed),case=case,lower_m=distance,sign=sign,first_bin_end_s=t)
                     for seed,t in onset.items())
    pd.DataFrame(b).to_csv(OUT/"distance_onsets.csv",index=False)
    return {metric:dict(n=len(s),median=float(s.lag_s.median()),lo=float(s.lag_s.min()),
                       hi=float(s.lag_s.max()),later=int((s.lag_s>1e-8).sum()),
                       earlier=int((s.lag_s<-1e-8).sum())) for metric,s in a.groupby("clock")}


def figures(clocks,tiles,actions):
    full=plt.subplots(2,3,figsize=(13,6.2),layout="constrained")
    fig,ax=full
    good=clocks[(clocks.contact_a==0)&(clocks.contact_v==0)]
    chosen=tiles.merge(good[["case","seed"]],on=["case","seed"])
    m=chosen.groupby(["case","lane","lower_m","end_s"]).edi_diff.mean()
    max_abs=float(m.abs().max())
    norm=TwoSlopeNorm(vmin=-max_abs,vcenter=0,vmax=max_abs)
    tlim=np.arange(20,321,5)
    for j,case in enumerate(CASE_NAMES):
        for lane in range(3):
            a=ax[j,lane]
            g=m.loc[case,lane].unstack("end_s").reindex(index=EDGES[:-1],columns=tlim[1:])
            img=a.pcolormesh(tlim,EDGES,g.values,cmap="RdBu_r",norm=norm)
            a.set_title(f"Lane {lane}" + (" (source)" if lane==0 else ""))
            a.set_xlabel("Simulation time (s)")
            a.set_yticks(EDGES)
            if lane==0:
                a.set_ylabel(CASE_NAMES[case]+"\nUpstream distance (m)")
    fig.suptitle("Paired EDI difference, V2A1 minus A0 | 5 s windows",fontsize=15)
    fig.colorbar(img,ax=ax.ravel().tolist(),label="Mean difference per cell (m/s)")
    fig.savefig(OUT/"risk_time_space.png",dpi=170)
    plt.close(fig)
    fig, ax=plt.subplots(2,2,figsize=(12,7),layout="constrained",width_ratios=(1,1.12))
    phys=read(PHYS/"verification.json")
    with np.load(OUT/"batch_curves.npz",allow_pickle=False) as z:
        raw=z["values"]
        label=z["cases"]
        seeds=z["seeds"]
    timeline=clocks.query('case=="main" and seed==240').iloc[0]
    s240=tiles.query('seed==240 and case=="main"').groupby(["lower_m","end_s"]).edi_diff.sum().unstack()
    a=ax[0,0]
    sc=float(np.max(np.abs(s240.values)))
    img=a.pcolormesh(tlim,EDGES,s240.values,cmap="RdBu_r",norm=TwoSlopeNorm(vmin=-sc,vcenter=0,vmax=sc))
    p=actions.query('case=="main" and seed==240')
    rx=p[p.rx_dist.between(400.,1500.,inclusive="right")]
    a.scatter(rx.rx_s,rx.rx_dist,s=16,marker="|",color="#28465d",zorder=4)
    a.scatter(p.request_s,p.request_dist,s=11,marker=".",color="#696969",alpha=.7,zorder=4)
    on=p[p.start_s.notna()]
    a.scatter(on.start_s,on.start_dist,s=22,marker="^",color="#744482",zorder=5)
    reached=[r for r in phys["subregion_1cm"] if r["lane"]==0 and not r["censored"]]
    a.scatter([r["t"] for r in reached],[r["dist"] for r in reached],s=30,
              marker="D",facecolor="#06958d",edgecolor="black",linewidth=.5,zorder=6)
    a.set(xlim=(18,200),ylim=(400,1500),yticks=EDGES,title="s240 | message, action and physical detection",
          xlabel="Simulation time (s)",ylabel="Upstream distance (m)")
    a.legend(handles=[Line2D([],[],marker=k,color=c,linestyle="None",label=l) for k,c,l in
                  [("|","#28465d","Receipt"),(".","#696969","Request"),("^","#744482","Triggered lane change"),
                   ("D","#06958d","1 cm detection in source lane")]],loc="upper right",fontsize=7)
    fig.colorbar(img,ax=a,label="EDI difference (m/s per 5 s)")
    a=ax[0,1]
    for case in CASE_NAMES:
        idx=np.flatnonzero((label==case)&(seeds==240))[0]
        s=np.cumsum(raw[idx,1,:,1]-raw[idx,0,:,1])
        a.plot(np.arange(len(s))*DT,s,color=COLORS[case],label=CASE_NAMES[case])
    a.axvline(timeline.physical_s,c="#06958d",linestyle="--",lw=1.2,label="1 cm detection (main only)")
    a.axvline(timeline.first_zone_direct_s,c="#744482",ls=":",lw=1.25,label="First regional trigger (main)")
    a.set(xlim=(20,320),title="s240 | cumulative paired EDI",xlabel="Simulation time (s)",ylabel="Difference (m/s)")
    a.legend(loc="upper left",fontsize=7)
    for k,(ax2,metric) in enumerate(zip(ax[1,:],("edi","tet_2"))):
        i=FIELDS.index(metric)
        for case in CASE_NAMES:
            ids=good[good.case==case].seed.to_numpy()
            v=raw[(label==case)&np.isin(seeds,ids)]
            y=np.cumsum(v[:,1,:,i]-v[:,0,:,i],axis=1)
            plot=ax2.plot(np.arange(y.shape[1])*DT,y.mean(axis=0),c=COLORS[case],label=f"{CASE_NAMES[case]} (n={len(y)})")
            lo,hi=np.quantile(y,[.25,.75],axis=0)
            ax2.fill_between(np.arange(y.shape[1])*DT,lo,hi,color=plot[0].get_color(),alpha=.13,linewidth=0)
        ax2.axhline(0,c="#666666",lw=.7)
        ax2.set(xlim=(20,320),title="All pairs | "+("EDI" if k==0 else "TET at 2 s"),
                xlabel="Simulation time (s)",ylabel="Mean difference ("+("m/s" if k==0 else "veh s")+")")
        ax2.legend(loc="best",fontsize=7)
    fig.suptitle("Event timing and paired risk | shading shows across-seed IQR",fontsize=14)
    fig.savefig(OUT/"arrival_and_risk.png",dpi=180)
    plt.close(fig)


def main():
    inputs=read(OUT/"batch.json")
    require(inputs["passed"] and inputs["n_seeds"]==20 and inputs["n_physical"]==1,"batch")
    for p,h in inputs["outputs"].items():
        require(hashfile(Path(p))==h,p)
    clocks, totals, tiles, actions, phases=(pd.read_csv(OUT/f"batch_{k}.csv") for k in
                                            ("clocks","totals","tiles","actions","physical_phases"))
    _, _, eta=load_eta()
    s240=check_s240_clocks(clocks,phases)
    main_summary=cover(clocks,totals,tiles,actions)
    timing=onset_checks(clocks,tiles)
    figures(clocks,tiles,actions)
    file_write(OUT/"results.json",dict(verified=True,matched_arrival_only_seed=240,
                   s240=s240,main_summary=main_summary,timing=timing,eta=eta,historical=inputs["historical"],
                   outputs={p:hashfile(OUT/p) for p in ("risk_time_space.png","arrival_and_risk.png",
                       "eta_action_checks.csv","time_distance_summary.csv","s240_first_edi_pairs.csv",
                       "paired_clock_differences.csv","distance_onsets.csv")},
                   batch_sha=hashfile(OUT/"batch.json"),script_sha=hashfile(Path(__file__))))
    print("Checked closure, archive fingerprints and graphics.",flush=True)


if __name__=="__main__":
    main()
