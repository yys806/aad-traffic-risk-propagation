#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD 场景修复调参：只改 IDM 的 s0/T，跑无消息基线，看接触与最小净距。

用法：python tune_scene.py <seed> [s0] [T] [tag]
"""
import sys, os, json
sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import numpy as np
import controller_v7 as C
import run_076_periodic as R
import hdm_core_v3 as V
from mobil import MobilParams

seed = int(sys.argv[1])
s0 = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
Tm = float(sys.argv[3]) if len(sys.argv) > 3 else 1.5
tag = sys.argv[4] if len(sys.argv) > 4 else f"s0_{s0}_T_{Tm}"
arm = sys.argv[5] if len(sys.argv) > 5 else "10"
bdec = float(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] not in ("", "x") else None
holdv = float(sys.argv[7]) if len(sys.argv) > 7 else 600.0

V.P.s0 = s0
V.P.T = Tm
if bdec is not None:
    V.P.b = bdec

_o = C.ControllerConfig


class P(_o):
    def __init__(self, **kw):
        kw["tau_act"] = 0.0
        kw["T_act"] = R.DT
        super().__init__(**kw)


C.ControllerConfig = P
C.ControllerV7.apply_safety = lambda self, vid, control, lead=None: C.SafetyResult(
    u_safe=float(control.u_cmd), status="OK", avoidable=True,
    min_predicted_gap=float("nan"), reason=None)

MP = MobilParams(a_th=0.2, min_gap_safe=30.0, b_safe=0.01, ttc_min_lc=4.0)
KW = dict(obs=300.0, L=15000.0, hw=45.0, hw_side=80.0, hold=holdv,
          lane_change=True, controller=True, msg_mode="lanechange",
          hook_kw={"tau_react": 1.0}, lc_skip_mobil=False, mobil_params=MP)

out, res = R.run_one(arm, seed, **KW)
print(json.dumps(dict(tag=tag, seed=seed, s0=s0, T=Tm, arm=arm,
                      edi_far=out.get("edi_far"),
                      contact=out.get("contact_frames"),
                      min_gap=out.get("min_gap"),
                      lane_changes=int((np.diff(np.asarray(res["hist_lane"]), axis=0) != 0).sum())),
                 ensure_ascii=False))
print("DONE")
