#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y1 空间归账（离线，零仿真，向量化）：窗口 ΔEDI 落在哪一段、哪条道。

背景：111 次换道只有 4 次落在 400–1500 m 窗口内（中位在下游 663 m），
所以增量不是换道现场的局部效应，只能靠上游传播。本脚本按「到锚点距离」与
「车道」把窗口 ΔEDI 拆开，看它是铺满还是有前沿。

口径：锚点 t=20 s 源车位置；窗口 (400,1500] m；ΔEDI 用两臂同帧同车相减。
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    bins = np.zeros(len(EDGES) - 1)
    lanes = {}
    tot = 0.0
    per_seed = []
    for s in seeds:
        pt, pa = os.path.join(a.dir, f"V2A1_{s}.npz"), os.path.join(a.dir, f"A0_{s}.npz")
        if not (os.path.exists(pt) and os.path.exists(pa)):
            print(f"[跳过] {s}")
            continue
        zt, za = np.load(pt), np.load(pa)
        anchor = float(zt["x"][KS, 0])
        Xt = np.asarray(zt["x"][KS:, 1:], dtype=np.float64)
        Dt = np.asarray(zt["drac"][KS:, 1:], dtype=np.float64)
        Lt = np.asarray(zt["lane"][KS:, 1:])
        Da = np.asarray(za["drac"][KS:, 1:], dtype=np.float64)
        d = (anchor - Xt) % L
        inz = (d > EDGES[0]) & (d <= EDGES[-1])
        diff = (np.clip(Dt - TH, 0.0, CAP - TH) - np.clip(Da - TH, 0.0, CAP - TH)) * DT
        diff = np.where(inz, diff, 0.0)
        tot += float(diff.sum())
        per_seed.append(float(diff.sum()))
        for i in range(len(EDGES) - 1):
            m = (d > EDGES[i]) & (d <= EDGES[i + 1])
            bins[i] += float(np.where(m, diff, 0.0).sum())
        for l in (0, 1, 2):
            lanes[l] = lanes.get(l, 0.0) + float(np.where(Lt == l, diff, 0.0).sum())
        print(f"  seed {s}: {diff.sum():+8.2f}", flush=True)

    print(f"\n种子数 {len(per_seed)}，窗口 ΔEDI 合计 {tot:+.2f}（逐种子中位 {np.median(per_seed):+.2f}）")
    print(f"\n{'到锚点距离(m)':>14s}{'ΔEDI':>11s}{'占比':>8s}{'每 100 m':>10s}")
    for i in range(len(EDGES) - 1):
        span = EDGES[i + 1] - EDGES[i]
        print(f"{EDGES[i]:6d}-{EDGES[i+1]:<6d}{bins[i]:11.2f}"
              f"{100*bins[i]/max(tot,1e-9):7.1f}%{bins[i]/span*100:9.3f}")
    print(f"\n{'处理臂当时车道':>10s}{'ΔEDI':>11s}{'占比':>8s}")
    for l in (0, 1, 2):
        print(f"{l:>10d}{lanes.get(l,0.0):11.2f}{100*lanes.get(l,0.0)/max(tot,1e-9):7.1f}%")

    json.dump(dict(total=tot, per_seed=per_seed,
                   dist_bins={f"{EDGES[i]}-{EDGES[i+1]}": float(bins[i]) for i in range(len(EDGES)-1)},
                   lanes={str(k): v for k, v in lanes.items()}),
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")


if __name__ == "__main__":
    main()
