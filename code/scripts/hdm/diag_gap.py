"""诊断：100 车场景的负净距是哪来的。

三组对照，都不挂控制器（纯 HDM + 可选换道）：
  A. N=100 换道关
  B. N=100 换道开
  C. N=30  换道开（已知不撞，作对照）
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import hdm_core_v3 as V3


def probe(label, **kw):
    r = V3.run(**kw)
    mg = np.asarray(r["min_gap"], dtype=float)
    k = int(np.argmin(mg))
    print(f"{label:28s} min_gap={mg.min():9.4f} 首次为负的帧={int(np.argmax(mg < 0)) if (mg < 0).any() else '无'}"
          f"  max_drac={float(np.nanmax(np.asarray(r['max_drac'], dtype=float)[1:])):9.3f}"
          f"  lc={len(r.get('lc_events') or [])}")
    return r


BASE = dict(hw=45.0, n_a=1, Tprime=1.0, seed=0, ramp=6.0, warm=20.0,
            observe=60.0, noise=True, bmax=9.0, x0=2000.0, n_lanes=3,
            fixed_vehicles=(0,))

print("=== 无事件（v_target=None），纯跟驰 ===")
probe("A N=100 换道关", N=100, enable_lane_change=False, **BASE)
probe("B N=100 换道开", N=100, enable_lane_change=True, **BASE)
probe("C N=30  换道开", N=30, enable_lane_change=True, **BASE)

print("\n=== 有事件（v_target=3.0）===")
probe("D N=100 换道关 有事件", N=100, v_target=3.0, enable_lane_change=False, **BASE)
probe("E N=100 换道开 有事件", N=100, v_target=3.0, enable_lane_change=True, **BASE)