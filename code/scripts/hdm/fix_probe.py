"""验证修复：jerk 限幅只施加于有消息的车。

三组，全部 hw=45、N=100、obs=180、seed=0、现协议执行器（tau=0.2/T=0.3）：
  A. (0,0) 无事件无消息 → 应与纯跟驰一致，干净
  B. (1,0) 有事件无消息 → 有风险但不撞
  C. (1,1) 有事件有消息 → 消息车受 jerk 限幅，仍不应撞
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import run_070a_v7_smoke as M
import hdm_core_v3 as V3

HW = 45.0
N = 100
OBS = 180.0
M.V_TARGET = 0.0      # 6 s 刹停（诊断四 B 档）
M.RAMP = 6.0


def probe(arm, event, msg_kind, label):
    M.N_VEH = N
    M.OBSERVE = OBS
    M.HW = HW
    M.SEED = 0
    r = M.run_arm(arm, event=event, msg_kind=msg_kind, verbose=False)
    res = r["res"]
    k_src = int(round(M.WARM / M.DT))
    mg = np.asarray(res["min_gap"], dtype=float)[1:]
    drac = np.asarray(res["max_drac"], dtype=float)[1:]
    n_glob = n_zone = 0
    if event:
        x_src = float(r["record"]["x_src"])
        segs = V3.extract_segments(res, k_src, cars=list(range(1, N)))
        n_glob = len(segs)
        n_zone = len([s for s in segs if x_src - 2000.0 <= s[3] <= x_src])
    verdict = "撞" if mg.min() < 0 else "干净"
    print(f"{label:24s} 最小净距={float(np.nanmin(mg)):8.2f}  "
          f"max_drac={float(np.nanmax(drac)):7.2f}  "
          f"全局段={n_glob:3d} 区内段={n_zone:3d}  "
          f"infeasible={r['hook'].infeasible_steps:3d}  → {verdict}", flush=True)


if __name__ == "__main__":
    which = sys.argv[1]
    if which == "A":
        probe("(0,0)", False, None, "A 无事件无消息")
    elif which == "B":
        probe("(1,0)", True, None, "B 有事件无消息")
    elif which == "C":
        probe("(1,1)", True, "RISK", "C 有事件有消息")
