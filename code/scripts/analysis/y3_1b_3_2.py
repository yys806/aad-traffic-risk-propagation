#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y3.1-B（减速律敏感性）+ Y3.2（决策异质性）统一分析。

判据（见 record/1.6.7、1.6.8）：
  ① 有没有效应：与 A0 的配对比值 CI 是否含 1（双侧）
  ② 方向：中位 >1 升 / <1 降
  ③ 稳健性：
     - Y3.1-B：两档中位 ≥ 基线 1.173 × 0.70 = 0.82
     - Y3.2  ：三档中位 ≥ 基线 1.736 × 0.70 = 1.215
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
BASE_DECEL = 1.1732      # 1.6.6 的只减速基线（PP 42 对）
BASE_LC = 1.7356         # 主批 V2A1


def rows(p):
    return [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]


def pairs(a0, treat, arm):
    """A0 与某臂按种子配对。"""
    out = []
    for s, arms in treat.items():
        if s in a0 and arm in arms:
            A, T = a0[s], arms[arm]
            out.append((s, A, T))
    return out


def ci(vals, rng):
    v = np.asarray(vals, float)
    if v.size < 3:
        return (float("nan"), float("nan"))
    meds = [float(np.median(rng.choice(v, size=v.size, replace=True))) for _ in range(NBOOT)]
    return (float(np.percentile(meds, 2.5)), float(np.percentile(meds, 97.5)))


def summarize(tag, pr, rng, baseline):
    ratios, itt, d1 = [], [], []
    for s, A, T in pr:
        if A["edi_far"] > 0:
            r = T["edi_far"] / A["edi_far"]
            ratios.append(r)
            itt.append(r)
        if A["lane_changes"] != T["lane_changes"]:
            d1.append((s, A["lane_changes"], T["lane_changes"]))
    pp = [T["edi_far"] / A["edi_far"] for s, A, T in pr
          if A["edi_far"] > 0 and (A.get("contact") or 0) + (T.get("contact") or 0) == 0]
    m = float(np.median(pp)) if pp else float("nan")
    lo, hi = ci(pp, rng)
    has_eff = not (lo <= 1.0 <= hi) if np.isfinite(lo) else False
    direction = "升" if m > 1 else "降"
    keep = m / baseline if baseline else float("nan")
    print(f"{tag:12s} n_pp={len(pp):2d}  中位 {m:.4f}  CI [{lo:.4f}, {hi:.4f}]  "
          f"{'有效应' if has_eff else '含1→无判定'}  {direction}  保留 {keep*100:.0f}%")
    return dict(tag=tag, n_pp=len(pp), median=m, ci=[lo, hi], has_effect=has_eff,
                direction=direction, keep=keep, lane_mismatch=d1, ratios=itt)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(_repo / "code/outputs/replay/y3_run"))
    ap.add_argument("--a0", default=str(_repo / "code/outputs/migrated/batchlogs/y3_1a_hw45_240-259.jsonl"))
    ap.add_argument("--out", default=str(_repo / "code/outputs/replay/y3_1b_3_2.json"))
    a = ap.parse_args()
    rng = np.random.default_rng(SEED)

    a0 = {r["seed"]: r for r in rows(a.a0) if r["arm"] == "A0"}
    res = {}

    print("=== Y3.1-B 减速律敏感性（基线 1.1732，门槛 82%）===")
    for cap, sub in ((1.5, "cap15"), (5.0, "cap50")):
        p = os.path.join(a.dir, sub, "batch.jsonl")
        if not os.path.exists(p):
            print(f"  cap={cap}: 缺 {p}"); continue
        t = {}
        for r in rows(p):
            t.setdefault(r["seed"], {})[r["arm"]] = r
        res[f"cap{cap}"] = summarize(f"cap={cap}", pairs(a0, t, "V2A1GradNoLC"), rng, BASE_DECEL)

    print("\n=== Y3.2 决策异质性（基线 1.7356，门槛 121.5%）===")
    p = os.path.join(a.dir, "sig", "batch.jsonl")
    if os.path.exists(p):
        t = {}
        for r in rows(p):
            t.setdefault(r["seed"], {})[r["arm"]] = r
        for arm in ("V2AdvS3", "V2AdvS6", "V2AdvS12"):
            res[arm] = summarize(arm, pairs(a0, t, arm), rng, BASE_LC)

    json.dump(res, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
