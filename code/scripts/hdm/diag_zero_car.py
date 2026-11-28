"""诊断 2：打印源车（0号）与它邻居的逐帧位置，定位「前车比后车快却仍然重叠」。"""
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

print(f"N={hx.shape[1]} steps={hx.shape[0]}")
print("初始(0号)位置：", hx[0, 0], " 车道：", hl[0, 0])
print("车 0 前 6 帧 x:", np.round(hx[1:7, 0], 2))

for k in (2400, 2440, 2450, 2453, 2454, 2455):
    if k >= hx.shape[0]:
        continue
    x = hx[k]
    v = hv[k]
    lane = hl[k]
    li = int(lane[0])
    same = np.where(lane == li)[0]
    same = same[same != 0]
    if len(same):
        # 车 0 的前车（环上正前方最近）
        dx = (x[same] - x[0]) % L
        j = int(np.argmin(dx))
        lead = int(same[j])
    else:
        lead, dx = -1, [-1]
    print(f"k={k:5d} t={k*dt:6.2f}s  车0 x={x[0]:9.2f} v={v[0]:6.2f} mod={x[0]%L:8.2f} | "
          f"前车#{lead} x={x[lead]:9.2f} dx={float(dx[j]):8.2f}")
    # 车 1 的视角
    li1 = int(lane[1])
    same1 = np.where(lane == li1)[0]
    same1 = same1[same1 != 1]
    dx1 = (x[same1] - x[1]) % L
    j1 = int(np.argmin(dx1))
    print(f"          车1 x={x[1]:9.2f} v={v[1]:6.2f} 前车#{int(same1[j1])} dx={float(dx1[j1]):8.2f}")

# 车 0 完整轨迹抽样
print("\n车 0 轨迹（每 200 帧）：")
for k in range(0, hx.shape[0], 200):
    print(f"  k={k:5d} t={k*dt:6.1f}s x={hx[k,0]:9.2f} v={hv[k,0]:6.2f} mod={hx[k,0]%L:8.2f} lane={hl[k,0]}")