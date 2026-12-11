#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y1 指标分析（离线，零仿真）：DRAC↑ 与 TTC↓ 的方向矛盾拆解 + 非减速独立指标。

口径（与官方 `run_076_periodic.py:zone_edi` 对齐，**已实测复现**）：
  · 锚点 = t=20 s 那一帧的源车位置（fixed，不随源车移动）
  · 目标区 = 锚点上游 (400, 1500] m，统计**所有车道**
  · EDI = dt · Σ min(max(DRAC − 3.4, 0), 5.6)，dt = 0.05
  · 复现验证：s240 A0 = 96.3504（官方 96.3504）、V2A1 = 192.1796（官方 192.1797）

恒等式（本脚本逐车-帧核验）：
    DRAC = Δv²/(2g)，TTC = g/Δv  ⟹  DRAC = Δv / (2·TTC)
所以「DRAC>3.4 变多」与「TTC<2 变少」不是矛盾：DRAC>3.4 ⟺ TTC < Δv/6.8，
两者是同一 (Δv, TTC) 平面上的两条不同判据。

车头净距口径：同车道前车，g = (x_lead − x_self) mod L − 5.0（车长）。
已实测：用此口径重建的 DRAC 与 npz 内 `drac` 一致率 94–98%（最大差 1e-4）。

独立指标（**不含任何减速度量**）：THW = g/v_self、净距 <10 m 占比、接近车-帧占比。

用法：
  python y1_metric_decomp.py --dir <含 A0_*.npz 与 V2A1_*.npz> --seeds 240-259 --out r.json
"""
import argparse
import json
import os

import numpy as np

L = 15000.0
DT = 0.05
KS = 400                   # t = 20 s
D_LO, D_HI = 400.0, 1500.0
CAR_LEN = 5.0
DRAC_TH, DRAC_CAP = 3.4, 5.6
TTC_TH = 2.0
BINS = ("<1", "1-2", "2-5", "5-10", ">10")


def leaders(x, v, lane):
    """同车道前车：返回 gap（净距，扣车长 5 m）、dv（自车−前车）。"""
    n = x.size
    gap = np.full(n, np.inf)
    dv = np.full(n, np.nan)
    for ln in range(int(np.max(lane)) + 1):
        idx = np.where(lane == ln)[0]
        if idx.size < 2:
            continue
        order = idx[np.argsort(x[idx])]
        lead = np.roll(order, -1)
        dx = (x[lead] - x[order]) % L
        dx[dx <= 0] = L
        gap[order] = dx - CAR_LEN
        dv[order] = v[order] - v[lead]
    return gap, dv


def analyse(path):
    z = np.load(path)
    X, V, LN, D = z["x"], z["v"], z["lane"], z["drac"]
    anchor = float(X[KS, 0])
    acc = dict(cf_all=0, cf_exp=0, cf_drac=0, cf_ttc2=0, cf_thw1=0, cf_gap10=0,
               edi=0.0, dv_sum=0.0, ident_max=0.0, ttc_bins={},
               src_cf_all=0, src_cf_drac=0, src_edi=0.0, gap_med_n=0, gap_med=0.0)
    for k in range(KS, X.shape[0]):
        x = np.asarray(X[k]); v = np.asarray(V[k]); lane = np.asarray(LN[k])
        drac = np.asarray(D[k])
        d = (anchor - x[1:]) % L
        inz = (d > D_LO) & (d <= D_HI)
        if not inz.any():
            continue
        gap_all, dv_all = leaders(x, v, lane)
        g = gap_all[1:]; dvv = dv_all[1:]; vself = v[1:]
        dr = drac[1:]
        acc["cf_all"] += int(inz.sum())
        acc["edi"] += float(np.minimum(np.maximum(dr[inz] - DRAC_TH, 0.0),
                                       DRAC_CAP).sum()) * DT
        acc["cf_drac"] += int((dr[inz] > DRAC_TH).sum())
        gi, dvi, vi = g[inz], dvv[inz], vself[inz]
        fin = np.isfinite(gi)
        if fin.any():
            acc["gap_med_n"] += int(fin.sum())
            acc["gap_med"] += float(gi[fin].sum())
        # 独立指标（纯位置+速度）
        with np.errstate(invalid="ignore", divide="ignore"):
            thw = np.where(fin & (vi > 0), gi / np.maximum(vi, 1e-9), np.inf)
        acc["cf_thw1"] += int((thw < 1.0).sum())
        acc["cf_gap10"] += int((fin & (gi < 10.0)).sum())
        # 接近 + TTC
        close = fin & (gi > 0) & (dvi > 0)
        acc["cf_exp"] += int(close.sum())
        if close.any():
            gc, dvc = gi[close], dvi[close]
            ttc = gc / dvc
            acc["dv_sum"] += float(dvc.sum())
            acc["cf_ttc2"] += int((ttc < TTC_TH).sum())
            drc = dr[inz][close]
            acc["ident_max"] = max(acc["ident_max"],
                                   float(np.max(np.abs(drc - dvc / (2.0 * ttc)))))
            b = np.select([ttc < 1, ttc < 2, ttc < 5, ttc < 10],
                          BINS[:4], default=">10")
            hi = drc > DRAC_TH
            for nm in BINS:
                m = b == nm
                if not m.any():
                    continue
                e = acc["ttc_bins"].setdefault(nm, dict(n=0, dv=0.0, drac_hi=0))
                e["n"] += int(m.sum())
                e["dv"] += float(dvc[m].sum())
                e["drac_hi"] += int(hi[m].sum())
        # 源道单看
        s = (lane[1:] == 0) & inz
        acc["src_cf_all"] += int(s.sum())
        acc["src_cf_drac"] += int((dr[s] > DRAC_TH).sum())
        acc["src_edi"] += float(np.minimum(np.maximum(dr[s] - DRAC_TH, 0.0),
                                           DRAC_CAP).sum()) * DT
    return acc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))
    res = {"A0": [], "V2A1": []}
    for s in seeds:
        for arm in ("A0", "V2A1"):
            p = os.path.join(a.dir, f"{arm}_{s}.npz")
            if not os.path.exists(p):
                print(f"[跳过] {arm}_{s}.npz")
                continue
            r = analyse(p)
            r["seed"] = s
            res[arm].append(r)
        print(f"  seed {s} 完成", flush=True)

    def agg(arm):
        rs = res[arm]
        if not rs:
            return {}
        T = lambda k: sum(r[k] for r in rs)
        o = {k: T(k) for k in ("cf_all", "cf_exp", "cf_drac", "cf_ttc2", "cf_thw1",
                               "cf_gap10", "edi", "dv_sum", "src_cf_all",
                               "src_cf_drac", "src_edi")}
        o["n_seeds"] = len(rs)
        o["ident_max"] = max(r["ident_max"] for r in rs)
        o["p_exp"] = o["cf_exp"] / o["cf_all"]
        o["p_drac"] = o["cf_drac"] / o["cf_all"]
        o["p_ttc2"] = o["cf_ttc2"] / o["cf_all"]
        o["p_thw1"] = o["cf_thw1"] / o["cf_all"]
        o["p_gap10"] = o["cf_gap10"] / o["cf_all"]
        o["dv_med"] = o["dv_sum"] / o["cf_exp"]
        o["src_p_drac"] = o["src_cf_drac"] / max(o["src_cf_all"], 1)
        o["mean_gap"] = (sum(r["gap_med"] for r in rs) /
                         max(sum(r["gap_med_n"] for r in rs), 1))
        o["edi_med"] = float(np.median([r["edi"] for r in rs]))
        b = {}
        for r in rs:
            for k2, e in r["ttc_bins"].items():
                t = b.setdefault(k2, dict(n=0, dv=0.0, drac_hi=0))
                t["n"] += e["n"]; t["dv"] += e["dv"]; t["drac_hi"] += e["drac_hi"]
        o["ttc_bins"] = b
        return o

    A, B = agg("A0"), agg("V2A1")
    keys = ("cf_all", "cf_exp", "p_exp", "dv_med", "mean_gap", "cf_drac", "p_drac",
            "cf_ttc2", "p_ttc2", "cf_thw1", "p_thw1", "cf_gap10", "p_gap10",
            "edi", "edi_med", "src_p_drac", "src_edi")
    ratio = {k: (B[k] / A[k] if A.get(k) else None) for k in keys}
    json.dump(dict(A0=A, V2A1=B, ratio=ratio, per_seed=res),
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    lab = dict(cf_all="窗口车-帧（全车道）", cf_exp="接近车-帧(Δv>0)", p_exp="接近占比",
               dv_med="接近时平均Δv(m/s)", mean_gap="窗口平均净距(m)",
               cf_drac="DRAC>3.4 车-帧", p_drac="DRAC>3.4 占比",
               cf_ttc2="TTC<2 车-帧", p_ttc2="TTC<2 占比", cf_thw1="THW<1s 车-帧",
               p_thw1="THW<1 占比", cf_gap10="净距<10m 车-帧", p_gap10="净距<10 占比",
               edi="EDI 总量", edi_med="EDI 各种子中位",
               src_p_drac="源道 DRAC>3.4 占比", src_edi="源道 EDI")
    print(f"\n{'量':26s}{'A0':>13s}{'V2A1':>13s}{'比':>8s}")
    for k in keys:
        if k not in A:
            continue
        av, bv = A[k], B[k]
        print(f"{lab[k]:26s}{av:13.4f}{bv:13.4f}{(bv/av if av else float('nan')):8.3f}")
    print(f"\n恒等式 DRAC=Δv/(2·TTC) 最大偏差：A0 {A['ident_max']:.2e}  V2A1 {B['ident_max']:.2e}")
    print(f"\n{'TTC段':7s}{'A0 n':>9s}{'A0 Δv':>8s}{'A0 >3.4%':>10s}"
          f"{'V2A1 n':>9s}{'V2A1 Δv':>9s}{'V2A1 >3.4%':>11s}{'n比':>7s}")
    for nm in BINS:
        ea, eb = A["ttc_bins"].get(nm), B["ttc_bins"].get(nm)
        if not ea or not eb:
            continue
        print(f"{nm:7s}{ea['n']:9d}{ea['dv']/max(ea['n'],1):8.2f}"
              f"{100*ea['drac_hi']/max(ea['n'],1):10.1f}{eb['n']:9d}"
              f"{eb['dv']/max(eb['n'],1):9.2f}{100*eb['drac_hi']/max(eb['n'],1):11.1f}"
              f"{eb['n']/max(ea['n'],1):7.3f}")
    print(f"\n写出 {a.out}")


if __name__ == "__main__":
    main()
