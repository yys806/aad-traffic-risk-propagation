"""Independently reconcile Y5.4.2 bins against the accepted propagation output."""
import argparse
from pathlib import Path
import platform

import numpy as np
import pandas as pd

from dynamics_011 import COLS, PHASE, PRIOR, ROOT, decompose, geometry, intervals, read, require, sha
from run_controller_007 import file_write
from summarize_dynamics_011 import front_and_clear


def fixtures():
    require(intervals(np.array([0,1,1,0,1],bool))==[(1,3),(4,5)],"interval boundaries")
    require(geometry(np.array([14993.,5.]),0,1)==7.,"periodic bumper gap")
    a,b=np.zeros(11),np.zeros(11)
    a[:3],b[:3]=[100,10,20],[80,4,10]
    part=decompose(a,b)
    require(abs(sum(part[k] for k in ("exposure_term","exceedance_term","intensity_term"))+6)<1e-12,
            "symmetric factor sum")
    for tail,status in (([500.,500.,np.nan,np.nan,np.nan,np.nan,np.nan],"unresolved_after_gap"),
                        ([500.,500.,200.,200.,200.,200.,200.],"observed")):
        row={f"onset_{d}":x for d,x in ((400,50),(750,90),(1100,130),(1500,np.nan))}
        front_and_clear(pd.DataFrame(dict(t=np.arange(7)+20.5,tail=tail)),row)
        require(row["tail_retreat_status_400"]==status and row["envelope_400_1100_speed"]==8.75,
                "linked queue onset and retreat")


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--root",type=Path,default=ROOT)
    args=p.parse_args()
    root=args.root
    batch,summary=root/"batch",root/"summary"
    first,last=read(batch/"receipt.json"),read(summary/"verification.json")
    require(first["passed"] and last["verified"] and first["arms"]==last["n_arms"]==80,"receipt scope")
    require(first["frames"]==last["frame_count"] and last["batch"]==sha(batch/"receipt.json"),
            "receipt lineage")
    for folder,record in ((batch,first),(summary,last)):
        for name,digest in record["outputs"].items():
            require(sha(folder/name)==digest,(folder,name,"changed output"))
    for name,key in (("dynamics_011",first),("summarize_dynamics_011",last)):
        script=Path(__file__).with_name(name+".py")
        require(sha(script)==key["script"],(name,"changed script"))
        compile(script.read_text(encoding="utf-8"),script.name,"exec")
    old=PRIOR/"batch_tiles.csv"
    require(sha(old)==read(PRIOR/"batch.json")["outputs"][str(old)],"prior tiles")
    reference=pd.read_csv(old)
    phase=np.searchsorted(PHASE[1:],reference.end_s,side="left")
    require((phase<4).all() and reference.lane.between(0,2).all(),"prior scope")
    group_by_segment=reference.lower_m.map({400:0,750:1,1100:2})
    require(group_by_segment.notna().all(),"prior segment")
    reference["block"]=(phase*3+reference.lane)*3+group_by_segment
    keys=["seed","case","block"]
    columns=[f"{metric}_{arm}" for metric in COLS for arm in ("a","v")]
    expected=reference.groupby(keys)[columns].sum().sort_index()
    new=pd.read_csv(batch/"risk.csv")
    actual=new[new.block>=0].set_index(keys)[columns].sort_index()
    require(len(expected)==len(actual)==1440 and expected.index.equals(actual.index),
            "same 1440 time/lane/road blocks")
    error=float(np.max(np.abs(expected.to_numpy()-actual.to_numpy())))
    require(error<1e-7,(error,"independent tiled reconciliation"))
    require(new.contact_a.sum()==new.contact_v.sum()==0,"contacts")
    fixtures()
    out=dict(passed=True,prior_tiles=len(reference),matched_bins=len(actual),
             matched_metrics=len(columns),max_abs_difference=error,synthetic_checks=5,
             checked_outputs=len(first["outputs"])+len(last["outputs"]),
             python=platform.python_version(),numpy=np.__version__,pandas=pd.__version__,
             batch_sha=sha(batch/"receipt.json"),summary_sha=sha(summary/"verification.json"),
             verifier_sha=sha(Path(__file__)))
    file_write(root/"independent_checks.json",out)
    print("Risk bins:",len(actual),"metrics:",len(columns),"max abs difference:",error,
          "confirmed outputs:",out["checked_outputs"])


if __name__=="__main__":
    main()
