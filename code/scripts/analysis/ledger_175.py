#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 风险分解账本（任务 1.7.5，离线）。

把区域 EDI 增量按**车辆角色**拆成互斥三类，并验证加总闭合。

三类（互斥，按治疗臂 V2A1 的身份判定）：
  R1 收信并换出  —— 在 v2log 收信表里，且在 events.json 里有一次换道
  R2 收信未换出  —— 在 v2log 收信表里，但 events.json 无记录
  R3 未收信      —— 其余全部

注意（与 1.3.4 的区别）：1.3.4 的分组「自己换道 / 没换道 / 前车变了」**不互斥、不能相加**；
本脚本的三类**互斥且必须闭合**，这是 1.7.4 两家评审点名要的那笔账。

口径：锚点 t=20 s 源车位置；窗口 (400,1500] m；EDI = dt·Σ clip(DRAC−3.4, 0, 5.6)；dt=0.05。

用法：
  python ledger_175.py --dir <含 A0_/V2A1_ 的目录> --seeds 240-259 --out <json>
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as st

import numpy as np

L = 15000.0
DT = 0.05
KS = 400
DRAC_TH = 3.4
CAP = 5.6
D_LO, D_HI = 400.0, 1500.0

CLS = ("R1_收信并换出", "R2_收信未换出", "R3_未收信")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-r2", action="store_true",
                    help="v2log 不含逐车收信表时退化为二分类")
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    rows = []
    agg = {c: dict(d_edi=0.0, n=0) for c in CLS}
    agg["R1_收信并换出"]["n_lc_from_msg"] = 0
    agg["R3_未收信"]["n_mobil_lc"] = 0
    missing = []

    for s in seeds:
        pt = os.path.join(a.dir, f"V2A1_{s}.npz")
        pa = os.path.join(a.dir, f"A0_{s}.npz")
        pe = os.path.join(a.dir, f"V2A1_{s}_events.json")
        pv = os.path.join(a.dir, f"V2A1_{s}_v2log.json")
        if not all(os.path.exists(p) for p in (pt, pa, pe)):
            missing.append(s)
            continue

        zt, za = np.load(pt), np.load(pa)
        Xt, Dt, Lt = zt["x"], zt["drac"], zt["lane"]
        Xa, Da, La = za["x"], za["drac"], za["lane"]

        anchor_t = float(Xt[KS, 0])   # 治疗臂自己的锚点（1.4.9 教训：两臂各用自己的）
        anchor_a = float(Xa[KS, 0])

        n_f, N = Xt.shape
        edi_t = np.zeros(N)
        edi_a = np.zeros(N)
        in_win = np.zeros(N, dtype=bool)

        for k in range(KS, n_f):
            xt = np.asarray(Xt[k]); dt_ = np.asarray(Dt[k])
            xa = np.asarray(Xa[k]); da = np.asarray(Da[k])
            d_t = (anchor_t - xt[1:]) % L
            d_a = (anchor_a - xa[1:]) % L
            idx_t = np.where((d_t > D_LO) & (d_t <= D_HI))[0] + 1
            idx_a = np.where((d_a > D_LO) & (d_a <= D_HI))[0] + 1
            if idx_t.size:
                edi_t[idx_t] += np.minimum(np.maximum(dt_[idx_t] - DRAC_TH, 0.0), CAP) * DT
                in_win[idx_t] = True
            if idx_a.size:
                edi_a[idx_a] += np.minimum(np.maximum(da[idx_a] - DRAC_TH, 0.0), CAP) * DT

        d_edi = edi_t - edi_a
        total = float(d_edi.sum())

        # --- 身份判定 ---
        ev = json.load(open(pe, encoding="utf-8"))
        lc_all = set(int(x["veh_id"]) for x in ev)
        lc_msg = set(int(x["veh_id"]) for x in ev if x.get("msg_t_recv") is not None)

        rx = set()
        note_r2 = "不可构造（v2log 缺失）"
        if not a.no_r2 and os.path.exists(pv):
            v2 = json.load(open(pv, encoding="utf-8"))
            rx = set(int(x["vid"]) for x in v2)

        if a.no_r2 or not rx:
            # 二分类退化：R1 换出 / R3 其余；R2 记 0 并标注不可构造
            r1 = lc_msg
            r2 = set()
            r3 = set(range(N)) - r1
            note_r2 = "不可构造（v2log 无逐车收信表）"
        else:
            r1 = rx & lc_all
            r2 = rx - lc_all
            r3 = set(range(N)) - rx
            note_r2 = "ok"

        row = dict(seed=s, total=total)
        ssum = 0.0
        for name, st_ in (("R1_收信并换出", r1), ("R2_收信未换出", r2), ("R3_未收信", r3)):
            idx = np.array(sorted(st_), dtype=int)
            v = float(d_edi[idx].sum()) if idx.size else 0.0
            ssum += v
            row[name] = v
            row[name + "_n"] = int(idx.size)
            agg[name]["d_edi"] += v
            agg[name]["n"] += int(idx.size)
        row["resid"] = total - ssum
        row["rel_err"] = abs(row["resid"]) / max(abs(total), 1e-9)
        row["n_rx"] = len(rx)
        row["n_lc_all"] = len(lc_all)
        row["n_lc_from_msg"] = len(lc_msg)
        agg["R1_收信并换出"]["n_lc_from_msg"] += len(lc_msg)
        agg["R3_未收信"]["n_mobil_lc"] += len(lc_all - rx)
        rows.append(row)
        print(f"  seed {s}: total {total:+9.3f}  R1 {row['R1_收信并换出']:+9.3f}  "
              f"R2 {row['R2_收信未换出']:+8.3f}  R3 {row['R3_未收信']:+9.3f}  "
              f"残差 {row['resid']:+.2e}  收信 {len(rx)} 换道 {len(lc_all)}", flush=True)

    if not rows:
        raise SystemExit("没有可用的种子对")

    tot = sum(r["total"] for r in rows)
    share = {c: (agg[c]["d_edi"] / tot if abs(tot) > 1e-9 else float("nan")) for c in CLS}
    # 逐种子中位与计数
    med = {c: st.median([r[c] for r in rows]) for c in CLS}
    pos = {c: sum(1 for r in rows if r[c] > 0) for c in CLS}
    neg = {c: sum(1 for r in rows if r[c] < 0) for c in CLS}

    print(f"\n=== {len(rows)} 种子合计 ===")
    print(f"全环/区域总增量 {tot:+.2f}")
    for c in CLS:
        print(f"{c:16s} {agg[c]['d_edi']:+10.2f}  占 {100*share[c]:+7.1f}%  "
              f"中位 {med[c]:+8.2f}  为正 {pos[c]}/{len(rows)}  为负 {neg[c]}/{len(rows)}")
    max_err = max(r["rel_err"] for r in rows)
    print(f"\n闭合校验：逐种子最大相对误差 {max_err:.2e}"
          f"{'  ✅ 通过（≤1e-6）' if max_err <= 1e-6 else '  ❌ 未通过'}")
    print(f"R2 构造：{note_r2}")

    out = dict(
        n=len(rows), seeds=[r["seed"] for r in rows], missing=missing,
        total=tot, by_class={c: dict(d_edi=agg[c]["d_edi"], share=share[c],
                                     median=med[c], n_pos=pos[c], n_neg=neg[c],
                                     n_veh=agg[c]["n"]) for c in CLS},
        closure=dict(max_rel_err=max_err, pass_=bool(max_err <= 1e-6)),
        r2_note=note_r2, rows=rows,
        note="三类互斥可相加；R3 含 MOBIL 自主换道车（未收信）",
    )
    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")


if __name__ == "__main__":
    main()
