"""诊断四：75 m 车距下事件太温和，加强事件强度能否造出可测风险。

用法（一次一档）：
  python sev_probe.py <v_target> <ramp> <标签>
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import run_070a_v7_smoke as M
import hdm_core_v3 as V3

V_TARGET = float(sys.argv[1])
RAMP = float(sys.argv[2])
LABEL = sys.argv[3] if len(sys.argv) > 3 else f"{V_TARGET}/{RAMP}"

HW = 75.0
N = 100
OBS = 180.0

M.N_VEH = N
M.OBSERVE = OBS
M.HW = HW
M.SEED = 0
M.V_TARGET = V_TARGET
M.RAMP = RAMP

r = M.run_arm("(1,0)", event=True, msg_kind=None, verbose=False)
res = r["res"]
k_src = int(round(M.WARM / M.DT))
x_src = float(r["record"]["x_src"])
segs = V3.extract_segments(res, k_src, cars=list(range(1, N)))
drac = np.asarray(res["max_drac"], dtype=float)[1:]
mg = np.asarray(res["min_gap"], dtype=float)[1:]
lo, hi = x_src - 2000.0, x_src
n_zone = len([s for s in segs if lo <= s[3] <= hi])

decel = (28.17 - V_TARGET) / RAMP
print(f"{LABEL:20s} 制动{V_TARGET:.0f}m/s/{RAMP:.0f}s (≈{decel:5.1f} m/s²)  "
      f"全局段数={len(segs):3d}  区内段数={n_zone:3d}  "
      f"max_drac={float(np.nanmax(drac)):7.2f}  min_gap={float(np.nanmin(mg)):7.2f}  "
      f"infeasible={r['hook'].infeasible_steps}", flush=True)
