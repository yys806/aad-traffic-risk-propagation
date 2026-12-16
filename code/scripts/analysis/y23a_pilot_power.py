#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y2.3-A 功效试点分析（1.6.3）。

只估噪声与功效，不判定效应有无。
输入：<dir>/batch.jsonl（A0 与 V2AImpulse 两臂）+ <dir>/impulse_*.json
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]


import argparse
import glob
import json
import math
import os
from statistics import mean, stdev

T975 = {8: 2.306, 9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179}   # t_{0.975, df}
T80 = {8: 0.889, 9: 0.883, 10: 0.879, 11: 0.876, 12: 0.873}    # t_{0.80, df}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(_repo / "code/outputs/replay/y23a_pilot"))
    ap.add_argument("--out", default=str(_repo / "code/outputs/replay/y2_3a_pilot.json"))
    a = ap.parse_args()

    rows = [json.loads(l) for l in open(os.path.join(a.dir, "batch.jsonl"), encoding="utf-8") if l.strip()]
    a0 = {r["seed"]: r for r in rows if r["arm"] == "A0"}
    imp = {r["seed"]: r for r in rows if r["arm"] == "V2AImpulse"}

    meta = {}
    for p in glob.glob(os.path.join(a.dir, "impulse_*.json")):
        s = int(os.path.basename(p).split("_")[1].split(".")[0])
        meta[s] = json.load(open(p, encoding="utf-8"))

    print(f"{'seed':>5}{'施加':>6}{'车号':>6}{'EDI_A0':>10}{'EDI_脉冲':>10}{'Δ':>9}{'换道A0':>8}{'换道脉冲':>9}{'接触':>5}")
    deltas, unapplied = [], []
    for s in sorted(set(a0) & set(imp)):
        d = imp[s]["edi_far"] - a0[s]["edi_far"]
        m = meta.get(s, {})
        ok = m.get("applied", False)
        if not ok:
            unapplied.append(s)
        else:
            deltas.append(d)
        print(f"{s:>5}{str(ok):>6}{m.get('veh','-'):>6}{a0[s]['edi_far']:>10.3f}"
              f"{imp[s]['edi_far']:>10.3f}{d:>+9.3f}{a0[s]['lane_changes']:>8}"
              f"{imp[s]['lane_changes']:>9}{a0[s]['contact']+imp[s]['contact']:>5}")

    n = len(deltas)
    vehs = [meta[s].get("veh") for s in sorted(imp) if meta.get(s, {}).get("applied")]
    print(f"\n有效配对 {n}；未施加 {unapplied or '无'}")
    print(f"选中的车：{sorted(set(vehs))}（{len(set(vehs))} 辆不同 / {len(vehs)} 个种子）")
    if n >= 3:
        mu, sd = mean(deltas), stdev(deltas)
        se = sd / math.sqrt(n)
        mde = (T975.get(n - 1, 2.262) + T80.get(n - 1, 0.879)) * se
        print(f"Δ：均值 {mu:+.3f}   SD {sd:.3f}   SE {se:.3f}")
        print(f"Δ：中位 {sorted(deltas)[n//2]:+.3f}   正 {sum(1 for d in deltas if d>0)} / 负 {sum(1 for d in deltas if d<0)}")
        print(f"\n本设计（n={n}，α=0.05 双侧）的**最小可检效应（80% 功效）** = {mde:.3f}")
        print(f"观测 |Δ|={abs(mu):.3f} → {'可检' if abs(mu) >= mde else '低于可检下限'}")
        if abs(mu) > 1e-9:
            need = ((1.96 + 0.84) * sd / abs(mu)) ** 2
            print(f"若要在 80% 功效下检出当前量级的 Δ，需要 n ≈ {math.ceil(need)} 对")
        out = dict(n=n, deltas=deltas, mean=mu, sd=sd, se=se, mde=mde,
                   n_positive=sum(1 for d in deltas if d > 0),
                   n_negative=sum(1 for d in deltas if d < 0),
                   unapplied=unapplied, meta=meta)
        json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"\n写出 {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
