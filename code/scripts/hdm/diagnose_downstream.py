#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD 2.4.3 下游增量时空归因诊断（只读，不改判据、不动策略）

问题：验证集里源车道下游 3000–6000 m 段（即源车前方 0–3000 m）11b 相对 10 增加 +7.4，
      它到底是「风险转嫁」还是「自然堆积」？

做法：对每个种子，把该段的超额 DRAC 总量按 时间桶 × 空间桶 拆开，对比 10 与 11b，
      并追踪 11b 多出来的高风险帧由哪些车贡献、这些车在 t0 时刻位于哪里。

判据（诊断性，不作主结论）：
  · 若增量集中在少数种子 → 少数事件驱动，不是系统性转嫁
  · 若增量集中在 t0 后早期 → 换道瞬态
  · 若增量集中在晚期且持续 → 二次波或自然堆积
  · 若贡献车辆来自上游换道车队 → 转嫁；若来自下游本地车辆 → 自然堆积
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]


import json
import os
import statistics
import sys

import numpy as np

L, DT = 6000.0, 0.05
BF = int(round(19.0 / DT))
TH, CAP = 3.4, 5.6
D_SEG = (3000.0, 6000.0)          # 下游段（取模后 d 大 = 源车前方）
TIME_BUCKETS = [(0, 20), (20, 40), (40, 80), (80, 140)]
SPACE_BUCKETS = [(3000, 4000), (4000, 5000), (5000, 6000)]


def load(D, seed, arm):
    p = os.path.join(D, f"s{seed}_{arm}.npz")
    if not os.path.exists(p):
        return None
    z = np.load(p)
    return dict(x=z["x"].astype(float), v=z["v"].astype(float),
                lane=z["lane"].astype(int), drac=z["drac"].astype(float))


def t0_of(d):
    v0 = d["v"][:, 0]
    base = float(np.median(v0[:BF]))
    c = np.convolve((v0 <= base - 5.0).astype(int), np.ones(10, dtype=int), mode="valid")
    h = np.where(c == 10)[0]
    return int(h[0]) if h.size else None


def downstream_profile(d, t0):
    """返回下游段超额 DRAC 的时间桶×空间桶矩阵，以及贡献车辆统计。"""
    x, dr_, lane = d["x"], d["drac"], d["lane"]
    mat = np.zeros((len(TIME_BUCKETS), len(SPACE_BUCKETS)))
    car_excess = {}
    for k in range(t0, x.shape[0]):
        t_sec = (k - t0) * DT
        ds = (x[t0, 0] - x[k]) % L
        m = (ds > D_SEG[0]) & (ds <= D_SEG[1]) & (np.arange(len(ds)) != 0)
        if not m.any():
            continue
        idx = np.where(m)[0]
        dr = dr_[k][idx]
        ok = np.isfinite(dr)
        ex = np.minimum(np.maximum(dr[ok] - TH, 0.0), CAP)
        idx_ok = idx[ok]
        ti = next((i for i, (a, b) in enumerate(TIME_BUCKETS) if a <= t_sec < b), None)
        for j, vid in enumerate(idx_ok):
            if ex[j] <= 0:
                continue
            dsv = ds[vid]
            si = next((i for i, (a, b) in enumerate(SPACE_BUCKETS) if a < dsv <= b), None)
            if ti is not None and si is not None:
                mat[ti, si] += ex[j] * DT
            car_excess[int(vid)] = car_excess.get(int(vid), 0.0) + float(ex[j]) * DT
    return mat, car_excess


def origin_of(d10, t0, vids):
    """给定车辆集合，返回它们在 t0 时刻的 d 值（判断来自上游还是下游）。"""
    out = {}
    d0 = (d10["x"][t0, 0] - d10["x"][t0]) % L
    for v in vids:
        if v < len(d0):
            out[v] = float(d0[v])
    return out


def main() -> int:
    D = sys.argv[1] if len(sys.argv) > 1 else str(_repo / "code/outputs/replay/aad-verify-1202")
    seeds = range(203, 235)
    rows = []
    for s in seeds:
        b = load(D, s, "10"); h = load(D, s, "11b")
        if b is None or h is None:
            continue
        t0 = t0_of(b)
        if t0 is None:
            continue
        m10, c10 = downstream_profile(b, t0)
        m11, c11 = downstream_profile(h, t0)
        delta = m11 - m10
        # 只属于 11b 的贡献车辆（差值）
        new_vids = [v for v, val in c11.items() if val > c10.get(v, 0.0) + 1e-9]
        org = origin_of(b, t0, new_vids)
        upstream = sum(1 for d0 in org.values() if d0 <= 400.0)      # 紧邻源车
        mid = sum(1 for d0 in org.values() if 400.0 < d0 <= 1500.0)  # 上游可换道区
        down = sum(1 for d0 in org.values() if d0 > 1500.0)
        rows.append(dict(seed=s, delta_total=float(delta.sum()),
                         delta_by_time=[float(np.nansum(delta[i, :])) for i in range(len(TIME_BUCKETS))],
                         delta_by_space=[float(np.nansum(delta[:, j])) for j in range(len(SPACE_BUCKETS))],
                         n_new_vehicles=len(new_vids),
                         origin_le400=upstream, origin_400_1500=mid, origin_gt1500=down))

    tot = [r["delta_total"] for r in rows]
    print(f"种子数 {len(rows)}；下游段总量差（11b−10）中位 {statistics.median(tot):+.2f}")
    print(f"为正的种子 {sum(1 for x in tot if x > 0)}/{len(tot)}")
    top = sorted(rows, key=lambda r: -r["delta_total"])[:8]
    print("\n贡献最大的 8 个种子：")
    print(f"{'seed':>5} {'总量差':>9} {'新贡献车':>7} {'≤400m':>6} {'400-1500':>9} {'>1500':>6}")
    for r in top:
        print(f"{r['seed']:5d} {r['delta_total']:+9.2f} {r['n_new_vehicles']:7d} "
              f"{r['origin_le400']:6d} {r['origin_400_1500']:9d} {r['origin_gt1500']:6d}")
    # 集中度
    ssum = sum(x for x in tot if x > 0) or 1.0
    print(f"\n前 3 个种子占正增量比例 {sum(sorted([x for x in tot if x>0], reverse=True)[:3])/ssum*100:.0f}%")
    # 时间/空间分布（所有种子求和）
    tsum = [sum(r["delta_by_time"][i] for r in rows) for i in range(len(TIME_BUCKETS))]
    ssum2 = [sum(r["delta_by_space"][j] for r in rows) for j in range(len(SPACE_BUCKETS))]
    print("\n时间分布（相对 t0 秒）:", {f"{a}-{b}": round(v, 1) for (a, b), v in zip(TIME_BUCKETS, tsum)})
    print("空间分布（d 米）      :", {f"{a}-{b}": round(v, 1) for (a, b), v in zip(SPACE_BUCKETS, ssum2)})
    # 车辆来源汇总
    o1 = sum(r["origin_le400"] for r in rows); o2 = sum(r["origin_400_1500"] for r in rows); o3 = sum(r["origin_gt1500"] for r in rows)
    print(f"\n新增高风险车的 t0 位置来源：紧邻源车 {o1} / 上游可换道区 {o2} / 下游本地 {o3}")
    json.dump(rows, open(os.path.join(D, "diag_downstream.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
