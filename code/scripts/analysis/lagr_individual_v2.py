#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个体（拉格朗日固定车队）口径重算 —— v2 七缺陷修复后数据（种子 240–259）。

口径（与 dataset/runs/aad-tonight-1202/analyze_tonight.py 完全一致）：
- L=15000, DT=0.05, K0=400（预热 20 s 结束），ZONE=(400,1500)，excess=min(max(DRAC-3.4,0),5.6)
- 队列 cohort = 基线（A0）K0 时刻位于源车上游 400–1500 m 的那批车；按 vid 在两臂中跟踪同一批车
- 每辆车：驻留时长 dwell（在目标区内的帧数×DT）、全程累计 EDI（Σ excess(DRAC)*DT，K0 到结束）
- 个体口径 = Σ EDI(V2A1) / Σ EDI(A0)
  · overall：全部 cohort
  · equal-exposure：|dwell_base - dwell_msg| ≤ 5 s 的子样本（E1b 用）

输出：per-seed 比值 + 20 种子 bootstrap（2 万次）中位与 95% CI + 合并比值（Σ/Σ）。

用法：python lagr_individual_v2.py [数据目录]
"""

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]

import json
import os
import sys

import numpy as np

L, DT = 15000.0, 0.05
TH, CAP = 3.4, 5.6
K0 = int(round(20.0 / DT))
ZONE = (400.0, 1500.0)
EQ_TOL = 5.0

BASE = sys.argv[1] if len(sys.argv) > 1 else str(_repo / "code/outputs/replay/aad-stage1-agent/v2fixed_batch")
OUT = str(_repo / "code/outputs/replay/lagr_v2_20261210.json")


def load(base, seed, arm):
    p = os.path.join(base, f"{arm}_{seed}.npz")
    if not os.path.exists(p):
        return None
    z = np.load(p)
    return dict(x=z["x"].astype(np.float32), v=z["v"].astype(np.float32),
                drac=z["drac"].astype(np.float32))


def excess(dr):
    return np.minimum(np.maximum(dr - TH, 0.0), CAP)


def car_stats(dat, idx, t0x):
    """cohort 每辆车的驻留时长（s）与全程累计 EDI。"""
    n = idx.size
    dwell = np.zeros(n)
    edi = np.zeros(n)
    for k in range(K0, dat["x"].shape[0]):
        ds = (t0x - dat["x"][k][idx]) % L
        inz = (ds > ZONE[0]) & (ds <= ZONE[1]) & (idx != 0)
        dwell += inz.astype(float) * DT
        g = excess(dat["drac"][k][idx])
        g = np.where(np.isfinite(g), g, 0.0)
        edi += g * DT
    return dwell, edi


def boot_ci(vals, B=20000, seed=0):
    v = np.asarray([x for x in vals if np.isfinite(x)], dtype=float)
    if v.size < 3:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    med = [float(np.median(rng.choice(v, size=v.size, replace=True))) for _ in range(B)]
    return (float(np.percentile(med, 2.5)), float(np.percentile(med, 97.5)))


def main():
    seeds = sorted({int(f.split("_")[1].split(".")[0]) for f in os.listdir(BASE)
                    if f.startswith("A0_") and f.endswith(".npz")})
    rows = []
    n_car = n_eq = 0
    sb_all = sb_eq = 0.0
    sh_all = sh_eq = 0.0
    for s in seeds:
        b, h = load(BASE, s, "A0"), load(BASE, s, "V2A1")
        if b is None or h is None:
            print(f"[skip] seed {s} 缺臂", flush=True)
            continue
        t0x = float(b["x"][K0, 0])
        ds0 = (t0x - b["x"][K0]) % L
        idx = np.where((ds0 > ZONE[0]) & (ds0 <= ZONE[1]) & (np.arange(ds0.size) != 0))[0]
        if idx.size < 10:
            print(f"[skip] seed {s} cohort={idx.size}", flush=True)
            continue
        db, eb = car_stats(b, idx, t0x)
        dh, eh = car_stats(h, idx, t0x)
        eq = np.abs(db - dh) <= EQ_TOL
        rb = eb.sum()
        rh = eh.sum()
        qb = eb[eq].sum()
        qh = eh[eq].sum()
        rows.append(dict(seed=s, n=int(idx.size), n_eq=int(eq.sum()),
                         ratio_all=(rh / rb) if rb > 0 else None,
                         edi_base=float(rb), edi_msg=float(rh),
                         ratio_eq=(qh / qb) if qb > 0 else None,
                         edi_base_eq=float(qb), edi_msg_eq=float(qh)))
        n_car += int(idx.size)
        n_eq += int(eq.sum())
        sb_all += rb
        sh_all += rh
        sb_eq += qb
        sh_eq += qh
        print(f"[进度] seed {s}: cohort={idx.size} all={rh/rb:.3f} eq={qh/qb if qb>0 else float('nan'):.3f}", flush=True)

    a = [r["ratio_all"] for r in rows if r["ratio_all"] is not None]
    e = [r["ratio_eq"] for r in rows if r["ratio_eq"] is not None]
    out = dict(
        data_base=BASE, seeds=[r["seed"] for r in rows],
        n_seed=len(rows), n_car=n_car, n_eq=n_eq,
        overall=dict(pooled=(sh_all / sb_all) if sb_all > 0 else None,
                     median=float(np.median(a)), ci=list(boot_ci(a)),
                     n_up=int(sum(v > 1 for v in a)), n=len(a),
                     edi_base=round(sb_all, 1), edi_msg=round(sh_all, 1)),
        equal_exposure=dict(pooled=(sh_eq / sb_eq) if sb_eq > 0 else None,
                            median=float(np.median(e)), ci=list(boot_ci(e)),
                            n_up=int(sum(v > 1 for v in e)), n=len(e),
                            edi_base=round(sb_eq, 1), edi_msg=round(sh_eq, 1)),
        rows=rows,
    )
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("\n== 个体（拉格朗日固定车队）v2 修复后 ==")
    for k in ("overall", "equal_exposure"):
        d = out[k]
        print(f"{k:15s} 合并 {d['pooled']:.3f} | 中位 {d['median']:.3f} CI [{d['ci'][0]:.3f}, {d['ci'][1]:.3f}] "
              f"| 升 {d['n_up']}/{d['n']} | EDI {d['edi_base']} -> {d['edi_msg']}")
    print(f"cohort {n_car} 车次（{len(rows)} 种子），等暴露子样本 {n_eq} 车次")
    print("saved", OUT)


if __name__ == "__main__":
    main()
