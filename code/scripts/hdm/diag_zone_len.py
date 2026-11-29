"""比较目标区长度 1.0 / 1.5 / 2.0 km（固定锚，源事件时刻的位置）对 EDI 与归一值的影响。"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_076_periodic as R  # noqa: E402

seed = int(sys.argv[1]) if len(sys.argv) > 1 else 0
hw = float(sys.argv[2]) if len(sys.argv) > 2 else 50.0
L, WARM, DT = 6000.0, 20.0, 0.05

out, res = R.run_one("10", seed, obs=140.0, L=L, hw=hw, lane_change=False)
hx = np.asarray(res["hist_x"], dtype=float)
x_src = float(hx[int(round(WARM / DT)), 0])
print(f"seed={seed}")
print(f"{'区段长度':>8} {'EDI':>8} {'区内车·秒':>10} {'归一 EDI':>10}")
for zl in (1000.0, 1500.0, 2000.0):
    edi, norm, car_s, _, frac = R.zone_edi(
        res, x_src, L, zone_len=zl, k0=int(round(WARM / DT)), drac_th=3.4, cap=5.6, mode="fixed"
    )
    print(f"{zl:8.0f} {edi:8.2f} {car_s:10.0f} {norm:10.6f}")