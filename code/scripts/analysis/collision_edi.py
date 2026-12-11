#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 含碰撞风险指标（任务 1.2.0a）：把接触帧按上限计入，检验"碰撞不计"的指责。

背景：现有 DRAC 实现在净距 g ≤ 0（已接触/穿模）时记 DRAC = 0，导致
      EDI 在碰撞帧反而"无风险"。这是审稿人最可能攻击的点之一。

本脚本给出两个量：
  edi        —— 现行 EDI（碰撞帧记 0）
  edi_col    —— 碰撞帧（存在 g ≤ 0 的前车对）按上限 5.6 m/s² 计入
  n_contact_frames / contact_veh_frames —— 接触帧数

碰撞帧的判定：同一帧内、同一车道、本车位于前车后方且净距 g < 0。

用法：
  python collision_edi.py --dir <目录> --arm V2A1 --seeds 240-259 [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as st

import numpy as np

L_RING = 15000.0
DT = 0.05
K0 = 400
LO, HI = 3.4, 5.6
VEH_LEN = 5.0


def min_gap(x, lane):
    """逐帧逐车的到前车净距（同车道、环形），无前车记 inf。"""
    key = lane.astype(np.float64) * L_RING + x
    idx = np.argsort(key, axis=1)
    xs = np.take_along_axis(x, idx, axis=1)
    ls = np.take_along_axis(lane, idx, axis=1)
    nxt = np.empty_like(xs)
    nxt[:, :-1] = xs[:, 1:]
    nxt[:, -1] = xs[:, 0] + L_RING
    gap = nxt - xs - VEH_LEN
    same = np.empty(ls.shape, dtype=bool)
    same[:, :-1] = ls[:, 1:] == ls[:, :-1]
    same[:, -1] = ls[:, 0] == ls[:, -1]
    gap = np.where(same, gap, np.inf)
    g = np.empty_like(gap)
    np.put_along_axis(g, idx, gap, axis=1)
    return g


def seed_metrics(npz_path):
    z = np.load(npz_path)
    x, lane, drac = z["x"][K0:], z["lane"][K0:], z["drac"][K0:]
    g = min_gap(x, lane)
    contact = g < 0.0
    r = np.clip(drac - LO, 0.0, HI)
    r_col = np.where(contact, HI, r)
    return dict(
        edi=float(DT * r.sum()),
        edi_col=float(DT * r_col.sum()),
        n_contact_frames=int(contact.any(axis=1).sum()),
        contact_veh_frames=int(contact.sum()),
        min_gap=float(np.nanmin(np.where(np.isfinite(g), g, np.nan))) if np.isfinite(g).any() else float("nan"),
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
        m = seed_metrics(p)
        m["seed"] = s
        rows.append(m)
        if m["contact_veh_frames"]:
            print(f"  {a.arm} {s}: edi {m['edi']:.1f} → edi_col {m['edi_col']:.1f}"
                  f"  接触帧 {m['n_contact_frames']} 车·帧 {m['contact_veh_frames']} 最小净距 {m['min_gap']:.2f}")
    if not rows:
        raise SystemExit("没有可用 npz")
    n_contact = sum(1 for r in rows if r["contact_veh_frames"])
    print(f"\n{a.arm}: n={len(rows)} 有接触种子 {n_contact}/{len(rows)}")
    print(f"  edi     中位 {st.median([r['edi'] for r in rows]):.1f}")
    print(f"  edi_col 中位 {st.median([r['edi_col'] for r in rows]):.1f}")
    if a.json:
        json.dump(dict(arm=a.arm, dir=a.dir, n=len(rows), n_contact_seeds=n_contact,
                       med_edi=st.median([r["edi"] for r in rows]),
                       med_edi_col=st.median([r["edi_col"] for r in rows]),
                       rows=rows), open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
