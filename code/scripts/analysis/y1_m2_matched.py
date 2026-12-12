#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2 共同覆盖检查（离线，零仿真）：方差上升是不是"换了批车"造成的？

外部评审（GPT，2026-12-11 23:03）指出本报告最大的漏洞：
  源道车-帧是**处理后筛出来的**——消息与换道改变了谁还在源道、跟着哪辆前车、
  何时进出观测窗；即使同一批车的闭合速度分布没有展宽，混合比例变化也能让汇总方差与尾部上升。

本脚本用「双臂共同覆盖」口径复核：
  每一帧、只看**两臂都在源道且在窗口内**的同一批车（按 veh_id 求交集），
  重新计算 Var(Δv) / E[1/(2g)] / 越阈占比 / EDI。
  若共同覆盖口径下结论不变 → 方差上升不是组成变化造成的。

同时报告：
  · 覆盖率 = Σ|交集| / Σ|并集|
  · 每帧平均交集车数
  · 共同车里「前车身份发生变化」的比例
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


def lane_gap_dv(x, v, lane, ln=0):
    """返回 (gap, dv, lead_id)；非该车道为 nan / -1。"""
    gap = np.full(x.size, np.nan)
    dv = np.full(x.size, np.nan)
    lead_id = np.full(x.size, -1)
    sel = np.where(lane == ln)[0]
    if sel.size >= 2:
        order = sel[np.argsort(x[sel])]
        lead = np.roll(order, -1)
        dx = (x[lead] - x[order]) % L
        dx[dx <= 0] = L
        gap[order] = dx - CAR_LEN
        dv[order] = v[order] - v[lead]
        lead_id[order] = lead
    return gap, dv, lead_id


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    acc = {k: 0.0 for k in ("n_com", "n_uni", "n_a", "n_v",
                            "dv2_a", "dv2_v", "dv_a", "dv_v",
                            "inv_a", "inv_v", "n_th_a", "n_th_v",
                            "edi_a", "edi_v", "lead_changed", "n_lead",
                            "ndv_a", "ndv_v")}
    per_seed = []
    for s in seeds:
        pt, pa = os.path.join(a.dir, f"V2A1_{s}.npz"), os.path.join(a.dir, f"A0_{s}.npz")
        if not (os.path.exists(pt) and os.path.exists(pa)):
            print(f"[跳过] {s}")
            continue
        zt, za = np.load(pt), np.load(pa)
        # 关键：npz 成员每次下标访问都会重新解压，必须先整体取出
        Xt, Vt, Lt, Dt = zt["x"], zt["v"], zt["lane"], zt["drac"]
        Xa, Va, La, Da = za["x"], za["v"], za["lane"], za["drac"]
        anchor = float(Xt[KS, 0])
        anchor_a = float(Xa[KS, 0])   # 2026-12-12：A0 自己的锚点（源车位置两臂应相同，仍独立取以防万一）
        sr = dict(edi_a=0.0, edi_v=0.0, n_com=0, n_uni=0, n_it=0, n_ia=0)
        for k in range(KS, Xt.shape[0]):
            xt = np.asarray(Xt[k]); vt = np.asarray(Vt[k])
            lt = np.asarray(Lt[k]); dt_ = np.asarray(Dt[k])
            xa = np.asarray(Xa[k]); va = np.asarray(Va[k])
            la = np.asarray(La[k]); da = np.asarray(Da[k])
            # 2026-12-12 修：两臂各用自己的位置判「是否在目标区」。
            # 旧写法 `d = (anchor - xt[1:]) % L; inz = ...` 之后把同一个 inz 也用来筛 A0，
            # 等于「用治疗臂的窗口套住 A0 的同索引元素」——既不是 A0 的真实区内集合，
            # 也让「共同覆盖 99.9%」成为脚本产物（真实上界 88.67%，见 1.4.9）。
            dt_vec = (anchor - xt[1:]) % L
            da_vec = (anchor_a - xa[1:]) % L
            inz_t = (dt_vec > D_LO) & (dt_vec <= D_HI)
            inz_a = (da_vec > D_LO) & (da_vec <= D_HI)
            it = np.where(inz_t & (lt[1:] == 0))[0] + 1
            ia = np.where(inz_a & (la[1:] == 0))[0] + 1
            sr["n_it"] += int(it.size)
            sr["n_ia"] += int(ia.size)
            if it.size == 0 or ia.size == 0:
                continue
            com = np.intersect1d(it, ia, assume_unique=True)
            if com.size == 0:
                continue
            ga, dva, lida = lane_gap_dv(xa, va, la, 0)
            gt, dvt, lidt = lane_gap_dv(xt, vt, lt, 0)
            for tag, g, dv, dr, II in (("a", ga, dva, da, com), ("v", gt, dvt, dt_, com)):
                ok = np.isfinite(g[II]) & (g[II] > 0) & (dv[II] > 0)
                if ok.any():
                    acc[f"dv2_{tag}"] += float((dv[II][ok] ** 2).sum())
                    acc[f"dv_{tag}"] += float(dv[II][ok].sum())
                    acc[f"inv_{tag}"] += float((1.0 / (2.0 * g[II][ok])).sum())
                    acc[f"ndv_{tag}"] += int(ok.sum())
                acc[f"n_th_{tag}"] += int((dr[II] > TH).sum())
                acc[f"edi_{tag}"] += float(np.clip(dr[II] - TH, 0, CAP).sum()) * DT
                acc[f"n_{tag}"] += int(II.size)
            valid = (lida[com] >= 0) & (lidt[com] >= 0)
            acc["n_lead"] += int(valid.sum())
            acc["lead_changed"] += int((lida[com][valid] != lidt[com][valid]).sum())
            acc["n_com"] += int(com.size)
            acc["n_uni"] += int(np.union1d(it, ia).size)
            sr["edi_a"] += float(np.clip(da[com] - TH, 0, CAP).sum()) * DT
            sr["edi_v"] += float(np.clip(dt_[com] - TH, 0, CAP).sum()) * DT
            sr["n_com"] += int(com.size)
            sr["n_uni"] += int(it.size + ia.size - com.size)
        per_seed.append(sr)
        print(f"  seed {s}: 共同车-帧 {sr['n_com']}  并集 {sr['n_uni']}  "
              f"EDI {sr['edi_a']:.1f}->{sr['edi_v']:.1f}", flush=True)

    # 口径：Var/均值只在「接近帧（Δv>0）」上算，与 y1_m2_probe 一致
    n_a, n_v = acc["ndv_a"], acc["ndv_v"]
    ma, mv = acc["dv_a"] / n_a, acc["dv_v"] / n_v
    ea, ev = acc["dv2_a"] / n_a, acc["dv2_v"] / n_v
    print(f"\n=== 共同覆盖口径（两臂都在这条道、都在窗内的同一批车）===")
    print(f"共同车-帧 {acc['n_com']:.0f}；并集 {acc['n_uni']:.0f}；覆盖率 {acc['n_com']/max(acc['n_uni'],1):.3f}")
    print(f"其中接近帧（Δv>0）A0 {acc['ndv_a']:.0f} / V2A1 {acc['ndv_v']:.0f}")

    print(f"{'量':22s}{'A0':>12s}{'V2A1':>12s}{'比':>8s}")
    var_a, var_v = ea - ma**2, ev - mv**2
    rows = [("平均 Δv", ma, mv), ("E[Δv²]", ea, ev), ("Var(Δv)", var_a, var_v),
            ("E[1/(2g)]", acc["inv_a"]/n_a, acc["inv_v"]/n_v),
            ("DRAC>3.4 占比", acc["n_th_a"]/acc["n_a"], acc["n_th_v"]/acc["n_v"]),
            ("EDI", acc["edi_a"], acc["edi_v"])]
    for lab, av, bv in rows:
        print(f"{lab:22s}{av:12.4f}{bv:12.4f}{(bv/av if av else float('nan')):8.3f}")
    print(f"\n共同车里前车身份发生变化的比例 {acc['lead_changed']/max(acc['n_lead'],1):.3%}")

    json.dump(dict(acc=acc, per_seed=per_seed,
                   var_a=var_a, var_v=var_v, mean_dv_a=ma, mean_dv_v=mv),
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")


if __name__ == "__main__":
    main()
