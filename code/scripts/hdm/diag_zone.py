"""诊断三：DRAC 超阈事件到底发生在什么位置。

跑 (1,0)（有急刹、无消息）臂，把全部事件段的起始位置与峰值 DRAC 打出来，
看风险集中在哪里、目标区该取哪一段。
"""
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import run_070a_v7_smoke as M
import hdm_core_v3 as V3

M.N_VEH = 100
M.OBSERVE = 180.0
M.HW = 75.0
M.SEED = 0

r = M.run_arm("(1,0)", event=True, msg_kind=None, verbose=True)
res = r["res"]
k_src = int(round(M.WARM / M.DT))
x_src = float(r["record"]["x_src"])
dt = float(res["dt"])

print(f"\nx_src = {x_src:.1f} m   k_src = {k_src}   总时长 {res['hist_x'].shape[0]*dt:.0f} s")

segs = V3.extract_segments(res, k_src, cars=list(range(1, M.N_VEH)))
print(f"全局事件段数 = {len(segs)}")

if segs:
    xs = np.array([s[3] for s in segs])
    print(f"事件起始位置：min={xs.min():.0f}  max={xs.max():.0f}  "
          f"中位={np.median(xs):.0f}")
    # 相对源事件的偏移（负 = 上游）
    rel = xs - x_src
    print(f"相对源事件偏移：min={rel.min():.0f}  max={rel.max():.0f}  "
          f"中位={np.median(rel):.0f}")
    print("\n按 500 m 分箱统计段数（相对源事件的偏移）：")
    bins = np.arange(-8000, 1001, 500)
    hist, _ = np.histogram(rel, bins=bins)
    for b, c in zip(bins[:-1], hist):
        if c:
            bar = "#" * int(c)
            print(f"  [{b:+6.0f}, {b+500:+6.0f}) m : {c:3d} {bar}")

    print("\n前 12 段明细（起始位置 / 持续 / 车号）：")
    for s in segs[:12]:
        print(f"  x={s[3]:8.1f} (rel {s[3]-x_src:+7.0f})  dur={s[2]:.2f}s  car={s[4]}")

# 各区段事件数
for half in (1000, 2000, 3000, 5000, 8000):
    lo, hi = x_src - half, x_src
    n = len([s for s in segs if lo <= s[3] <= hi])
    print(f"目标区 [x_src-{half:5d}, x_src] 内事件段数 = {n}")
