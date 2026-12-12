#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y1 逐车归账（离线，零仿真）：+134 的区域 EDI 增量到底落在哪些车上。

背景：事件级配对（`y1_event_accounting.py`）发现，换道车**身后的直接后车** EDI 反而下降
（种子 240：111 条事件配对，增量合计 −0.469，正值比例 0%）。所以 M1 最初写的
「后车追填→更猛逼近」不是增量的来源。本脚本改为逐车归账，回答：

  Q1 增量集中在少数车还是摊在很多车？
  Q2 这些车自己换过道吗？（换道者在源道 → 目标道的角色）
  Q3 它们的前车在换道臂里是否变了？（前车换成更慢的车 → Δv 大）
  Q4 它们到源车（堵点）的距离分布如何？

口径：锚点 t=20 s 源车位置；窗口 (400,1500] m；EDI = dt·Σ clip(DRAC−3.4, 0, 5.6)。
"""
import argparse
import os

import numpy as np

L = 15000.0
DT = 0.05
KS = 400
CAR_LEN = 5.0
DRAC_TH = 3.4
CAP = 5.6
D_LO, D_HI = 400.0, 1500.0


def leader_idx(x, lane, i):
    same = np.where(lane == lane[i])[0]
    dx = (x[same] - x[i]) % L
    dx[dx <= 0] = np.inf
    if not np.isfinite(dx).any():
        return -1
    return int(same[int(np.argmin(dx))])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    acc = {}
    tot = dict(d_pos=0.0, d_neg=0.0, n_seed=0)
    for s in seeds:
        pt, pa = os.path.join(a.dir, f"V2A1_{s}.npz"), os.path.join(a.dir, f"A0_{s}.npz")
        if not (os.path.exists(pt) and os.path.exists(pa)):
            print(f"[跳过] seed {s}")
            continue
        zt, za = np.load(pt), np.load(pa)
        Xt, Vt, Lt, Dt = zt["x"], zt["v"], zt["lane"], zt["drac"]
        Xa, La, Da = za["x"], za["lane"], za["drac"]
        anchor = float(Xt[KS, 0])
        anchor_a = float(Xa[KS, 0])   # 2026-12-12：A0 自己的锚点
        n_f, N = Xt.shape
        edi_t = np.zeros(N); edi_a = np.zeros(N)
        lc_t = np.zeros(N, dtype=bool)
        lc_a = np.zeros(N, dtype=bool)
        lead_changed = np.zeros(N, dtype=bool)
        in_win_cnt = np.zeros(N)
        dist_sum = np.zeros(N)
        for k in range(KS, n_f):
            xt = np.asarray(Xt[k]); lt = np.asarray(Lt[k]); dt_ = np.asarray(Dt[k])
            xa = np.asarray(Xa[k]); la = np.asarray(La[k]); da = np.asarray(Da[k])
            # 2026-12-12 修：两臂各用自己的位置判区内（旧版用治疗臂 inz 同时决定 A0 累计哪些车，
            # 会漏掉「A0 在区内但 V2A1 不在」的车，导致逐车 ΔEDI 之和不闭合）。
            d_t = (anchor - xt[1:]) % L
            d_a = (anchor_a - xa[1:]) % L
            idx_t = np.where((d_t > D_LO) & (d_t <= D_HI))[0] + 1
            idx_a = np.where((d_a > D_LO) & (d_a <= D_HI))[0] + 1
            if idx_t.size == 0 and idx_a.size == 0:
                continue
            if idx_t.size:
                edi_t[idx_t] += np.minimum(np.maximum(dt_[idx_t] - DRAC_TH, 0.0), CAP) * DT
                in_win_cnt[idx_t] += 1
                dist_sum[idx_t] += d_t[idx_t - 1]
            if idx_a.size:
                edi_a[idx_a] += np.minimum(np.maximum(da[idx_a] - DRAC_TH, 0.0), CAP) * DT
            for i in idx_t:
                if k > KS and lt[i] != np.asarray(Lt[k - 1])[i]:
                    lc_t[i] = True
            for i in idx_a:
                if k > KS and la[i] != np.asarray(La[k - 1])[i]:
                    lc_a[i] = True
            if k > KS:
                prev_t = np.asarray(Lt[k - 1]); prev_a = np.asarray(La[k - 1])
                for i in np.union1d(idx_t, idx_a):
                    jt = leader_idx(xt, lt, i) if lt[i] == prev_t[i] else -1
                    ja = leader_idx(xa, la, i) if la[i] == prev_a[i] else -1
                    if jt >= 0 and ja >= 0 and jt != ja:
                        lead_changed[i] = True
        d_edi = edi_t - edi_a
        pos = int((d_edi > 0).sum()); neg = int((d_edi < 0).sum())
        tot["d_pos"] += float(d_edi[d_edi > 0].sum())
        tot["d_neg"] += float(d_edi[d_edi < 0].sum())
        tot["n_seed"] += 1
        # 分组
        for grp, mask in (("自己换道", lc_t & ~lc_a),
                          ("自己没换道", ~lc_t),
                          ("两臂都换道", lc_t & lc_a),
                          ("前车变了", lead_changed),
                          ("前车没变", ~lead_changed)):
            m = mask & (in_win_cnt > 0)
            e = acc.setdefault(grp, dict(n=0, d_edi=0.0))
            e["n"] += int(m.sum()); e["d_edi"] += float(d_edi[m].sum())
        # 集中度：前 10% 车占多少
        order = np.argsort(-np.abs(d_edi))
        k10 = max(1, int(0.1 * max(int((in_win_cnt > 0).sum()), 1)))
        top10 = float(d_edi[order[:k10]].sum())
        acc.setdefault("_conc", dict(n=0, d_edi=0.0, top10=0.0))
        acc["_conc"]["n"] += 1
        acc["_conc"]["d_edi"] += float(d_edi.sum())
        acc["_conc"]["top10"] += top10
        print(f"  seed {s}: 增量 {d_edi.sum():+8.3f}  为正 {pos} 为负 {neg}  前10%车占 {top10:+.1f}", flush=True)

    print(f"\n=== 20 种子合计 ===")
    print(f"总增量 {tot['d_pos'] + tot['d_neg']:+.2f}（正 {tot['d_pos']:+.2f} / 负 {tot['d_neg']:+.2f}）")
    print(f"前 10% 车贡献 {acc['_conc']['top10']:+.2f}，占总增量 "
          f"{100*acc['_conc']['top10']/max(acc['_conc']['d_edi'],1e-9):.1f}%")
    print(f"\n{'分组':12s}{'车-种子数':>10s}{'ΔEDI 合计':>12s}{'占比':>9s}")
    T = acc["_conc"]["d_edi"]
    for g in ("自己换道", "自己没换道", "两臂都换道", "前车变了", "前车没变"):
        e = acc.get(g)
        if not e:
            continue
        print(f"{g:12s}{e['n']:10d}{e['d_edi']:12.2f}{100*e['d_edi']/max(T,1e-9):8.1f}%")

    import json
    out = dict(totals=tot, groups={k: v for k, v in acc.items()},
               note="正负分开报；分组非互斥，不能相加")
    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")


if __name__ == "__main__":
    main()
