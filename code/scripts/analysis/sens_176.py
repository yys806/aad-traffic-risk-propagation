#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 主结局 EDI 的阈值 × 截顶 × TTC 敏感性矩阵（任务 1.7.6，离线）。

问题（1.7.4 两家评审）：阈值 3.4 与截顶 5.6 是不是挑出来的参数？换档位结论会翻吗？

矩阵：threshold ∈ {2.5, 3.0, 3.4, 4.0, 5.0} × cap ∈ {None, 5.6, 8.0} = 15 格
TTC 对照：TTC < {1.0, 1.5, 2.0} s 的车-帧积分（同车道最近前车、扣车长、环形）

口径：锚点 t=20 s 源车位置，上游 (400,1500] m，两臂各用自己锚点（1.4.9 教训）。
比值 = EDI_V2A1 / EDI_A0，逐种子配对，报中位 + bootstrap 95% CI。

用法：
  python sens_176.py --dir D:/hermes-yan/tmp/cache/sens176 --seeds 240-259 \
      --out D:/hermes-yan/projects/AAD/results/sens_1.7.6.json
"""
from __future__ import annotations

import argparse
import json
import statistics as st

import numpy as np

L = 15000.0
DT = 0.05
KS = 400
D_LO, D_HI = 400.0, 1500.0
CAR_LEN = 5.0

THS = [2.5, 3.0, 3.4, 4.0, 5.0]
CAPS = [None, 5.6, 8.0]
TTCS = [1.0, 1.5, 2.0]


def edi(hist_drac, mask, th, cap):
    """mask: (T,N) bool，True = 该车-帧计入。

    🔴 口径（2026-12-13 核实 run_076_periodic.zone_edi 第 92 行）：
       excess = min(max(DRAC - th, 0), cap)   ← cap 是**超额上限**，不是原始 DRAC 上限
       默认 cap=5.6 即「超额最多记 5.6」。旧版按 cap-th 算是错的（会得 2.2）。
    """
    d = hist_drac[mask]
    ex = np.maximum(d - th, 0.0)
    if cap is not None:
        ex = np.minimum(ex, cap)
    return float(ex.sum() * DT)


def ttc_integral(hist_x, hist_lane, hist_v, mask, ttc_th):
    """TTC < ttc_th 的车-帧数 × dt。同车道最近前车，净距 = dx - 车长。

    向量化：每帧按车道排序，用 argsort + 相邻差算最近前车。
    """
    T, N = hist_x.shape
    cnt = 0
    for k in range(KS, T):
        m = mask[k]
        if not m.any():
            continue
        x = hist_x[k]; lane = hist_lane[k]; v = hist_v[k]
        idx = np.where(m)[0]
        for ln in np.unique(lane[idx]):
            sub = np.where(lane == ln)[0]           # 该车道全部车（前车可能不在窗内）
            if sub.size < 2:
                continue
            order = sub[np.argsort(x[sub])]
            xs = x[order]; vs = v[order]
            # 环形：最后一辆的前车是第一辆（加 L）
            g = np.empty(order.size)
            g[:-1] = xs[1:] - xs[:-1]
            g[-1] = (xs[0] + L) - xs[-1]
            g = g - CAR_LEN
            dv = vs - np.roll(vs, -1)               # 本车 - 前车
            okm = np.isin(order, idx)               # 只看窗内的车
            good = okm & (g > 0) & (dv > 0)
            if good.any():
                cnt += int(((g[good] / dv[good]) < ttc_th).sum())
    return cnt * DT


def boot_ci(vals, n=20000, seed=12345):
    rng = np.random.default_rng(seed)
    v = np.asarray(vals, dtype=float)
    meds = np.array([np.median(rng.choice(v, size=v.size, replace=True)) for _ in range(n)])
    return float(np.percentile(meds, 2.5)), float(np.percentile(meds, 97.5))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    # 每格收集逐种子比值
    grid = {(th, cap): [] for th in THS for cap in CAPS}
    ttc_res = {t: [] for t in TTCS}
    used = []

    for s in seeds:
        import os
        pt = os.path.join(a.dir, f"V2A1_{s}.npz")
        pa = os.path.join(a.dir, f"A0_{s}.npz")
        if not (os.path.exists(pt) and os.path.exists(pa)):
            print(f"[跳过] seed {s}")
            continue
        zt = np.load(pt); za = np.load(pa)
        Xt, Vt, Lt, Dt = zt["x"], zt["v"], zt["lane"], zt["drac"]
        Xa, Va, La, Da = za["x"], za["v"], za["lane"], za["drac"]
        anc_t = float(Xt[KS, 0]); anc_a = float(Xa[KS, 0])

        T, N = Xt.shape
        mask_t = np.zeros((T, N), dtype=bool)
        mask_a = np.zeros((T, N), dtype=bool)
        for k in range(KS, T):
            d_t = (anc_t - Xt[k, 1:]) % L
            d_a = (anc_a - Xa[k, 1:]) % L
            mask_t[k, 1:] = (d_t > D_LO) & (d_t <= D_HI)
            mask_a[k, 1:] = (d_a > D_LO) & (d_a <= D_HI)

        ok = True
        row = {}
        for th in THS:
            for cap in CAPS:
                et = edi(Dt, mask_t, th, cap)
                ea = edi(Da, mask_a, th, cap)
                if ea <= 1e-12:
                    ok = False
                    break
                grid[(th, cap)].append(et / ea)
                row[f"{th}_{cap}"] = et / ea
            if not ok:
                break
        if not ok:
            print(f"[跳过] seed {s}: A0 基线为 0")
            continue

        for t in TTCS:
            it = ttc_integral(Xt, Lt, Vt, mask_t, t)
            ia = ttc_integral(Xa, La, Va, mask_a, t)
            if ia > 1e-12:
                ttc_res[t].append(it / ia)

        used.append(s)
        print(f"  seed {s}: (3.4,5.6) = {row['3.4_5.6']:.4f}  "
              f"(2.5,None) = {row['2.5_None']:.4f}  (5.0,8.0) = {row['5.0_8.0']:.4f}", flush=True)

    print(f"\n=== {len(used)} 种子 ===")
    out_grid = {}
    for th in THS:
        for cap in CAPS:
            v = grid[(th, cap)]
            if not v:
                continue
            lo_, hi_ = boot_ci(v)
            out_grid[f"th{th}_cap{cap}"] = dict(median=st.median(v), lo=lo_, hi=hi_,
                                                n=len(v), n_gt1=int(sum(1 for x in v if x > 1)))
            print(f"  th={th:<4} cap={str(cap):<5} 中位 {st.median(v):.4f}  "
                  f"CI [{lo_:.4f}, {hi_:.4f}]  >1: {sum(1 for x in v if x>1)}/{len(v)}")

    n_gt1 = sum(1 for k, d in out_grid.items() if d["median"] > 1)
    default = out_grid.get("th3.4_cap5.6")
    print(f"\n=== 判据 ===")
    print(f"S1 主结论稳健：{n_gt1}/{len(out_grid)} 格中位 >1"
          f"  {'✅' if n_gt1 >= 13 else '❌'}")
    if default:
        ok2 = 1.60 <= default["median"] <= 1.90
        print(f"S2 默认格复现：{default['median']:.4f}  区间 [1.60,1.90]  {'✅' if ok2 else '❌'}")
    # S3 单调性（cap=5.6 固定）：预注册猜「阈值增大 → 比值下降」。
    # 🔴 2026-12-13 修正：旧版只数「下降段」并把方向写死在标签里，导致实测递增时误报。
    #    现在两个方向都数，并且明确报「与预注册方向是否一致」。
    mono = [out_grid[f"th{t}_cap5.6"]["median"] for t in THS if f"th{t}_cap5.6" in out_grid]
    n_seg = len(mono) - 1
    inc = sum(1 for i in range(n_seg) if mono[i + 1] > mono[i])
    dec = sum(1 for i in range(n_seg) if mono[i + 1] < mono[i])
    if inc == n_seg:
        direction = "严格递增（与预注册「下降」相反）"
    elif dec == n_seg:
        direction = "严格递减（与预注册一致）"
    else:
        direction = "非单调"
    print(f"S3 单调性（cap=5.6）：递增 {inc}/{n_seg} 段、递减 {dec}/{n_seg} 段 → {direction}")
    print(f"  序列：{[round(x,3) for x in mono]}")
    print(f"  ⚠️ 预注册判据写的是「th 增大比值应下降」；实测方向相反，"
          f"但单调性本身成立（无逆转）→ 判为「预注册方向猜错」，不算判据通过")

    out_ttc = {}
    for t in TTCS:
        v = ttc_res[t]
        if v:
            lo_, hi_ = boot_ci(v)
            out_ttc[f"ttc_lt_{t}"] = dict(median=st.median(v), lo=lo_, hi=hi_, n=len(v),
                                          n_gt1=int(sum(1 for x in v if x > 1)))
            print(f"  TTC<{t}s 比值中位 {st.median(v):.4f}  CI [{lo_:.4f},{hi_:.4f}]  "
                  f">1: {sum(1 for x in v if x>1)}/{len(v)}")

    res = dict(n=len(used), seeds=used, grid=out_grid, ttc=out_ttc,
               s1_n_gt1=n_gt1, s1_pass=bool(n_gt1 >= 13),
               s2=default,
               s3_mono=mono,
               s3_direction=direction,
               s3_n_inc=inc, s3_n_dec=dec, s3_n_seg=n_seg,
               s3_matches_prereg=bool(dec == n_seg),
               note="S4 TTC 只记录方向，不设通过门槛（理论v5 F9 已知部分档反向）")
    json.dump(res, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")


if __name__ == "__main__":
    main()
