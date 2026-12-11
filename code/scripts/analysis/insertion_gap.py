#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 换道插入间隙（任务 1.1.9）：换道瞬间与目标车道后车的时间间隙。

为什么不用 PET：PET 需要判定两条轨迹的「冲突点穿越」，在一维环形跟驰模型里没有
明确的穿越点，硬算会得到一个没有物理含义的数。这里改用更保守、可解释的替代指标：

    插入时间间隙 τ = 净距 / max(后车速度 − 本车速度, ε)

即「后车以当前速度差追上本车还需要多久」。τ 越小越危险；τ ≤ 0 表示插入时后车更快。

统计口径：每次换道取插入后 0.5 s 内目标车道后车的 τ 最小值，逐种子取中位，再跨种子取中位。

用法：
  python insertion_gap.py --dir <目录> --arm V2A1 --seeds 240-259 [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as st

import numpy as np

L_RING = 15000.0
DT = 0.05
VEH_LEN = 5.0
AFTER = 10          # 插入后看 0.5 s（10 帧）


def followers(x_f, v_f, lane_f, vid):
    """返回目标车道内位于 vid 之后（上游）最近的那辆车。"""
    ln = lane_f[vid]
    same = np.where(lane_f == ln)[0]
    if same.size < 2:
        return None
    xs = x_f[same]
    me = x_f[vid]
    # 后车 = 位置比本车小（环形按 mod 处理），取最近
    d = (me - xs) % L_RING
    d[same == vid] = L_RING
    j = int(np.argmin(d))
    return int(same[j])


def seed_metrics(npz_path):
    z = np.load(npz_path)
    x, v, lane = z["x"], z["v"], z["lane"]
    T, N = x.shape
    taus = []
    for t in range(400, T - AFTER):
        ch = np.where(lane[t] != lane[t - 1])[0]
        for vid in ch:
            if vid == 0:
                continue
            best = np.inf
            for k in range(1, AFTER + 1):
                f = followers(x[t + k], v[t + k], lane[t + k], vid)
                if f is None:
                    continue
                gap = (x[t + k, vid] - x[t + k, f]) % L_RING - VEH_LEN
                dvv = v[t + k, f] - v[t + k, vid]
                if gap <= 0:
                    tau = 0.0
                elif dvv > 1e-6:
                    tau = gap / dvv
                else:
                    tau = np.inf
                if tau < best:
                    best = tau
            if np.isfinite(best):
                taus.append(best)
    return dict(n_lc=len(taus),
                median=float(st.median(taus)) if taus else float("nan"),
                p10=float(np.percentile(taus, 10)) if taus else float("nan"),
                frac_lt2=float(np.mean(np.array(taus) < 2.0)) if taus else float("nan"))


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
        m = seed_metrics(p)
        m["seed"] = s
        rows.append(m)
        print(f"  {a.arm} {s}: 换道 {m['n_lc']:4d}  τ中位 {m['median']:.2f}s  P10 {m['p10']:.2f}s  τ<2s 占比 {m['frac_lt2']:.3f}")
    if not rows:
        raise SystemExit("没有可用 npz")
    summary = {k: st.median([r[k] for r in rows]) for k in ("n_lc", "median", "p10", "frac_lt2")}
    print(f"\n{a.arm} 中位：换道 {summary['n_lc']:.0f}  τ {summary['median']:.2f}s  P10 {summary['p10']:.2f}s  τ<2s {summary['frac_lt2']:.3f}")
    if a.json:
        json.dump(dict(arm=a.arm, summary=summary, rows=rows), open(a.json, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
