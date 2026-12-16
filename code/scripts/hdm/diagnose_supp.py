#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD 2.4.3 补充诊断：回答 Gemini 指出的三个漏洞。

1) 细分 t0 位置来源：(1500,3000] / (3000,5000] / (5000,6000]，看那「下游本地 68 辆」里
   有多少其实是远上游来车（140 s 内相对行程约 2660 m）。
2) 高风险帧的交互角色：该车在最近 6 s 内是否换过道（刚回并/刚切入），区分「集中回并」
   与「追上既有车流」。
3) 0–20 s 的早期增量由哪类车贡献。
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
LOOKBACK = int(round(6.0 / DT))     # 6 秒窗口看是否刚换道
ORIGIN_BINS = [(0, 400), (400, 1500), (1500, 3000), (3000, 5000), (5000, 6000)]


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


def main() -> int:
    D = sys.argv[1] if len(sys.argv) > 1 else str(_repo / "code/outputs/replay/aad-verify-1202")
    origin_cnt = {f"{a}-{b}": 0 for a, b in ORIGIN_BINS}
    role = {"changed_6s": 0.0, "steady": 0.0}
    role_cnt = {"changed_6s": 0, "steady": 0}
    early = {"changed_6s": 0.0, "steady": 0.0}
    per_seed = []

    for s in range(203, 235):
        b = load(D, s, "10"); h = load(D, s, "11b")
        if b is None or h is None:
            continue
        t0 = t0_of(b)
        if t0 is None:
            continue
        x10, x11 = b["x"], h["x"]
        lane10, lane11 = b["lane"], h["lane"]
        dr10, dr11 = b["drac"], h["drac"]
        d0_10 = (x10[t0, 0] - x10[t0]) % L
        delta_sum = 0.0

        for k in range(t0, x11.shape[0]):
            t_sec = (k - t0) * DT
            ds = (x11[t0, 0] - x11[k]) % L                 # 与 verify 口径一致：用 11b 自己的锚？
            # 统一用 10 臂锚（同种子同 t0）
            ds = (x10[t0, 0] - x11[k]) % L
            m = (ds > 3000.0) & (ds <= 6000.0) & (np.arange(len(ds)) != 0)
            if not m.any():
                continue
            idx = np.where(m)[0]
            dr = dr11[k][idx]
            ok = np.isfinite(dr)
            ex = np.minimum(np.maximum(dr[ok] - TH, 0.0), CAP)
            for j, vid in enumerate(idx[ok]):
                if ex[j] <= 0:
                    continue
                # 只看 11b 相对 10 的净增（同帧同车，10 臂该车也可能有超额）
                e10 = 0.0
                if vid < dr10.shape[1]:
                    v10 = dr10[k][vid]
                    if np.isfinite(v10):
                        e10 = float(min(max(v10 - TH, 0.0), CAP))
                net = float(ex[j]) - e10
                if net <= 0:
                    continue
                delta_sum += net * DT
                # 1) t0 来源细分
                if vid < len(d0_10):
                    d0v = float(d0_10[vid])
                    for a, bb in ORIGIN_BINS:
                        if a <= d0v < bb:
                            origin_cnt[f"{a}-{bb}"] += 1
                            break
                # 2) 交互角色：最近 6 s 是否换过道
                k0 = max(t0, k - LOOKBACK)
                seg = lane11[k0:k + 1, vid]
                changed = bool(np.any(seg[1:] != seg[:-1]))
                key = "changed_6s" if changed else "steady"
                role_cnt[key] += 1
                role[key] += net * DT
                if t_sec < 20.0:
                    early[key] += net * DT
        per_seed.append((s, delta_sum))

    print(f"种子 {len(per_seed)}，净增合计 {sum(v for _, v in per_seed):+.2f}")
    print("\n1) 高风险净增帧的车辆 t0 位置分布（辆·帧次）：")
    for k, v in origin_cnt.items():
        print(f"   {k:>12} m : {v}")
    print("\n2) 交互角色（按净增 DRAC 积分）：")
    tot = role["changed_6s"] + role["steady"]
    for k in role:
        print(f"   {k:>12} : {role[k]:+7.2f}  ({role[k]/tot*100:.0f}%)  帧次 {role_cnt[k]}")
    print("\n3) 0–20 s 早期增量：")
    et = early["changed_6s"] + early["steady"]
    for k in early:
        print(f"   {k:>12} : {early[k]:+7.2f}  ({(early[k]/et*100 if et else 0):.0f}%)")
    json.dump(dict(origin=origin_cnt, role=role, role_cnt=role_cnt, early=early,
                   per_seed=per_seed), open(os.path.join(D, "diag_supp.json"), "w",
                                            encoding="utf-8"), ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
