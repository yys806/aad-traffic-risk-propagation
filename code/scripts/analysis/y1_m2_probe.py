#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2 探针（离线，零仿真）：为什么净距变大、Δv² 还能赢？只在源道窗口内做。

回答四问：
  Q1 源道窗口内，Δv² 与 1/(2g) 谁在动？均值 DRAC 变了多少？
  Q2 既然 EDI 是阈值泛函，增量到底来自「更多帧越过阈值」还是「越过时更猛」？
  Q3 增量是不是由极少数帧/车撑着（集中度）？
  Q4 离开源道的是快车还是慢车（组成）？

口径：锚点 t=20 s 源车位置；窗口 (400,1500] m；只统计当时的 lane 0；
      净距 g = 同车道前车 − 车长 5 m；DRAC 用 npz 自带数组（权威）。
"""
import argparse
import json
import os

import numpy as np

L = 15000.0
DT = 0.05
KS = 400
CAR_LEN = 5.0
TH, CAP = 3.4, 5.6
D_LO, D_HI = 400.0, 1500.0


def lane0_stats(path, ev_path=None):
    z = np.load(path)
    X, V, LN, D = z["x"], z["v"], z["lane"], z["drac"]
    anchor = float(X[KS, 0])
    out = dict(n_frames=0, n_dv=0, s_dv=0.0, s_dv2=0.0, s_inv2g=0.0,
               s_drac=0.0, n_th=0, s_excess=0.0, edi=0.0,
               drac_list=[], dv_th_list=[], g_th_list=[])
    for k in range(KS, X.shape[0]):
        x = np.asarray(X[k]); v = np.asarray(V[k]); lane = np.asarray(LN[k])
        drac = np.asarray(D[k])
        d = (anchor - x[1:]) % L
        m = (d > D_LO) & (d <= D_HI) & (lane[1:] == 0)
        idx = np.where(m)[0] + 1
        if idx.size == 0:
            continue
        out["n_frames"] += int(idx.size)
        dr = drac[idx]
        out["s_drac"] += float(dr.sum())
        out["edi"] += float(np.clip(dr - TH, 0.0, CAP).sum()) * DT
        thr = dr > TH
        out["n_th"] += int(thr.sum())
        if thr.any():
            out["s_excess"] += float(np.clip(dr[thr] - TH, 0.0, CAP).sum())
        # 前车（同车道、紧前）——按车道排序后取 roll，避免逐车搜索
        gap = np.full(x.size, np.inf)
        dv_arr = np.full(x.size, np.nan)
        for ln in range(int(lane.max()) + 1):
            sel = np.where(lane == ln)[0]
            if sel.size < 2:
                continue
            order = sel[np.argsort(x[sel])]
            lead = np.roll(order, -1)
            dx = (x[lead] - x[order]) % L
            dx[dx <= 0] = L
            gap[order] = dx - CAR_LEN
            dv_arr[order] = v[order] - v[lead]
        gi = gap[idx]; dvi = dv_arr[idx]
        ok = np.isfinite(gi) & (gi > 0) & (dvi > 0)
        if ok.any():
            out["n_dv"] += int(ok.sum())
            out["s_dv"] += float(dvi[ok].sum())
            out["s_dv2"] += float((dvi[ok] ** 2).sum())
            out["s_inv2g"] += float((1.0 / (2.0 * gi[ok])).sum())
            thr_i = drac[idx] > TH
            sel2 = ok & thr_i
            if sel2.any():
                out["dv_th_list"].extend(dvi[sel2].tolist())
                out["g_th_list"].extend(gi[sel2].tolist())
        # 分位用：抽样保存（每帧最多存 60 个）
        if idx.size:
            out["drac_list"].append(dr[np.random.default_rng(k).choice(
                idx.size, size=min(idx.size, 60), replace=False)])
    return out


def summarise(o):
    r = {}
    r["n_frames"] = o["n_frames"]
    r["mean_drac"] = o["s_drac"] / max(o["n_frames"], 1)
    r["n_closing"] = o["n_dv"]
    r["mean_dv"] = o["s_dv"] / max(o["n_dv"], 1)
    r["E_dv2"] = o["s_dv2"] / max(o["n_dv"], 1)
    r["E_inv2g"] = o["s_inv2g"] / max(o["n_dv"], 1)
    r["n_th"] = o["n_th"]
    r["s_excess"] = o["s_excess"]
    r["p_th"] = o["n_th"] / max(o["n_frames"], 1)
    r["mean_excess_given_th"] = o["s_excess"] / max(o["n_th"], 1)
    r["edi"] = o["edi"]
    if o["drac_list"]:
        a = np.concatenate(o["drac_list"])
        r["drac_p50"] = float(np.percentile(a, 50))
        r["drac_p99"] = float(np.percentile(a, 99))
        r["drac_p999"] = float(np.percentile(a, 99.9))
        r["drac_max"] = float(a.max())
    if o["dv_th_list"]:
        r["dv_when_th"] = float(np.mean(o["dv_th_list"]))
        r["g_when_th"] = float(np.mean(o["g_th_list"]))
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    ap.add_argument("--arm", default="V2A1", help="处理臂文件名前缀")
    ap.add_argument("--base-dir", default=None,
                    help="A0 基线所在目录；缺省与 --dir 相同（对照臂不受处理影响时可复用）")
    a = ap.parse_args()
    # 2026-12-12：支持 "240-259" 与 "240-241,243-259"。
    # 排除碰撞种子（contact>0）时必需——探针原先只认连续区间，没法剔种子。
    seeds = []
    for _part in a.seeds.split(","):
        _p = _part.strip()
        if not _p:
            continue
        if "-" in _p:
            _lo, _hi = _p.split("-")
            seeds.extend(range(int(_lo), int(_hi) + 1))
        else:
            seeds.append(int(_p))
    seeds = sorted(set(seeds))
    agg = {"A0": None, a.arm: None}
    for s in seeds:
        for arm in ("A0", a.arm):
            src = a.dir if (arm != "A0" or a.base_dir is None) else a.base_dir
            p = os.path.join(src, f"{arm}_{s}.npz")
            if not os.path.exists(p):
                continue
            o = lane0_stats(p)
            if agg[arm] is None:
                agg[arm] = o
            else:
                for k2, v2 in o.items():
                    if isinstance(v2, list):
                        agg[arm][k2].extend(v2)
                    elif isinstance(v2, (int, float)):
                        agg[arm][k2] += v2
        print(f"  seed {s} 完成", flush=True)

    A, B = summarise(agg["A0"]), summarise(agg[a.arm])
    print(f"\n=== 源道窗口统计（{len(seeds)} 种子）===")
    print(f"{'量':26s}{'A0':>12s}{'V2A1':>12s}{'比':>8s}")
    for k2, lab in (("n_frames", "车-帧（源道窗口内）"), ("mean_drac", "平均 DRAC"),
                    ("n_closing", "接近车-帧(Δv>0)"), ("mean_dv", "接近时平均 Δv"),
                    ("E_dv2", "E[Δv²]"), ("E_inv2g", "E[1/(2g)]"),
                    ("p_th", "DRAC>3.4 占比"), ("mean_excess_given_th", "越阈后平均超额"),
                    ("edi", "EDI"), ("drac_p50", "DRAC P50"), ("drac_p99", "DRAC P99"),
                    ("drac_p999", "DRAC P99.9"), ("drac_max", "DRAC 最大"),
                    ("dv_when_th", "越阈帧的平均 Δv"), ("g_when_th", "越阈帧的平均净距")):
        if k2 not in A:
            continue
        av, bv = A[k2], B[k2]
        print(f"{lab:26s}{av:12.4f}{bv:12.4f}{(bv/av if av else float('nan')):8.3f}")

    # EDI 增量分解：ΔEDI = Δ(n_th)×ēa + n_th_b×Δē  （对称分解）
    na, nb = A.get("n_th", 0), B.get("n_th", 0)
    ea, eb = A.get("mean_excess_given_th", 0), B.get("mean_excess_given_th", 0)
    d_n = (nb - na) * 0.5 * (ea + eb) * DT
    d_e = 0.5 * (na + nb) * (eb - ea) * DT
    print(f"\n=== EDI 增量分解（dt={DT}）===")
    print(f"越阈帧数：{na:.0f} → {nb:.0f}（×{nb/max(na,1):.2f}）")
    print(f"越阈后平均超额：{ea:.3f} → {eb:.3f}（×{eb/max(ea,1e-9):.2f}）")
    tot_d = d_n + d_e
    sh = lambda x: f"{100*x/tot_d:.0f}%" if abs(tot_d) > 1e-6 else "—"
    print(f"来自「更多帧越阈」：{d_n:+.2f}（{sh(d_n)}）")
    print(f"来自「越阈更猛」  ：{d_e:+.2f}（{sh(d_e)}）")
    json.dump(dict(A0=A, V2A1=B, arm=a.arm, decomp=dict(d_from_count=d_n, d_from_excess=d_e)),
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")


if __name__ == "__main__":
    main()
