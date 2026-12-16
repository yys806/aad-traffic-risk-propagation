"""AAD Stage 1 统一数据底座：32 种子 × 四格（00/01/10/11b）。

一次跑完，供后续所有分析复用：
- H1 两臂对比（10 vs 11b）
- 四格交互 δ_NL（00/01/10/11b）
- 外生波前 t_phys（只用 10 vs 00 配对，逐跳 Δv / 车道分叉）
- 早窗 δ_NL,prephy
- EDI 稳健性（拉格朗日全程、无截断、阈值扫描、P95/P99）

用法：python stage1_unified.py <start> <end>
产物：cache/aad-stage1-1201/s<seed>_<arm>.npz（x/v/lane/lca 逐帧）+ stage1.jsonl（标量）
"""

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]

import json
import os
import sys
import time

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import numpy as np  # noqa: E402
import controller_v7 as C  # noqa: E402
import run_076_periodic as R  # noqa: E402
from mobil import MobilParams  # noqa: E402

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
L = 6000.0
OUTDIR = str(_repo / "code/outputs/replay/aad-verify-1202")
JSONL = os.path.join(OUTDIR, "verify.jsonl")
os.makedirs(OUTDIR, exist_ok=True)

START, END = int(sys.argv[1]), int(sys.argv[2])
ARMS = ("00", "01", "10", "11b")

for seed in range(START, END + 1):
    for arm in ARMS:
        t0 = time.time()
        kw = dict(obs=140.0, L=L, hw=45.0, hw_side=80.0, hold=600.0,
                  lane_change=True, lc_skip_mobil=False, mobil_params=MP)
        try:
            if arm == "11b":
                out, res = R.run_one("11b", seed, controller=True,
                                     msg_mode="lanechange", hook_kw={"tau_react": 1.0}, **kw)
            else:
                out, res = R.run_one(arm, seed, controller=False, **kw)
            np.savez_compressed(
                os.path.join(OUTDIR, f"s{seed}_{arm}.npz"),
                x=np.asarray(res["hist_x"], dtype=np.float32),
                v=np.asarray(res["hist_v"], dtype=np.float32),
                lane=np.asarray(res["hist_lane"], dtype=np.int8),
                lca=np.asarray(res["hist_lc_active"], dtype=bool),
                drac=np.asarray(res["drac"], dtype=np.float32),
            )
            rec = dict(seed=seed, arm=arm,
                       edi=out.get("edi_fixed_anchor"), edi_norm=out.get("edi_norm_fixed_anchor"),
                       edi_far=out.get("edi_far"), edi_far_norm=out.get("edi_far_norm"),
                       edi_near=out.get("edi_near"), edi_near_norm=out.get("edi_near_norm"),
                       contact=out.get("contact_frames"), n_lc=len(res.get("lc_events") or []),
                       min_gap=out.get("min_gap"), max_drac=out.get("max_drac"),
                       zone_car_s=out.get("zone_car_seconds_fixed_anchor"),
                       zone_car_s_far=out.get("zone_car_seconds_far"),
                       secs=round(time.time() - t0, 1))
        except Exception as e:  # noqa: BLE001
            rec = dict(seed=seed, arm=arm, error=f"{type(e).__name__}: {e}",
                       secs=round(time.time() - t0, 1))
        with open(JSONL, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
        print(f"s{seed} {arm} done ({rec['secs']}s)", flush=True)
print("DONE", flush=True)
