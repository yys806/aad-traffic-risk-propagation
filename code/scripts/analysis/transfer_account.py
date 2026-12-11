#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 转移账重算（任务 1.1.0）。

按 0.5.7 的口径把全环风险拆成三块，逐种子计算 V2A1 − A0 的增量，
并验证「三块之和 = 全环」这条会计恒等式在新版（v2 七缺陷修复后）是否仍成立。

块定义（0.5.7 §3.3）：
  - 源车：vid == 0
  - 队列组：t0 时在源车上游 0–1500 m（含 1500）
  - 上游组：t0 时在源车上游 >1500 m

EDI 定义（0.8.1）：dt × Σ_frames min(max(DRAC − 3.4, 0), 5.6)

用法：
  python transfer_account.py --a0 <A0 目录> --v2 <V2A1 目录> --out <json>
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as st

import numpy as np

L_RING = 15000.0
DT = 0.05
K0 = 400          # t = 20 s
DRAC_LO, DRAC_HI = 3.4, 5.6
QUEUE_RANGE = 1500.0


def gap_mask(x: np.ndarray, lane: np.ndarray, veh_len: float = 5.0) -> np.ndarray:
    """逐帧逐车算「到前车的净距」，返回净距 > 0 的掩码（0.8.1 口径）。

    同车道按 x 排序，环形取首尾相接；净距 = 前车 x − 本车 x − 车长。
    """
    T, N = x.shape
    ok = np.zeros((T, N), dtype=bool)
    for f in range(T):
        xf, lf = x[f], lane[f]
        for ln in np.unique(lf):
            idx = np.where(lf == ln)[0]
            if idx.size < 2:
                ok[f, idx] = True
                continue
            order = idx[np.argsort(xf[idx])]
            xs = xf[order]
            gaps = np.empty(xs.size, dtype=np.float64)
            gaps[:-1] = xs[1:] - xs[:-1] - veh_len
            gaps[-1] = (xs[0] + L_RING) - xs[-1] - veh_len
            ok[f, order] = gaps > 0.0
    return ok


def edi_per_vehicle(drac: np.ndarray, mask: np.ndarray | None = None) -> np.ndarray:
    """drac: (T, N) → (N,) 累计风险，按 dt × Σ clip(DRAC) 计；mask 为净距>0。"""
    clipped = np.clip(drac - DRAC_LO, 0.0, DRAC_HI)   # 0.8.1 原文：min(max(DRAC−3.4,0), 5.6)
    if mask is not None:
        clipped = np.where(mask, clipped, 0.0)
    return DT * clipped.sum(axis=0)


def blocks_for(npz_path: str):
    d = np.load(npz_path)
    x, drac = d["x"], d["drac"]
    x0 = x[K0]
    x_src = x0[0]
    up = (x_src - x0) % L_RING          # 上游距离（沿环）
    mask = gap_mask(x[K0:], d["lane"][K0:])
    edi = edi_per_vehicle(drac[K0:], mask)
    is_src = np.zeros(len(x0), dtype=bool)
    is_src[0] = True
    queue = (~is_src) & (up <= QUEUE_RANGE)
    upstream = (~is_src) & (up > QUEUE_RANGE)
    return dict(
        src=float(edi[is_src].sum()),
        queue=float(edi[queue].sum()),
        upstream=float(edi[upstream].sum()),
        total=float(edi.sum()),
        n_queue=int(queue.sum()),
        n_up=int(upstream.sum()),
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a0", required=True)
    ap.add_argument("--v2", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    lo, hi = a.seeds.split("-")
    seeds = range(int(lo), int(hi) + 1)

    rows = []
    for s in seeds:
        p_a0 = os.path.join(a.a0, f"A0_{s}.npz")
        p_v2 = os.path.join(a.v2, f"V2A1_{s}.npz")
        if not (os.path.exists(p_a0) and os.path.exists(p_v2)):
            print(f"[skip] seed {s}: 缺 npz")
            continue
        b0, b2 = blocks_for(p_a0), blocks_for(p_v2)
        rows.append(dict(
            seed=s,
            d_src=b2["src"] - b0["src"],
            d_queue=b2["queue"] - b0["queue"],
            d_up=b2["upstream"] - b0["upstream"],
            d_total=b2["total"] - b0["total"],
            n_queue=b2["n_queue"],
            n_up=b2["n_up"],
        ))

    if not rows:
        raise SystemExit("没有任何可用种子")

    def agg(k):
        v = [r[k] for r in rows]
        return dict(mean=st.mean(v), median=st.median(v), lo=min(v), hi=max(v))

    out = dict(
        n=len(rows),
        seeds=[r["seed"] for r in rows],
        blocks={k: agg(k) for k in ("d_src", "d_queue", "d_up", "d_total")},
        n_veh=dict(queue=rows[0]["n_queue"], upstream=rows[0]["n_up"]),
        rows=rows,
    )
    # 会计恒等式：逐种子三块之和 == 全环
    resid = [abs(r["d_src"] + r["d_queue"] + r["d_up"] - r["d_total"]) for r in rows]
    out["identity_max_abs_residual"] = max(resid)

    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

    print(f"n = {out['n']} 种子；车数：队列 {out['n_veh']['queue']} / 上游 {out['n_veh']['upstream']}")
    print(f"{'块':8s}{'均值':>10s}{'中位':>10s}{'最小':>10s}{'最大':>10s}")
    for k, name in (("d_src", "源车"), ("d_queue", "队列组"), ("d_up", "上游组"), ("d_total", "全环")):
        b = out["blocks"][k]
        print(f"{name:8s}{b['mean']:10.1f}{b['median']:10.1f}{b['lo']:10.1f}{b['hi']:10.1f}")
    print(f"会计恒等式最大残差 = {out['identity_max_abs_residual']:.3e}")


if __name__ == "__main__":
    main()
