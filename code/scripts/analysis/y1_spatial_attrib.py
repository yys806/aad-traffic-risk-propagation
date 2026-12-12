#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y1 空间归账（离线，零仿真，向量化）：窗口 ΔEDI 落在哪一段、哪条道。

背景：窗口内换道很少（多在窗口下游），所以增量主要靠上游传播。本脚本按
「到锚点距离」与「车道」把窗口 ΔEDI 拆开，看它铺满还是有前沿。

口径（2026-12-12 修正）：
  · 锚点 = t=20 s（帧 KS=400）源车位置；目标区 = 该锚点上游 (400,1500] m 的
    **固定空间窗口**（两臂是同一片空间，因为源车 t=20 s 位置由场景决定）。
  · **各臂用自己的位置判定自己是否在区内**（旧版拿治疗臂的 inz 套住 A0 的同索引
    元素，既错配车对、又漏掉 A0 自身的区内车帧，导致总量不闭合）。
  · EDI 超额截顶 5.6（与主程序 zone_edi 一致），旧版误用 2.2。
  · ΔEDI(bin) = EDI_V2A1(bin) − EDI_A0(bin)，逐臂独立累计后再相减。

自检：脚本末尾打印闭合检查（分箱之和 vs 总量），并断言二者相等。
"""
import argparse
import json
import os

import numpy as np

L = 15000.0
KS = 400
DT = 0.05
TH, CAP = 3.4, 5.6
EDGES = (400, 600, 900, 1200, 1500)


def _excess(drac):
    """超额 = min(max(DRAC - TH, 0), CAP)，CAP 作用在超额上（与主程序一致）。"""
    d = np.asarray(drac, dtype=np.float64)
    return np.where(np.isfinite(d), np.clip(d - TH, 0.0, CAP), 0.0)


def _zone_stats(z, anchor):
    """单臂：返回每个距离箱的 EDI、每条车道的 EDI、区内总 EDI、区内车帧数。"""
    X = np.asarray(z["x"][KS:, 1:], dtype=np.float64)
    D = np.asarray(z["drac"][KS:, 1:], dtype=np.float64)
    La = np.asarray(z["lane"][KS:, 1:])
    dist = (anchor - X) % L
    inzone = (dist > EDGES[0]) & (dist <= EDGES[-1])
    ex = _excess(D) * DT
    bins = np.zeros(len(EDGES) - 1)
    for i in range(len(EDGES) - 1):
        m = inzone & (dist > EDGES[i]) & (dist <= EDGES[i + 1])
        bins[i] = float(ex[m].sum())
    lane_edi = {l: float(ex[inzone & (La == l)].sum()) for l in (0, 1, 2)}
    return bins, lane_edi, float(ex[inzone].sum()), int(inzone.sum())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    bins_t = np.zeros(len(EDGES) - 1)
    bins_a = np.zeros(len(EDGES) - 1)
    lanes_t, lanes_a = {}, {}
    tot_t = tot_a = 0.0
    per_seed = []
    anchor_gap = 0.0
    n_used = 0

    for s in seeds:
        pt, pa = os.path.join(a.dir, f"V2A1_{s}.npz"), os.path.join(a.dir, f"A0_{s}.npz")
        if not (os.path.exists(pt) and os.path.exists(pa)):
            print(f"[跳过] {s}")
            continue
        zt, za = np.load(pt), np.load(pa)
        anc_t = float(zt["x"][KS, 0])
        anc_a = float(za["x"][KS, 0])
        anchor_gap = max(anchor_gap, abs((anc_t - anc_a + L / 2) % L - L / 2))

        bt, lt_, st, _nt = _zone_stats(zt, anc_t)
        ba, la_, sa, _na = _zone_stats(za, anc_a)
        bins_t += bt
        bins_a += ba
        for l in (0, 1, 2):
            lanes_t[l] = lanes_t.get(l, 0.0) + lt_[l]
            lanes_a[l] = lanes_a.get(l, 0.0) + la_[l]
        tot_t += st
        tot_a += sa
        per_seed.append(st - sa)
        n_used += 1
        print(f"  seed {s}: V2A1 {st:8.2f} - A0 {sa:8.2f} = {st - sa:+8.2f}", flush=True)

    bins = bins_t - bins_a
    lanes = {l: lanes_t.get(l, 0.0) - lanes_a.get(l, 0.0) for l in (0, 1, 2)}
    tot = tot_t - tot_a

    print(f"\n种子 {n_used}；两臂锚点最大偏差 {anchor_gap:.3f} m")
    print(f"V2A1 区内 EDI {tot_t:.2f}；A0 {tot_a:.2f}；Delta {tot:+.2f}（逐种子中位 {np.median(per_seed):+.2f}）")
    print(f"闭合检查：分箱之和 {bins.sum():+.2f} vs 总量 {tot:+.2f} -> 差 {bins.sum() - tot:+.6f}")
    print(f"\n{'到锚点距离(m)':>14s}{'ΔEDI':>11s}{'占比':>8s}{'每 100 m':>10s}")
    for i in range(len(EDGES) - 1):
        span = EDGES[i + 1] - EDGES[i]
        print(f"{EDGES[i]:6d}-{EDGES[i+1]:<6d}{bins[i]:11.2f}"
              f"{100 * bins[i] / max(abs(tot), 1e-9):7.1f}%{bins[i] / span * 100:9.3f}")
    print(f"\n{'车道':>6s}{'V2A1':>12s}{'A0':>12s}{'Δ':>11s}")
    for l in (0, 1, 2):
        print(f"{l:>6d}{lanes_t.get(l, 0.0):12.2f}{lanes_a.get(l, 0.0):12.2f}{lanes[l]:11.2f}")

    assert abs(bins.sum() - tot) < 1e-6, "分箱不闭合"
    json.dump(dict(total=tot, total_t=tot_t, total_a=tot_a, per_seed=per_seed, n_seeds=n_used,
                   anchor_gap_m=anchor_gap,
                   dist_bins={f"{EDGES[i]}-{EDGES[i+1]}": float(bins[i]) for i in range(len(EDGES) - 1)},
                   dist_bins_t={f"{EDGES[i]}-{EDGES[i+1]}": float(bins_t[i]) for i in range(len(EDGES) - 1)},
                   dist_bins_a={f"{EDGES[i]}-{EDGES[i+1]}": float(bins_a[i]) for i in range(len(EDGES) - 1)},
                   lanes={str(k): v for k, v in lanes.items()},
                   lanes_t={str(k): v for k, v in lanes_t.items()},
                   lanes_a={str(k): v for k, v in lanes_a.items()},
                   cap=CAP, threshold=TH),
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")


if __name__ == "__main__":
    main()