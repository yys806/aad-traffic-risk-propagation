#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.2.5 快验：B（真实靶向 0-1000）vs D（上游随机 1000-3000），6 种子。"""

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]

import sys, os, json, time
sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import numpy as np
import controller_v7 as C
import run_076_periodic as R
from mobil import MobilParams
_o=C.ControllerConfig
class P(_o):
    def __init__(self,**kw):
        kw["tau_act"]=0.0; kw["T_act"]=R.DT; super().__init__(**kw)
C.ControllerConfig=P
C.ControllerV7.apply_safety=lambda self,vid,control,lead=None: C.SafetyResult(u_safe=float(control.u_cmd),status="OK",avoidable=True,min_predicted_gap=float("nan"),reason=None)
MP=MobilParams(a_th=0.2,min_gap_safe=30.0,b_safe=0.01,ttc_min_lc=4.0)
OUT=str(_repo / "code/outputs/replay/aad-attrib-1202")
kw=dict(obs=140.0,L=6000.0,hw=45.0,hw_side=80.0,hold=600.0,lane_change=True,lc_skip_mobil=False,mobil_params=MP)
arm, s0, s1 = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
jl=os.path.join(OUT,"quick.jsonl")
for s in range(s0,s1+1):
    t=time.time()
    try:
        if arm=="B":
            out,res=R.run_one("11b",s,controller=True,msg_mode="lanechange",hook_kw={"tau_react":1.0},**kw)
        else:
            out,res=R.run_one("11b",s,controller=True,msg_mode="lanechange",hook_kw={"tau_react":1.0},
                              random_target=True,random_seed=s+90000,**kw)
        rec=dict(arm=arm,seed=s,far=out.get("edi_far"),edi=out.get("edi_fixed_anchor"),
                 n_lc=len(res.get("lc_events") or []),contact=out.get("contact_frames"),secs=round(time.time()-t,1))
    except Exception as e:
        rec=dict(arm=arm,seed=s,error=str(e),secs=round(time.time()-t,1))
    open(jl,"a",encoding="utf-8").write(json.dumps(rec,ensure_ascii=False)+"\n")
    print(arm,s,rec.get("far"),flush=True)
print("DONE")
