#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD 配对统计的唯一实现：同一份数据，任何脚本都算出同一个区间。

设计依据（2026-12-12，1.5.0，GPT + Claude 两家一致意见）：
  · 种子级配对重抽：同一种子的两臂一起抽，绝不混抽；
  · 区间默认 percentile，另给均值差的 t 区间（两者冲突时并列呈现）；
  · 比值与差值**都报**：零基线时比值会缩小总体，差值能纳入零基线；
  · 无定义（分母为 0）**不丢、不补伪计数**，单列计数并报 n_defined/n_paired；
  · 接触（碰撞）种子按「任一臂 contact>0 → 整对作废」剔出 EDI 估计，
    同时单列全计划种子的接触结局（ITT/PP 两套口径都留得住）。

用法：
    from paired_statistics import load_pairs, estimate
    pairs = load_pairs("batch.jsonl", "A0", "V2A1", metric="edi_far")
    r = estimate(pairs, n_boot=20000, seed=20261212)
    print(r)

自测：
    python paired_statistics.py      # 用归档账跑一遍，核对已知数字
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]


import argparse
import json
import math
import warnings
from typing import Iterable, Sequence

import numpy as np

# ---- 与主批一致的常量（口径只在这里出现一次）----
DEFAULT_NBOOT = 20000
DEFAULT_SEED = 20261212
NAN = float("nan")


# ---------------------------------------------------------------- 读账

def load_pairs(path: str, arm_a: str = "A0", arm_b: str = "V2A1",
               metric: str = "edi_far", contact_key: str = "contact") -> list[dict]:
    """从 batch.jsonl 读配对表。每行一个种子，含两臂的值与接触标记。

    同一 (arm, seed) 重复出现时报错——重复落盘会让配对表静默重复计数。
    """
    rec: dict[tuple[str, int], dict] = {}
    dup = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            key = (r.get("arm"), int(r.get("seed", -1)))
            if key in rec:
                dup.append(key)
            rec[key] = r
    if dup:
        raise ValueError(f"同一 (arm, seed) 出现多次：{dup[:5]}")

    seeds = sorted({s for (a, s) in rec if a == arm_a} & {s for (a, s) in rec if a == arm_b})
    pairs = []
    for s in seeds:
        ra, rb = rec[(arm_a, s)], rec[(arm_b, s)]
        ka, kb = ra.get(metric), rb.get(metric)
        pairs.append(dict(
            seed=s,
            a=None if ka is None else float(ka),
            b=None if kb is None else float(kb),
            contact_a=int(ra.get(contact_key) or 0),
            contact_b=int(rb.get(contact_key) or 0),
        ))
    return pairs


# ---------------------------------------------------------------- 筛样本

def split_pairs(pairs: Sequence[dict]) -> dict:
    """把配对表分成「无接触」「有接触」「缺值」三堆，并给出计数。"""
    clean, contact, missing = [], [], []
    for p in pairs:
        if p["a"] is None or p["b"] is None:
            missing.append(p)
        elif p["contact_a"] > 0 or p["contact_b"] > 0:
            contact.append(p)
        else:
            clean.append(p)
    return dict(clean=clean, contact=contact, missing=missing)


# ---------------------------------------------------------------- 估计

def _boot_idx(n: int, n_boot: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, n, size=(n_boot, n))


def _pct(v: float) -> float:
    return 100.0 * v


def estimate(pairs: Iterable[dict], n_boot: int = DEFAULT_NBOOT, seed: int = DEFAULT_SEED,
             level: float = 0.95) -> dict:
    """对一张配对表给全套估计量与区间。

    返回 dict，字段含义写在输出里，避免下游再自己解释。
    """
    pairs = list(pairs)
    sp = split_pairs(pairs)
    clean = sp["clean"]
    n_planned = len(pairs)
    n_paired = len(clean)

    out: dict = dict(
        n_planned=n_planned,
        n_paired=n_paired,
        n_contact=len(sp["contact"]),
        n_missing=len(sp["missing"]),
        contact_seeds=[p["seed"] for p in sp["contact"]],
        n_boot=n_boot,
        boot_seed=seed,
        level=level,
    )
    if n_paired == 0:
        out.update(note="无可用配对", ratio_median=NAN, diff_mean=NAN)
        return out

    a = np.array([p["a"] for p in clean], dtype=float)
    b = np.array([p["b"] for p in clean], dtype=float)
    d = b - a

    # --- 差值：均值、中位、合计，以及两种区间 ---
    diff_mean = float(d.mean())
    diff_median = float(np.median(d))
    diff_sum = float(d.sum())
    se = float(d.std(ddof=1) / math.sqrt(n_paired)) if n_paired > 1 else NAN
    # t 分位数：n 小，用近似（t_{0.975,k} 查表不够就退回 1.96）
    t_q = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365,
           8: 2.306, 9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160,
           14: 2.145, 15: 2.131, 16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093,
           20: 2.086, 25: 2.060, 30: 2.042}.get(n_paired - 1, 1.96)
    diff_ci_t = (diff_mean - t_q * se, diff_mean + t_q * se) if n_paired > 1 else (NAN, NAN)

    # --- 比值：只在 a>0 时有定义 ---
    pos = a > 0
    n_defined = int(pos.sum())
    ratio_median = float(np.median(b[pos] / a[pos])) if n_defined else NAN

    # --- 配对 bootstrap（同一种子两臂一起抽）---
    idx = _boot_idx(n_paired, n_boot, seed)
    bs_diff = d[idx].mean(axis=1)
    lo, hi = _pct((1 - level) / 2), _pct(1 - (1 - level) / 2)
    diff_ci_pct = (float(np.percentile(bs_diff, lo)), float(np.percentile(bs_diff, hi)))

    if n_defined:
        bp = pos[idx]                      # 每次重抽里「比值有定义」的掩码
        ratios = np.where(bp, b[idx] / np.where(a[idx] == 0, np.nan, a[idx]), np.nan)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)   # 全 NaN 行（该次重抽没有可用比值）
            bs_ratio = np.nanmedian(ratios, axis=1)
        bs_ratio = bs_ratio[np.isfinite(bs_ratio)]
        ratio_ci = ((float(np.percentile(bs_ratio, lo)), float(np.percentile(bs_ratio, hi)))
                    if bs_ratio.size else (NAN, NAN))
        n_boot_ratio_valid = int(bs_ratio.size)
    else:
        ratio_ci = (NAN, NAN)
        n_boot_ratio_valid = 0

    out.update(
        diff_mean=diff_mean, diff_median=diff_median, diff_sum=diff_sum,
        diff_se=se, diff_ci_t=diff_ci_t, diff_ci_pct=diff_ci_pct,
        ratio_median=ratio_median, ratio_ci=ratio_ci,
        n_ratio_defined=n_defined, n_boot_ratio_valid=n_boot_ratio_valid,
        n_pos=int((d > 0).sum()), n_neg=int((d < 0).sum()), n_tie=int((d == 0).sum()),
        per_seed=dict(seed=[p["seed"] for p in clean], a=a.tolist(), b=b.tolist(), d=d.tolist()),
    )
    return out


# ---------------------------------------------------------------- 打印

def format_report(r: dict) -> str:
    L = []
    L.append(f"计划配对 {r['n_planned']}，有效（无接触且齐全）{r['n_paired']}；"
             f"接触剔除 {r['n_contact']}（{r['contact_seeds']}）；缺值 {r['n_missing']}")
    if r["n_paired"] == 0:
        return "\n".join(L + ["无可用配对"])
    L.append(f"差值：均值 {r['diff_mean']:+.4f}  中位 {r['diff_median']:+.4f}  合计 {r['diff_sum']:+.4f}")
    L.append(f"      95% percentile [{r['diff_ci_pct'][0]:+.4f}, {r['diff_ci_pct'][1]:+.4f}]"
             f"   t [{r['diff_ci_t'][0]:+.4f}, {r['diff_ci_t'][1]:+.4f}]  (SE {r['diff_se']:.4f})")
    L.append(f"比值：中位 {r['ratio_median']:.4f}  95% [{r['ratio_ci'][0]:.4f}, {r['ratio_ci'][1]:.4f}]"
             f"  定义样本 {r['n_ratio_defined']}/{r['n_paired']}  有效重抽 {r['n_boot_ratio_valid']}/{r['n_boot']}")
    L.append(f"方向：正 {r['n_pos']} / 负 {r['n_neg']} / 并列 {r['n_tie']}")
    return "\n".join(L)


# ---------------------------------------------------------------- 自测

def _selftest() -> int:
    path = str(_repo / "code/outputs/migrated/batchlogs/final_accept20.jsonl")
    pairs = load_pairs(path)
    r = estimate(pairs)
    print(format_report(r))
    ok = 0
    checks = [
        ("n_paired == 20", r["n_paired"] == 20),
        ("比值中位 ≈ 1.7356", abs(r["ratio_median"] - 1.7356) < 5e-4),
        ("比值 CI ≈ [1.6487,1.9277]", abs(r["ratio_ci"][0] - 1.6487) < 5e-4
         and abs(r["ratio_ci"][1] - 1.9277) < 5e-4),
        ("均值差 ≈ 69.73", abs(r["diff_mean"] - 69.7346) < 5e-3),
        ("中位差 ≈ 68.95", abs(r["diff_median"] - 68.9476) < 5e-3),
        ("t 区间 ≈ [53.91,85.56]", abs(r["diff_ci_t"][0] - 53.91) < 0.1
         and abs(r["diff_ci_t"][1] - 85.56) < 0.1),
        ("20/0 同向", r["n_pos"] == 20 and r["n_neg"] == 0),
    ]
    for name, good in checks:
        print(f"  [{'OK' if good else 'FAIL'}] {name}")
        ok += good
    print(f"自测 {ok}/{len(checks)} 通过")
    return 0 if ok == len(checks) else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=None)
    ap.add_argument("--arm-a", default="A0")
    ap.add_argument("--arm-b", default="V2A1")
    ap.add_argument("--metric", default="edi_far")
    ap.add_argument("--boot", type=int, default=DEFAULT_NBOOT)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest or a.file is None:
        return _selftest()
    r = estimate(load_pairs(a.file, a.arm_a, a.arm_b, a.metric), n_boot=a.boot)
    print(format_report(r))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
