"""Paired cross-metric comparisons and threshold accounting for Stage I."""
import argparse
import csv
import json
from pathlib import Path

import numpy as np

from edi_metrics import DRAC_TH, DT, edi_excess
from paired_statistics import estimate
from risk_crosscheck_003 import ARMS, TTCS, sha, require, OLD

BANDS = ["lt1", "1to1.5", "1.5to2", "ge2", "nonclosing"]


def table(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def load(path):
    with np.load(path, allow_pickle=False) as z:
        return {k:z[k] for k in z.files}


def tag(th):
    return f"{th:g}"


def reduce_run(z,r):
    d, t, td = z["d"], z["t"], z["td"]
    e = edi_excess(d)
    dd = z["discrete_d"]
    n = len(t)
    ids = dict(arm=r["arm"],seed=r["seed"])
    m = dict(zone=n*DT, closing=np.isfinite(t).sum()*DT, mean_d=d.mean(),
             high=(d>DRAC_TH).sum()*DT, edi=e.sum()*DT,
             tidrac=edi_excess(d,cap=np.inf).sum()*DT,
             discrete_edi=edi_excess(dd).sum()*DT)
    normalized = ["high","edi","tidrac","closing"]
    for th in TTCS:
        k=tag(th)
        m["legacy_"+k] = r["old_counts"][str(th)]*DT
        for variant,key in (("raw","raw"),("discrete","discrete"),("td","same"),
                            ("t","tet"),("hi","tet_min"),("lo","tet_max")):
            m[key+"_"+k] = (z[variant]<th).sum()*DT
        for variant,key in (("td","same_tit"),("t","tit"),("hi","tit_min"),("lo","tit_max")):
            m[key+"_"+k] = np.maximum(th-z[variant],0).sum()*DT
        m["overlap_"+k] = ((t<th)&(d>DRAC_TH)).sum()*DT
        m["only_t_"+k] = ((t<th)&(d<=DRAC_TH)).sum()*DT
        m["only_d_"+k] = ((t>=th)&(d>DRAC_TH)).sum()*DT
        normalized.extend(["tet_"+k,"tit_"+k])
    # The joint diagnostic uses TTC evaluated on the DRAC leader.
    rows=[]
    for view, tv in (("envelope",t),("same",td)):
        ib = np.searchsorted(TTCS,tv,side="right")
        ib[~np.isfinite(tv)] = 4
        for ix,b in enumerate(BANDS):
            sel=ib==ix
            high=sel & (d>DRAC_TH)
            m[view+"_band_"+b] = sel.sum()*DT
            m[view+"_edi_"+b] = e[sel].sum()*DT
            normalized.append(view+"_band_"+b)
            for kind,sub in (("all",sel),("high",high),("rest",sel & ~high)):
                rows.append(dict(**ids,view=view,band=b,group=kind,
                                 seconds=sub.sum()*DT,edi=e[sub].sum()*DT,
                                 dv_seconds=z["dv"][sub].sum()*DT if view=="same" else None,
                                 gap_seconds=z["g"][sub].sum()*DT if view=="same" else None,
                                 tit2=np.maximum(2-tv[sub],0).sum()*DT))
    for name in normalized:
        m[name+"_rate"] = m[name]/m["zone"]
    m["excess"] = m["edi"]/m["high"] if m["high"] else None
    for th in TTCS:
        k=tag(th)
        m["deficit_"+k]=m["tit_"+k]/m["tet_"+k] if m["tet_"+k] else None
    return dict(**ids,**m),rows


def summarize(runs):
    by={(r["seed"],r["arm"]):r for r in runs}
    stats=[]
    for name in list(runs[0])[2:]:
        pairs=[dict(seed=s,a=by[s,"A0"][name],b=by[s,"V2A1"][name],contact_a=0,contact_b=0)
               for s in range(240,260)]
        est=estimate(pairs)
        a,b=(np.array(est["per_seed"][j]) for j in ("a","b"))
        stats.append(dict(metric=name,mean_A=a.mean(),mean_B=b.mean(),
                          diff=est["diff_mean"],diff_lo=est["diff_ci_pct"][0],diff_hi=est["diff_ci_pct"][1],
                          ratio=est["ratio_median"],lo=est["ratio_ci"][0],hi=est["ratio_ci"][1],
                          up=est["n_pos"],down=est["n_neg"],ties=est["n_tie"],
                          n=est["n_paired"],defined=est["n_ratio_defined"]))
    return stats


def main(out):
    receipts = sum([json.loads((out/(s+".json")).read_text(encoding="utf-8"))
                    for s in ("pilot","batch")],[])
    require(len(receipts)==40 and {(r["arm"],r["seed"]) for r in receipts} ==
            {(a,s) for a in ARMS for s in range(240,260)}, "run coverage")
    runs, rows = [],[]
    bins=(np.linspace(0,3,61),np.linspace(0,30,61))
    hist={a:np.zeros((60,60)) for a in ARMS}
    for r in receipts:
        path=out/"frames"/(r["tag"]+".npz")
        require(r["contact"]==0 and r["outside_bounds"]==0 and sha(path)==r["recovered_sha"],r["tag"])
        z=load(path)
        a,b=reduce_run(z,r)
        runs.append(a)
        rows.extend(b)
        hist[r["arm"]]+=np.histogram2d(z["td"],z["dv"],bins=bins)[0]*DT
    table(out/"runs.csv",runs)
    table(out/"joint.csv",rows)
    np.savez(out/"density.npz",t=bins[0],dv=bins[1],**hist)
    stats=summarize(runs)
    table(out/"paired.csv",stats)
    old=json.loads(Path("code/outputs/migrated/sens_1.7.6.json").read_text(encoding="utf-8"))
    by={r["metric"]:r for r in stats}
    for t in TTCS:
        ref=old["ttc"]["ttc_lt_"+str(t)]
        require(abs(by["legacy_"+tag(t)]["ratio"]-ref["median"])<1e-10,("legacy",t))
    for name in ("edi","mean_d","high","high_rate","tidrac","edi_rate",
                 "tet_1","tet_1.5","tet_2","tit_1","tit_1.5","tit_2"):
        print(name, by[name])


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--out",type=Path,required=True)
    main(parser.parse_args().out)
