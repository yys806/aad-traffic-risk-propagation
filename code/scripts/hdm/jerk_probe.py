"""诊断六：到底是执行器滞后还是 jerk 限幅让基线车队失稳。

四个对照，全部 hw=45、N=100、obs=180、(0,0) 臂（无事件无消息）：
  1. 现协议：tau=0.2, T=0.3, jerk=2.0
  2. 快执行但保留 jerk：tau=0.1, T=0.15, jerk=2.0
  3. 保留滞后但关掉 jerk：tau=0.2, T=0.3, jerk=1e6
  4. 两者都放开：tau=0.1, T=0.15, jerk=1e6

若 3 干净而 1、2 都撞 → jerk 限幅是根因。
若 3 仍撞 → 是别的环节（安全层投影本身）。
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import controller_v7 as C
import run_070a_v7_smoke as M

HW = 45.0
N = 100
OBS = 180.0


def probe(label, tau, tact, jerk):
    M.N_VEH = N
    M.OBSERVE = OBS
    M.HW = HW
    M.SEED = 0

    def patched():
        return C.ControllerV7(
            eligible_vehicles=range(1, N),
            config=C.ControllerConfig(
                factor=0.70, dt=M.DT, tau_act=tau, T_act=tact, jerk_max=jerk,
                a_min=-9.0, a_max=1.0, delta_a=0.05,
            ),
        )

    M._controller = patched
    r = M.run_arm("(0,0)", event=False, msg_kind=None, verbose=False)
    mg = np.asarray(r["res"]["min_gap"], dtype=float)[1:]
    drac = np.asarray(r["res"]["max_drac"], dtype=float)[1:]
    verdict = "撞" if mg.min() < 0 else "干净"
    print(f"{label:34s} tau={tau:.2f} T={tact:.2f} jerk={jerk:>8.1f}  "
          f"最小净距={float(np.nanmin(mg)):8.2f}  "
          f"max_drac={float(np.nanmax(drac)):7.2f}  "
          f"infeasible={r['hook'].infeasible_steps:3d}  → {verdict}", flush=True)


print("=== hw=45，(0,0) 基线，只改执行器与 jerk ===", flush=True)
probe("1 现协议 0.2/0.3 + jerk2", 0.20, 0.30, 2.0)
probe("2 快执行 0.1/0.15 + jerk2", 0.10, 0.15, 2.0)
probe("3 现滞后 0.2/0.3 + 关jerk", 0.20, 0.30, 1e6)
probe("4 快执行 + 关jerk", 0.10, 0.15, 1e6)
