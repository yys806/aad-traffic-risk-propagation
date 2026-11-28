"""诊断：找出净距为负的那辆车，并定位它最差的那一帧。

注意：res["min_gap"] 是**每辆车**的历史最小净距（长度 = 车数），不是每帧。
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_076_periodic as R  # noqa: E402

seed = int(sys.argv[1]) if len(sys.argv) > 1 else 4
hw = float(sys.argv[2]) if len(sys.argv) > 2 else 50.0
L = 6000.0

out, res = R.run_one("00", seed, obs=140.0, L=L, hw=hw, lane_change=False)
hx = np.asarray(res["hist_x"], dtype=float)
hv = np.asarray(res["hist_v"], dtype=float)
hl = np.asarray(res["hist_lane"], dtype=int)
dt = float(res.get("dt", 0.05))
per_car = np.asarray(res["min_gap"], dtype=float)

bad = np.where(np.isfinite(per_car) & (per_car < 0))[0]
print(f"seed={seed} hw={hw} N={hx.shape[1]} 负净距车辆数={len(bad)}")
if len(bad) == 0:
    print("无负净距")
    raise SystemExit(0)
print("  最差 5 辆:", [(int(i), round(float(per_car[i]), 3)) for i in bad[np.argsort(per_car[bad])[:5]]])

vid = int(bad[np.argmin(per_car[bad])])
print(f"\n追踪车 #{vid}（lane0={hl[0, vid]}）")
best = (1e9, -1, -1)
for k in range(1, hx.shape[0]):
    x = hx[k]
    lane = hl[k]
    li = int(lane[vid])
    idx = np.where(lane == li)[0]
    others = idx[idx != vid]
    if len(others) == 0:
        continue
    dx = (x[others] - x[vid]) % L
    j = int(np.argmin(dx))
    g = float(dx[j]) - 5.0
    if g < best[0]:
        best = (g, k, int(others[j]))

g, k, ldr = best
print(f"  最差帧 k={k} t={k*dt:.2f}s gap={g:.3f} 前车#{ldr}")
for kk in range(max(1, k - 2), min(hx.shape[0], k + 3)):
    x = hx[kk]
    v = hv[kk]
    li = int(hl[kk, vid])
    idx = np.where(hl[kk] == li)[0]
    others = idx[idx != vid]
    if len(others) == 0:
        continue
    dx = (x[others] - x[vid]) % L
    j = int(np.argmin(dx))
    o = int(others[j])
    print(f"    k={kk:5d} t={kk*dt:6.2f}s ego#{vid} x={x[vid]:9.2f} v={v[vid]:6.2f} | "
          f"lead#{o} x={x[o]:9.2f} v={v[o]:6.2f} | dx={dx[j]:8.3f} gap={dx[j]-5.0:8.3f}")