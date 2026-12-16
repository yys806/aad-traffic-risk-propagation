#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y2.2-C（1.6.1）：穿越点加密 —— 6 档间距的比值与穿越点 bootstrap 区间。

预注册见 record/1.6.1--Pd1b加密预注册.md（跑前冻结）：
  · 每档比值 = 逐种子比值 (V2A1/A0) 的样本中位
  · 穿越点 = 对 (hw, 比值) 线性内插求 ratio=1 的位置
  · 区间 = 种子级配对重抽 20000 次
  · 判据：CI 宽 ≤2.0 m；相邻档符号变化 ≤1 次；每档有效配对 ≥15

用法：
  python crossing_dense.py --dir code/outputs/replay/pd1b --out results/y2_2c.json
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]


import argparse
import json
import math
import os
import sys
import warnings
from typing import Iterable

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HWS = [50.0, 51.0, 52.0, 53.0, 54.0, 55.0]
NBOOT = 20000
BOOT_SEED = 20261212
MIN_PAIRS = 15


def load(d: str, hw: float) -> dict:
    """读某一档的 A0 / V2A1 账，返回 {seed: (a, b, contact)}。"""
    p = os.path.join(d, f"hw{int(hw)}", "batch.jsonl")
    if not os.path.exists(p):
        raise FileNotFoundError(p)
    rows = {}
    for line in open(p, encoding="utf-8"):
        if not line.strip():
            continue
        r = json.loads(line)
        rows.setdefault(int(r["seed"]), {})[r["arm"]] = r
    out = {}
    for s, arms in rows.items():
        if "A0" in arms and "V2A1" in arms:
            a, b = arms["A0"], arms["V2A1"]
            out[s] = (float(a["edi_far"]), float(b["edi_far"]),
                      int((a.get("contact") or 0) + (b.get("contact") or 0)))
    return out


def ratios(table: dict, seeds: Iterable[int]) -> np.ndarray:
    """逐种子比值（A0=0 时跳过）。"""
    v = []
    for s in seeds:
        a, b, _ = table[s]
        if a > 0:
            v.append(b / a)
    return np.array(v)


def crossing(hws: np.ndarray, r: np.ndarray) -> float:
    """线性内插求 ratio=1 的 hw；不穿越返回 nan。"""
    for i in range(len(hws) - 1):
        y0, y1 = r[i], r[i + 1]
        if (y0 - 1.0) * (y1 - 1.0) <= 0 and y0 != y1:
            return float(hws[i] + (1.0 - y0) * (hws[i + 1] - hws[i]) / (y1 - y0))
    return float("nan")


def sign_changes(r: np.ndarray) -> int:
    s = np.sign(r - 1.0)
    s = s[s != 0]
    return int((np.diff(s) != 0).sum())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(_repo / "code/outputs/replay/pd1b"))
    ap.add_argument("--out", default=str(_repo / "code/outputs/replay/y2_2c_crossing.json"))
    a = ap.parse_args()

    tables = {hw: load(a.dir, hw) for hw in HWS}
    common = set.intersection(*[set(t) for t in tables.values()])
    seeds = sorted(common)
    print(f"6 档共同种子 {len(seeds)} 个：{seeds[0]}–{seeds[-1]}")

    # ——— 逐档：PP（剔接触）与 ITT（全留） ———
    rows = []
    for hw in HWS:
        t = tables[hw]
        clean = [s for s in seeds if t[s][2] == 0]
        drops = [s for s in seeds if t[s][2] > 0]
        r_pp = ratios(t, clean)
        r_itt = ratios(t, seeds)
        rows.append(dict(hw=hw, n_planned=len(seeds), n_pp=len(clean),
                         contact_seeds=drops,
                         ratio_pp=float(np.median(r_pp)) if len(r_pp) else float("nan"),
                         ratio_itt=float(np.median(r_itt)) if len(r_itt) else float("nan"),
                         n_ratio_pp=int(len(r_pp)),
                         up_pp=int((r_pp > 1).sum())))
        print(f"  hw={hw:.0f}  PP n={len(clean):2d}  比值 {rows[-1]['ratio_pp']:.4f} "
              f"(升 {rows[-1]['up_pp']})   |  ITT 比值 {rows[-1]['ratio_itt']:.4f}"
              + (f"   剔除 {drops}" if drops else ""))

    # ——— 穿越点（点估计，PP）———
    ok = [r for r in rows if r["n_pp"] >= MIN_PAIRS]
    hws = np.array([r["hw"] for r in ok])
    rr = np.array([r["ratio_pp"] for r in ok])
    hc = crossing(hws, rr)
    nsc = sign_changes(rr)
    print(f"\n穿越点 h_c = {hc:.2f} m（用 {len(ok)} 档；符号变化 {nsc} 次）")

    # ——— bootstrap：种子级配对重抽 ———
    rng = np.random.default_rng(BOOT_SEED)
    table_by_seed = {hw: tables[hw] for hw in HWS}
    boots = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for _ in range(NBOOT):
            pick = rng.choice(seeds, size=len(seeds), replace=True)
            rv = []
            for hw in [r["hw"] for r in ok]:
                vals = []
                for s in pick:
                    A, B, c = table_by_seed[hw][s]
                    if c == 0 and A > 0:
                        vals.append(B / A)
                rv.append(float(np.median(vals)) if vals else float("nan"))
            boots.append(crossing(np.array([r["hw"] for r in ok]), np.array(rv)))
    boots = np.array([b for b in boots if np.isfinite(b)])
    lo, hi = (float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))) if boots.size else (float("nan"), float("nan"))
    width = hi - lo
    print(f"bootstrap（{len(boots)}/{NBOOT} 有效）: 95% CI [{lo:.2f}, {hi:.2f}]  宽 {width:.2f} m")

    verdict = dict(
        ci_width_ok=bool(np.isfinite(width) and width <= 2.0),
        sign_ok=bool(nsc <= 1),
        n_ok=bool(all(r["n_pp"] >= MIN_PAIRS for r in rows)),
    )
    print(f"\n判据① CI 宽 ≤2 m：{'通过' if verdict['ci_width_ok'] else '未过'}（{width:.2f}）")
    print(f"判据② 符号变化 ≤1 次：{'通过' if verdict['sign_ok'] else '未过'}（{nsc}）")
    print(f"判据③ 每档 ≥{MIN_PAIRS} 对：{'通过' if verdict['n_ok'] else '未过'}")

    out = dict(hws=HWS, rows=rows, h_cross=hc, ci=[lo, hi], ci_width=width,
               n_sign_changes=nsc, verdict=verdict, n_boot=int(boots.size),
               boot_seed=BOOT_SEED, seeds=seeds)
    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
