#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y3.1-A 增补分析（1.6.6 §八）：合并 240–259 与 260–284，共 45 对 @ hw=45。

A0 来源：240–259 用本批账；260–284 用 1.5.0 确认批归档账（同档 hw=45/ttc=8）。
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]


import argparse
import json
import os
from statistics import median

import numpy as np

NBOOT = 20000
SEED = 20261212
ARM = "V2A1GradNoLC"


def rows(path):
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch1", default=str(_repo / "code/outputs/migrated/batchlogs/y3_1a_hw45_240-259.jsonl"))
    ap.add_argument("--a0b", default=str(_repo / "code/outputs/migrated/batchlogs/confirm_260-299_A0.jsonl"))
    ap.add_argument("--batch2", default=str(_repo / "code/outputs/migrated/batchlogs/y3_1a_hw45ext_260-284.jsonl"))
    ap.add_argument("--out", default=str(_repo / "code/outputs/replay/y3_1a_decel_45pairs.json"))
    a = ap.parse_args()

    r1 = rows(a.batch1)
    a0a = {x["seed"]: x for x in r1 if x["arm"] == "A0"}
    t1 = {x["seed"]: x for x in r1 if x["arm"] == ARM}
    a0b = {x["seed"]: x for x in rows(a.a0b) if x["arm"] == "A0"}
    t2 = {x["seed"]: x for x in rows(a.batch2) if x["arm"] == ARM}

    pairs, d1_bad, cont = [], [], []
    for s in sorted(t1):
        if s in a0a:
            pairs.append((s, a0a[s], t1[s]))
    for s in sorted(t2):
        if s in a0b:
            pairs.append((s, a0b[s], t2[s]))

    ratios = []
    for s, A, G in pairs:
        if A["edi_far"] > 0:
            ratios.append(G["edi_far"] / A["edi_far"])
        if A["lane_changes"] != G["lane_changes"]:
            d1_bad.append((s, A["lane_changes"], G["lane_changes"]))
        if (A.get("contact") or 0) + (G.get("contact") or 0) > 0:
            cont.append(s)

    v = np.asarray(ratios, float)
    rng = np.random.default_rng(SEED)
    meds = [float(np.median(rng.choice(v, size=v.size, replace=True))) for _ in range(NBOOT)]
    lo, hi = float(np.percentile(meds, 2.5)), float(np.percentile(meds, 97.5))
    med = float(np.median(v))
    verdict = ("效应仍在" if lo > 1.0 else "效应消失" if hi < 1.05 else "无法判定")

    print(f"配对 {len(pairs)} 对（240–259 共 {len([s for s in t1 if s in a0a])}，"
          f"260–284 共 {len([s for s in t2 if s in a0b])}）")
    print(f"比值中位 {med:.4f}  95% CI [{lo:.4f}, {hi:.4f}]  升 {int((v>1).sum())}/{v.size}")
    print(f"D1 换道数不等：{d1_bad or '全部相等 ✅'}")
    print(f"D3 接触：{cont or '无 ✅'}")
    print(f"→ 主判据：{verdict}")
    print(f"（对照：换道臂 45 m = 1.7356 [1.6487, 1.9277]）")

    json.dump(dict(n=len(pairs), median=med, ci=[lo, hi], n_up=int((v > 1).sum()),
                   ratios=ratios, d1_mismatch=d1_bad, contact=cont, verdict=verdict),
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"写出 {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
