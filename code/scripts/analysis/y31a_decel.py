#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y3.1-A 分析（1.6.6）：消息只减速不换道 vs A0。

预注册见 record/1.6.6：主判据 45 m 的配对比值 CI；防呆 D1–D4。
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]


import argparse
import json
import math
import os
from statistics import median

import numpy as np

NBOOT = 20000
BOOT_SEED = 20261212


def load(d: str):
    p = os.path.join(d, "batch.jsonl")
    rows = [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
    out = {}
    for r in rows:
        out.setdefault(r["seed"], {})[r["arm"]] = r
    return {s: v for s, v in out.items() if "A0" in v and "V2A1GradNoLC" in v}


def boot_ci(vals, rng, nboot=NBOOT):
    v = np.asarray(vals, float)
    v = v[np.isfinite(v)]
    if v.size < 3:
        return (float("nan"), float("nan"))
    meds = [float(np.median(rng.choice(v, size=v.size, replace=True))) for _ in range(nboot)]
    return (float(np.percentile(meds, 2.5)), float(np.percentile(meds, 97.5)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(_repo / "code/outputs/replay/y31a_run"))
    ap.add_argument("--out", default=str(_repo / "code/outputs/replay/y3_1a_decel.json"))
    a = ap.parse_args()

    rng = np.random.default_rng(BOOT_SEED)
    res = {}
    for hw in (45, 60):
        d = os.path.join(a.dir, f"hw{hw}")
        if not os.path.isdir(d):
            continue
        t = load(d)
        seeds = sorted(t)
        ratios, dnears, dnet = [], [], []
        d1_bad, d3_bad = [], []
        for s in seeds:
            A, G = t[s]["A0"], t[s]["V2A1GradNoLC"]
            if A["edi_far"] > 0:
                ratios.append(G["edi_far"] / A["edi_far"])
            if A["edi_near"] > 0:
                dnears.append(G["edi_near"] / A["edi_near"])
            if A["lane_changes"] != G["lane_changes"]:
                d1_bad.append((s, A["lane_changes"], G["lane_changes"]))
            if (A.get("contact") or 0) + (G.get("contact") or 0) > 0:
                d3_bad.append(s)
            dnet.append(G["edi_near"] - A["edi_near"])

        lo, hi = boot_ci(ratios, rng)
        med = median(ratios) if ratios else float("nan")
        print(f"\n=== hw = {hw} m（{len(seeds)} 对）===")
        print(f"比值中位 {med:.4f}  95% CI [{lo:.4f}, {hi:.4f}]  升 {sum(1 for r in ratios if r>1)}/{len(ratios)}")
        print(f"近场 edi_near 比中位 {median(dnears):.3f}（探针期望 >1）")
        print(f"D1 换道数不等：{d1_bad or '全部相等 ✅'}")
        print(f"D3 接触：{d3_bad or '无 ✅'}")
        verdict = ("效应仍在" if lo > 1.0 else
                   "效应消失" if hi < 1.05 else "无法判定")
        print(f"→ 主判据：{verdict}")
        res[f"hw{hw}"] = dict(n=len(seeds), median=med, ci=[lo, hi],
                              n_up=sum(1 for r in ratios if r > 1),
                              near_ratio_median=float(median(dnears)),
                              d1_mismatch=d1_bad, contact=d3_bad, verdict=verdict)

    json.dump(res, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
