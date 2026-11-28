"""诊断：挂上控制器后负净距的根因。

假设：执行器滞后（τ_act=0.2 + T_act=0.3）让车比 HDM 晚约 0.5 s 响应，
100 车 45 m 车头距（约 2 s 时距）的队列在扰动下失稳追尾。

三组对照（都挂控制器、都跑 (0,0) 臂、都 N=100 observe=40）：
  1. 关掉滞后（τ_act=0, T_act=极小）—— 若净距转正，说明是滞后
  2. 保留滞后，车头距加到 60 m
  3. 保留滞后，车头距加到 75 m
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import controller_v7 as C
import run_070a_v7_smoke as M


def probe(label, hw, tau, tact, n=100, obs=40.0):
    M.N_VEH = n
    M.OBSERVE = obs
    M.HW = hw
    orig = M._controller

    def patched():
        return C.ControllerV7(
            eligible_vehicles=range(1, n),
            config=C.ControllerConfig(
                factor=0.70, dt=M.DT, tau_act=tau, T_act=tact,
                a_min=-9.0, a_max=1.0, delta_a=0.05,
            ),
        )

    M._controller = patched
    try:
        r = M.run_arm("(0,0)", event=False, msg_kind=None, verbose=False)
    finally:
        M._controller = orig

    mg = np.asarray(r["res"]["min_gap"], dtype=float)
    drac = np.asarray(r["res"]["max_drac"], dtype=float)[1:]
    first_neg = int(np.argmax(mg < 0)) if (mg < 0).any() else None
    print(f"{label:34s} hw={hw:5.1f} tau={tau:.2f} T={tact:.2f}  "
          f"min_gap={mg.min():9.4f}  首次为负={first_neg}  "
          f"max_drac={float(np.nanmax(drac)):8.3f}  "
          f"infeasible={r['hook'].infeasible_steps}")
    return mg.min()


print("=== (0,0) 臂，N=100，observe=40 s ===")
probe("1 无滞后（隔离变量）", 45.0, 0.0, 1e-6)
probe("2 有滞后 车头距 45 m（现状）", 45.0, 0.2, 0.3)
probe("3 有滞后 车头距 60 m", 60.0, 0.2, 0.3)
probe("4 有滞后 车头距 75 m", 75.0, 0.2, 0.3)