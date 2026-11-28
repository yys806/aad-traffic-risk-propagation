"""诊断：为什么净距会出现 ≈ −车长（两车位置重合）。

跑一个撞的种子，找出 min_gap 最小的那一帧，打印该帧、
涉及车辆的位置/速度/车道/前车，以及前后 5 帧的演变。
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_076_periodic as R  # noqa: E402

seed = int(sys.argv[1]) if len(sys.argv) > 1 else 4
hw = float(sys.argv[2]) if len(sys.argv) > 2 else 50.0

out, res = R.run_one("00", seed, obs=140.0, L=6000.0, hw=hw, lane_change=False)
hx = np.asarray(res["hist_x"], dtype=float)
hv = np.asarray(res["hist_v"], dtype=float)
hl = np.asarray(res["hist_lane"], dtype=int)
L = 6000.0
dt = float(res.get("dt", 0.05))

gaps = np.asarray(res["min_gap"], dtype=float)[1:]
k_worst = int(np.nanargmin(gaps))
print(f"seed={seed} hw={hw} min_gap={gaps[k_worst]:.3f} at frame {k_worst} (t={k_worst*dt:.1f}s)")

for k in range(max(1, k_worst - 3), min(hx.shape[0], k_worst + 4)):
    x = hx[k]
    v = hv[k]
    lane = hl[k]
    worst = (1e9, None, None)
    for li in range(3):
        idx = np.where(lane == li)[0]
        idx = idx[idx != 0]
        if len(idx) < 2:
            continue
        xs = x[idx]
        order = np.argsort(-xs)
        idx_o = idx[order]
        xo = xs[order]
        d = (xo[1:] - xo[:-1]) % L - 5.0
        j = int(np.argmin(d))
        if d[j] < worst[0]:
            worst = (d[j], int(idx_o[j]), int(idx_o[j + 1]))
    if worst[1] is None:
        continue
    g, i_lead, i_ego = worst
    print(f"  k={k:5d} t={k*dt:6.2f}s lane? gap={g:7.3f} "
          f"lead#{i_lead} x={x[i_lead]:9.2f} v={v[i_lead]:6.2f} mod={x[i_lead]%L:8.2f} | "
          f"ego#{i_ego} x={x[i_ego]:9.2f} v={v[i_ego]:6.2f} mod={x[i_ego]%L:8.2f}")