"""诊断七：按 Claude 的判断，失稳主因可能是「只看一辆前车」。

HDM 原文的结论是：驾驶员能耐受 1 s 以上反应延迟，靠的是同时观察多辆前车。
我们一直用 n_a=1。测 n_a=1/2/3 在 hw=45、现协议执行器下的基线稳定性。

全部 (0,0) 臂（无事件无消息）、N=100、obs=180、seed=0、现协议 tau=0.2/T=0.3/jerk=2.0。
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import hdm_core_v3 as V3
import controller_v7 as C
import run_070a_v7_smoke as M

HW = 45.0
N = 100
OBS = 180.0


def probe(label, n_a):
    M.N_VEH = N
    M.OBSERVE = OBS
    M.HW = HW
    M.SEED = 0

    # run_arm 里 n_a 写死为 1，这里包一层
    real_run = M.V3.run

    def patched(**kw):
        kw["n_a"] = n_a
        return real_run(**kw)

    M.V3.run = patched
    try:
        r = M.run_arm("(0,0)", event=False, msg_kind=None, verbose=False)
    finally:
        M.V3.run = real_run

    mg = np.asarray(r["res"]["min_gap"], dtype=float)[1:]
    drac = np.asarray(r["res"]["max_drac"], dtype=float)[1:]
    verdict = "撞" if mg.min() < 0 else "干净"
    print(f"{label:22s} n_a={n_a}  最小净距={float(np.nanmin(mg)):9.2f}  "
          f"max_drac={float(np.nanmax(drac)):7.2f}  "
          f"infeasible={r['hook'].infeasible_steps:3d}  → {verdict}", flush=True)


if __name__ == "__main__":
    n = int(sys.argv[1])
    lab = sys.argv[2] if len(sys.argv) > 2 else f"n_a={n}"
    probe(lab, n)
