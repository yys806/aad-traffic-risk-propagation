#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.2.5 诊断：四臂同表（A 无消息 / B 真实 0-1000 / Bout 区外确定 1500-2500 / D 区外随机）
用法：python diagnose_arms.py <arm> <s0> <s1>
"""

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
jl=os.path.join(OUT,"diag.jsonl")
for s in range(s0,s1+1):
    t=time.time()
    try:
        if arm=="A":
            out,res=R.run_one("10",s,controller=False,**kw)
        elif arm=="B":
            out,res=R.run_one("11b",s,controller=True,msg_mode="lanechange",hook_kw={"tau_react":1.0},**kw)
        elif arm=="Bout":
            out,res=R.run_one("11b",s,controller=True,msg_mode="lanechange",hook_kw={"tau_react":1.0},
                              msg_lo=1500.0, msg_hi=2500.0, **kw)
        else:
            out,res=R.run_one("11b",s,controller=True,msg_mode="lanechange",hook_kw={"tau_react":1.0},
                              random_target=True,random_seed=s+90000,**kw)
        np.savez_compressed(os.path.join(OUT,f"diag_{arm}_{s}.npz"),
                            x=np.asarray(res["hist_x"],dtype=np.float32),
                            v=np.asarray(res["hist_v"],dtype=np.float32),
                            lane=np.asarray(res["hist_lane"],dtype=np.int8),
                            drac=np.asarray(res["drac"],dtype=np.float32))
        rec=dict(arm=arm,seed=s,edi=out.get("edi_fixed_anchor"),edi_far=out.get("edi_far"),
                 edi_near=out.get("edi_near"),n_lc=len(res.get("lc_events") or []),
                 contact=out.get("contact_frames"),secs=round(time.time()-t,1))
    except Exception as e:
        rec=dict(arm=arm,seed=s,error=str(e),secs=round(time.time()-t,1))
    open(jl,"a",encoding="utf-8").write(json.dumps(rec,ensure_ascii=False)+"\n")
    print(arm,s,rec.get("edi_far"),rec.get("n_lc"),flush=True)
print("DONE")
