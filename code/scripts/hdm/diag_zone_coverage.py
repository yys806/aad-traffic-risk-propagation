"""核实 Gemini 三条挑刺：
1) 关换道后旁车道到底有没有超阈风险（若没有，它们进 EDI 分母就是纯稀释）
2) DRAC>3.4 的高风险帧有多少落在当前目标区（源车 t_evt 位置上游 1 km）之外
3) 超阈风险在时间上集中在哪（观测窗是否过长）
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_076_periodic as R  # noqa: E402

seed = int(sys.argv[1]) if len(sys.argv) > 1 else 0
hw = float(sys.argv[2]) if len(sys.argv) > 2 else 50.0
L = 6000.0
WARM = 20.0
DT = 0.05

out, res = R.run_one("10", seed, obs=140.0, L=L, hw=hw, lane_change=False)
hx = np.asarray(res["hist_x"], dtype=float)
hl = np.asarray(res["hist_lane"], dtype=int)
drac = np.asarray(res["drac"], dtype=float)
dt = float(res.get("dt", DT))
k_src = int(round(WARM / dt))
x_src = float(hx[k_src, 0])

n_step, N = hx.shape
print(f"seed={seed} N={N} x_src(t_evt)={x_src:.1f} 观测窗={n_step*dt:.0f}s")

tot_hits = 0
in_zone_hits = 0
by_lane = {0: 0, 1: 0, 2: 0}
by_time = {}
out_of_zone_hits = 0

for k in range(k_src, n_step):
    xs = hx[k, 1:]
    lanes = hl[k, 1:]
    dr = drac[k, 1:]
    hit = np.isfinite(dr) & (dr > 3.4)
    if not hit.any():
        continue
    d = (x_src - xs) % L          # 相对 t_evt 时刻源车位置的上游距离（固定区口径）
    in_zone = (d > 1e-9) & (d <= 1000.0)
    n_hit = int(hit.sum())
    tot_hits += n_hit
    in_zone_hits += int((hit & in_zone).sum())
    out_of_zone_hits += int((hit & ~in_zone).sum())
    for li in range(3):
        by_lane[li] += int((hit & (lanes == li)).sum())
    t = k * dt
    bucket = int(t // 10) * 10
    by_time[bucket] = by_time.get(bucket, 0) + n_hit

print(f"\n超阈帧总数(车·帧)={tot_hits}")
print(f"  落在目标区内={in_zone_hits}  区外={out_of_zone_hits}  "
      f"区外占比={out_of_zone_hits/max(tot_hits,1):.1%}")
print(f"  按车道: 车道0={by_lane[0]} 车道1={by_lane[1]} 车道2={by_lane[2]}"
      f"（源车在车道 {int(hl[0,0])}）")
print("\n区外超阈帧的上游距离分布（相对 t_evt 时刻源车位置）：")
buckets = [(1000, 1500), (1500, 2000), (2000, 3000), (3000, 4000), (4000, 6000)]
for lo_, hi_ in buckets:
    cnt = 0
    for k in range(k_src, n_step):
        xs = hx[k, 1:]
        dr = drac[k, 1:]
        d = (x_src - xs) % L
        hit = np.isfinite(dr) & (dr > 3.4) & (d > lo_) & (d <= hi_)
        cnt += int(hit.sum())
    print(f"  d ∈ ({lo_}, {hi_}] m : {cnt}")

print("\n时间分布（每 10 s 一桶，车·帧）：")
for b in sorted(by_time):
    bar = "#" * min(60, by_time[b] // max(1, max(by_time.values()) // 60))
    print(f"  t={b:3d}-{b+10:3d}s  {by_time[b]:6d}  {bar}")