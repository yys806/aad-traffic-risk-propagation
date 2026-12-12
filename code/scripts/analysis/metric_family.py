#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 指标族（任务 1.1.7）：在 DRAC 之外补三个指标，检验结论是否只依赖单一指标。

指标：
  1. 急刹帧数   —— 加速度 < −3.0 m/s² 的「车·帧」总数
  2. TTC 暴露   —— 0 < TTC < 2 s 与 < 3 s 的「车·帧」总数
  3. 最大 DRAC  —— 逐种子最大 DRAC（m/s²）

全部向量化：按 (lane, x) 排序求前车，处理车道边界与环形回绕，扣除车长 5 m。

用法：
  python metric_family.py --dir <目录> --arm V2A1 --seeds 240-259 [--json out.json]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import statistics as st

import numpy as np

L_RING = 15000.0
DT = 0.05
K0 = 400
VEH_LEN = 5.0


def leader_arrays(x, v, lane):
    """返回 (gap, dvv)：到前车的净距与速度差（dvv>0 表示本车更快）。"""
    key = lane.astype(np.float64) * L_RING + x
    idx = np.argsort(key, axis=1)
    xs = np.take_along_axis(x, idx, axis=1)
    vs = np.take_along_axis(v, idx, axis=1)
    ls = np.take_along_axis(lane, idx, axis=1)

    nxt_x = np.empty_like(xs)
    nxt_x[:, :-1] = xs[:, 1:]
    nxt_x[:, -1] = xs[:, 0] + L_RING

    nxt_v = np.empty_like(vs)
    nxt_v[:, :-1] = vs[:, 1:]
    nxt_v[:, -1] = vs[:, 0]

    gap = nxt_x - xs - VEH_LEN
    same = np.empty(ls.shape, dtype=bool)
    same[:, :-1] = ls[:, 1:] == ls[:, :-1]
    same[:, -1] = ls[:, 0] == ls[:, -1]
    gap = np.where(same, gap, np.inf)
    # 2026-12-12 修：dvv 必须用**排序后**的速度相减。
    # 旧写法 `v - nxt_v` 是「未排序的本车速度 − 已排序的前车速度」，
    # 只要该车的排序位置与原始索引不同就会错配车对。
    dvv = np.where(same, vs - nxt_v, 0.0)

    g = np.empty_like(gap)
    d = np.empty_like(dvv)
    np.put_along_axis(g, idx, gap, axis=1)
    np.put_along_axis(d, idx, dvv, axis=1)
    return g, d


def metrics(npz_path):
    z = np.load(npz_path)
    x, v, lane, drac = z["x"][K0:], z["v"][K0:], z["lane"][K0:], z["drac"][K0:]
    gap, dvv = leader_arrays(x, v, lane)
    with np.errstate(divide="ignore", invalid="ignore"):
        ttc = np.where((gap > 0) & (dvv > 0), gap / np.maximum(dvv, 1e-9), np.inf)
    acc = np.diff(v, axis=0) / DT
    return dict(
        hard_brake=int((acc < -3.0).sum()),
        ttc2=int(((ttc > 0) & (ttc < 2.0)).sum()),
        ttc3=int(((ttc > 0) & (ttc < 3.0)).sum()),
        max_drac=float(drac.max()),
        mean_drac=float(drac.mean()),
        n_frames=int(x.shape[0]),
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--arm", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--json", default=None)
    a = ap.parse_args()

    lo, hi = a.seeds.split("-")
    rows = []
    for s in range(int(lo), int(hi) + 1):
        p = os.path.join(a.dir, f"{a.arm}_{s}.npz")
        if not os.path.exists(p):
            continue
        m = metrics(p)
        m["seed"] = s
        rows.append(m)
        print(f"  {a.arm} {s}: 急刹 {m['hard_brake']:6d}  TTC<2 {m['ttc2']:6d}  TTC<3 {m['ttc3']:6d}  最大DRAC {m['max_drac']:.2f}")

    if not rows:
        raise SystemExit("没有可用 npz")
    summary = {k: st.median([r[k] for r in rows])
               for k in ("hard_brake", "ttc2", "ttc3", "max_drac", "mean_drac")}
    print(f"\n{a.arm} 中位：急刹 {summary['hard_brake']:.0f}  TTC<2 {summary['ttc2']:.0f}  "
          f"TTC<3 {summary['ttc3']:.0f}  最大DRAC {summary['max_drac']:.2f}")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(dict(arm=a.arm, dir=a.dir, summary=summary, rows=rows), f,
                      ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
