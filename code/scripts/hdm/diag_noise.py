"""诊断二：负净距是不是随机噪声驱动的。

同一个场景跑两次，只改 noise 开关：
  A. noise=True（现状）
  B. noise=False（关掉 OU 噪声）

若 B 干净而 A 撞车，说明是司机异质性（每车固定的 ws/wv 抽样）在长时程下把队列揉坏了，
不是执行器滞后本身的错，也不是密度。
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import controller_v7 as C
import run_070a_v7_smoke as M


def probe(label, noise, hw=45.0, n=100, obs=120.0):
    M.N_VEH = n
    M.OBSERVE = obs
    M.HW = hw
    orig = M.run_arm

    # 通过猴子补丁把 noise 传进 V3.run
    import hdm_core_v3 as V3
    real_run = V3.run

    def patched(**kw):
        kw["noise"] = noise
        return real_run(**kw)

    V3.run = patched
    M.V3.run = patched
    try:
        r = M.run_arm("(0,0)", event=False, msg_kind=None, verbose=False)
    finally:
        V3.run = real_run
        M.V3.run = real_run

    mg = np.asarray(r["res"]["min_gap"], dtype=float)[1:]
    worst = int(np.argmin(mg)) + 1
    print(f"{label:26s} noise={str(noise):5s} hw={hw:.0f} min_gap={mg.min():9.4f} "
          f"最差车号={worst} 负净距车数={int((mg<0).sum())} "
          f"infeasible={r['hook'].infeasible_steps}", flush=True)
    return float(mg.min())


print("=== (0,0) 臂，N=100，observe=120 s，hw=45 ===", flush=True)
probe("A 有噪声（现状）", True)
probe("B 无噪声", False)
print("=== 同样两组，hw=60 ===", flush=True)
probe("C 有噪声", True, hw=60.0)
probe("D 无噪声", False, hw=60.0)