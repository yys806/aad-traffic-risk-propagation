#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.2.5 验证：① 默认关闭时与既有数据逐位一致；② 随机靶向真的改变行为。"""

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]

import sys, os, json
sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import numpy as np
import controller_v7 as C
import run_076_periodic as R
from mobil import MobilParams

_o = C.ControllerConfig
class P(_o):
    def __init__(self, **kw):
        kw["tau_act"]=0.0; kw["T_act"]=R.DT; super().__init__(**kw)
C.ControllerConfig = P
C.ControllerV7.apply_safety = lambda self, vid, control, lead=None: C.SafetyResult(
    u_safe=float(control.u_cmd), status="OK", avoidable=True, min_predicted_gap=float("nan"), reason=None)
MP = MobilParams(a_th=0.2, min_gap_safe=30.0, b_safe=0.01, ttc_min_lc=4.0)
BASE = str(_repo / "dataset/runs/aad-stage1-1201/base16")
OUT = str(_repo / "code/outputs/replay/aad-attrib-1202")
os.makedirs(OUT, exist_ok=True)

def run(seed, offset=0.0, rand=False):
    kw = dict(obs=140.0, L=6000.0, hw=45.0, hw_side=80.0, hold=600.0,
              lane_change=True, lc_skip_mobil=False, mobil_params=MP)
    return R.run_one("11b", seed, controller=True, msg_mode="lanechange",
                     hook_kw={"tau_react":1.0}, msg_x_offset=offset,
                     random_target=rand, random_seed=seed+90000, **kw)

# ① 默认锚点
out, res = run(171)
a = np.asarray(res["hist_x"], dtype=np.float32); b = np.load(os.path.join(BASE,"s171_11b.npz"))["x"]
print("① 默认参数与 base16 逐位一致:", np.array_equal(a, b), "| far=", out.get("edi_far"), "n_lc=", len(res.get("lc_events") or []))

# ② D 臂冒烟
out2, res2 = run(171, rand=True)
print("② 随机靶向: far=", out2.get("edi_far"), "n_lc=", len(res2.get("lc_events") or []),
      "| 收信车数=", len(getattr(res2.get("_hook"), "per_vehicle_rx", ()) or ()))

# ③ C 臂冒烟（向上游 700）
out3, res3 = run(171, offset=-700.0)
print("③ 偏移−700: far=", out3.get("edi_far"), "n_lc=", len(res3.get("lc_events") or []),
      "| 收信车数=", len(getattr(res3.get("_hook"), "per_vehicle_rx", ()) or ()))
