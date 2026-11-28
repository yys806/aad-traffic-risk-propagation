"""诊断五：把执行器滞后调到真实水平，车距能否回到 45–60 m。

真实自动驾驶刹车执行约 0.2–0.3 s；协议冻结值是 0.2 s 延迟 + 0.3 s 滞后 = 0.5 s，偏保守。

用法：
  python lag_probe.py <hw> <tau> <T_act> <event:0|1> <标签>

同时报：最小净距（看是否撞车）、全局事件段数、目标区内事件段数。
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import controller_v7 as C
import run_070a_v7_smoke as M
import hdm_core_v3 as V3

HW = float(sys.argv[1])
TAU = float(sys.argv[2])
TACT = float(sys.argv[3])
EVENT = sys.argv[4] == "1"
LABEL = sys.argv[5] if len(sys.argv) > 5 else f"hw{HW:.0f}/tau{TAU}/{TACT}"

N = 100
OBS = 180.0

M.N_VEH = N
M.OBSERVE = OBS
M.HW = HW
M.SEED = 0
M.V_TARGET = 0.0      # 停死 6 s（诊断四里的 B 档）
M.RAMP = 6.0


def patched():
    return C.ControllerV7(
        eligible_vehicles=range(1, N),
        config=C.ControllerConfig(
            factor=0.70, dt=M.DT, tau_act=TAU, T_act=TACT,
            a_min=-9.0, a_max=1.0, delta_a=0.05,
        ),
    )


M._controller = patched

arm = "(1,0)" if EVENT else "(0,0)"
r = M.run_arm(arm, event=EVENT, msg_kind=None, verbose=False)
res = r["res"]
k_src = int(round(M.WARM / M.DT))
mg = np.asarray(res["min_gap"], dtype=float)[1:]
drac = np.asarray(res["max_drac"], dtype=float)[1:]

n_glob = n_zone = 0
if EVENT:
    x_src = float(r["record"]["x_src"])
    segs = V3.extract_segments(res, k_src, cars=list(range(1, N)))
    n_glob = len(segs)
    n_zone = len([s for s in segs if x_src - 2000.0 <= s[3] <= x_src])

print(f"{LABEL:26s} 臂={arm}  tau={TAU:.2f} T={TACT:.2f}  "
      f"最小净距={float(np.nanmin(mg)):8.2f}  "
      f"max_drac={float(np.nanmax(drac)):6.2f}  "
      f"全局段数={n_glob:3d}  区内段数={n_zone:3d}  "
      f"infeasible={r['hook'].infeasible_steps}", flush=True)
