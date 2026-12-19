"""Separate realized braking dose into command exposure, HDM and ceiling terms."""

from pathlib import Path
import numpy as np
import pandas as pd

from eta_attribution_009 import ACCEPTED, OUT, SEEDS, VEHICLES, sidecar, same
from run_controller_007 import DT, file_write, hashfile, read


def requests(path):
    with np.load(path) as d:
        f,i,h,m,a=[d[k] for k in ("request_frame","request_vid","a_hdm","a_msg","a_exec")]
    key=f.astype(np.int64)*VEHICLES+i
    assert len(np.unique(key))==len(key)
    same(a,np.minimum(h,m),1.e-12)
    return pd.DataFrame(dict(key=key,frame=f,vid=i,hdm=h,ceiling=m,dose=np.where(h-a>1.e-12,(h-a)*DT,0.))).set_index("key")


def components(left,right):
    shared=left.join(right,lsuffix="_eta",rsuffix="_open",how="inner")
    only_eta=left.loc[~left.index.isin(shared.index)]
    only_open=right.loc[~right.index.isin(shared.index)]
    def f(h,m):
        imbalance=h-m
        return np.where(imbalance>1.e-12,imbalance*DT,0.)
    hh,mh=shared.hdm_eta,shared.ceiling_eta
    hl,ml=shared.hdm_open,shared.ceiling_open
    y11,y10,y01,y00=f(hh,mh),f(hh,ml),f(hl,mh),f(hl,ml)
    shared["hdm_component"]=(y10-y00+y11-y01)/2
    shared["ceiling_component"]=(y01-y00+y11-y10)/2
    same(shared.hdm_component+shared.ceiling_component,shared.dose_eta-shared.dose_open,1.e-12)
    return shared,only_eta,only_open


def main():
    offline=read(OUT/"offline.json")
    assert offline["passed"] and offline["runs"]==80
    idx=pd.read_csv(ACCEPTED/"index.csv").set_index(["arm","seed"])
    p=pd.read_csv(ACCEPTED/"people.csv").set_index(["arm","seed"])
    before=pd.read_csv(OUT/"offline_run_pairs.csv").query("pair=='B1L2-B1L3'").set_index("seed")
    summaries,persons,earliest=[],[],[]
    for seed in SEEDS:
        def read_arm(a):
            source=sidecar(Path(idx.loc[(a,seed),"path"]),"_detail.npz")
            assert hashfile(source)==offline["inputs"][str(source)]
            return requests(source)
        left,right=read_arm("B1L2"),read_arm("B1L3")
        s,l,r=components(left,right)
        start_l=p.loc[("B1L2",seed)].set_index("vid").start_s
        start_r=p.loc[("B1L3",seed)].set_index("vid").start_s
        same(left.dose.sum(),before.loc[seed,"dose_eta"])
        same(right.dose.sum(),before.loc[seed,"dose_open"])
        delta=left.dose.sum()-right.dose.sum()
        values=dict(native_hdm=float(s.hdm_component.sum()),message_ceiling=float(s.ceiling_component.sum()),
            exclusive_eta=float(l.dose.sum()),exclusive_open=-float(r.dose.sum()))
        same(sum(values.values()),delta)
        merged=left.join(right,lsuffix="_eta",rsuffix="_open",how="outer")
        merged["dose_diff"]=merged.dose_eta.fillna(0.)-merged.dose_open.fillna(0.)
        merged["frame"]=merged.frame_eta.combine_first(merged.frame_open).astype(int)
        merged["vid"]=merged.vid_eta.combine_first(merged.vid_open).astype(int)
        first=merged[merged.dose_diff.abs()>1.e-10].frame.min()
        for e in merged[(merged.frame==first)&(merged.dose_diff.abs()>1.e-10)].itertuples():
            earliest.append(dict(seed=seed,time=e.frame*DT,vid=e.vid,dose_shift=e.dose_diff,
                eta_start=start_l[e.vid],open_start=start_r[e.vid],
                hdm_eta=e.hdm_eta,hdm_open=e.hdm_open,ceiling_eta=e.ceiling_eta,ceiling_open=e.ceiling_open,
                first_network_start_eta=start_l.min(),first_network_start_open=start_r.min()))
        for i,g in merged.groupby("vid"):
            persons.append(dict(seed=seed,vid=i,eta_start=start_l[i],open_start=start_r[i],
                dose_eta=g.dose_eta.sum(),dose_open=g.dose_open.sum(),dose_diff=g.dose_diff.sum()))
        summaries.append(dict(seed=seed,delta=delta,joint_frame=len(s),only_eta_frame=len(l),
            only_open_frame=len(r),**values))
    summary=pd.DataFrame(summaries)
    files={}
    for name,tab in [("feedback_pairs",summary),("feedback_people",pd.DataFrame(persons)),
                     ("feedback_first_frames",pd.DataFrame(earliest))]:
        out=OUT/f"{name}.csv"
        tab.to_csv(out,index=False)
        files[out.name]=hashfile(out)
    boot=np.random.default_rng(8010).integers(0,len(summary),size=(20000,len(summary)))
    estimate=[]
    for key in summary.columns:
        if key=="seed":continue
        v=summary[key].to_numpy()
        lo,hi=np.quantile(v[boot].mean(axis=1),[.025,.975])
        estimate.append(dict(metric=key,mean=float(v.mean()),lo=float(lo),hi=float(hi)))
    file_write(OUT/"feedback.json",dict(passed=True,source=hashfile(OUT/"offline.json"),files=files,
        script=hashfile(Path(__file__)),estimates=estimate))
    print(pd.DataFrame(estimate).to_string(index=False))


if __name__=="__main__":
    main()
