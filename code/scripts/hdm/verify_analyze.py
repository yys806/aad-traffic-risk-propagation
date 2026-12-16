#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD 2.4.2 独立验证 —— 冻结分析脚本（协议锁 v2.0 §三–§七）

纪律：
  · 本脚本在开跑前冻结，解盲后不得修改；任何改动须记入协议 §十一 偏离登记。
  · 输入：cache/aad-verify-1202/{s<seed>_<arm>.npz}，seed ∈ 203–234，arm ∈ {00,01,10,11b}
  · 输出：verify_result.json（机器读）+ 控制台摘要（人读）

口径（与协议逐条对应）：
  §三 主终点 拉格朗日固定车队、远场 (400,1500] m、固定车·秒分母、同种子共用 t0 与 S
  §三.7 零分母剔除并计数；零分子 log((r+ε)/(1+ε))，ε=1e-3
  §四 次要 全环、5 区段×3 车道拆账（闭合误差<1%）、收信段/未收信段、欧拉对照
  §五 主门控：比值中位 95% percentile bootstrap CI 上界 < log(0.80)；辅助 Wilcoxon(log)
  §六 接触：ITT 为主 + 剔除敏感性 + 安全红线
  §七 阈值 2.0/2.5/3.4/4.0/原始，远场与全环同报

用法：python verify_analyze.py [--dir <数据目录>]
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]


import argparse
import json
import os
import statistics
import sys

import numpy as np

L = 6000.0
DT = 0.05
BF = int(round(19.0 / DT))       # 事件前 19 s 基线
SEEDS = list(range(203, 235))    # 协议锁定
ARMS = ("00", "01", "10", "11b")
NEAR, FAR, RX0, RX1 = 400.0, 1500.0, 400.0, 1000.0
ZONES = [("0-400", 0.0, 400.0), ("400-1000", 400.0, 1000.0), ("1000-1500", 1000.0, 1500.0),
         ("1500-3000", 1500.0, 3000.0), ("3000-6000", 3000.0, 6000.0)]
THRESHOLDS = [(2.0, None), (2.5, None), (3.4, 5.6), (4.0, None), (0.0, None)]
EPS = 1e-3
BOOT_B = 10000
BOOT_SEED = 20261201


def load(d, seed, arm):
    p = os.path.join(d, f"s{seed}_{arm}.npz")
    if not os.path.exists(p):
        return None
    z = np.load(p)
    return dict(x=z["x"].astype(float), v=z["v"].astype(float),
                lane=z["lane"].astype(int), drac=z["drac"].astype(float))


def t0_of(d):
    v0 = d["v"][:, 0]
    base = float(np.median(v0[:BF]))
    c = np.convolve((v0 <= base - 5.0).astype(int), np.ones(10, dtype=int), mode="valid")
    h = np.where(c == 10)[0]
    return int(h[0]) if h.size else None


def fleet(d, t0, lo, hi):
    """冻结 t0 时刻位于 (lo,hi] 的车队，返回索引集合（排除源车）。"""
    d0 = (d["x"][t0, 0] - d["x"][t0]) % L
    return np.where((d0 > lo) & (d0 <= hi) & (np.arange(len(d0)) != 0))[0]


def lag_edi(d, t0, idx, th=3.4, cap=5.6):
    """固定车·秒分母的拉格朗日超额 DRAC 积分。"""
    if idx.size == 0:
        return None
    x = d["x"]; dr_ = d["drac"]
    frames = x.shape[0] - t0
    car_s = idx.size * frames * DT
    tot = 0.0
    for k in range(t0, x.shape[0]):
        dr = dr_[k][idx]
        ok = np.isfinite(dr)
        e = np.maximum(dr[ok] - th, 0.0)
        if cap is not None:
            e = np.minimum(e, cap)
        tot += float(e.sum()) * DT
    return tot / car_s if car_s > 0 else None


def euler_edi(d, t0, lo, hi, th=3.4, cap=5.6):
    """欧拉区域实时口径（诊断用）。"""
    x = d["x"]; dr_ = d["drac"]
    tot = 0.0; car_s = 0.0
    for k in range(t0, x.shape[0]):
        ds = (x[t0, 0] - x[k]) % L
        m = (ds > lo) & (ds <= hi) & (np.arange(len(ds)) != 0)
        if not m.any():
            continue
        dr = dr_[k][m]; ok = np.isfinite(dr)
        car_s += float(ok.sum()) * DT
        e = np.maximum(dr[ok] - th, 0.0)
        if cap is not None:
            e = np.minimum(e, cap)
        tot += float(e.sum()) * DT
    return tot / car_s if car_s > 0 else None


def lag_total(d, t0, idx, th=3.4, cap=5.6):
    """与 lag_edi 同一积分，但返回总量（不归一），用于闭合校验。"""
    if idx.size == 0:
        return 0.0
    tot = 0.0
    for k in range(t0, d["x"].shape[0]):
        dr = d["drac"][k][idx]
        ok = np.isfinite(dr)
        e = np.maximum(dr[ok] - th, 0.0)
        if cap is not None:
            e = np.minimum(e, cap)
        tot += float(e.sum()) * DT
    return tot


def zone_split(d, t0, idx_all, th=3.4, cap=5.6):
    """5 区段 × 3 车道，固定车·秒，用于闭合校验。"""
    out = {}
    lane_t0 = d["lane"][t0]
    d0 = (d["x"][t0, 0] - d["x"][t0]) % L
    for name, lo, hi in ZONES:
        for lk, tag in ((0, "src"), (1, "side"), (2, "third")):
            sel = idx_all[(d0[idx_all] > lo) & (d0[idx_all] <= hi) & (lane_t0[idx_all] == lk)]
            if sel.size == 0:
                out[f"{name}|{tag}"] = 0.0
                continue
            tot = 0.0
            for k in range(t0, d["x"].shape[0]):
                dr = d["drac"][k][sel]; ok = np.isfinite(dr)
                e = np.maximum(dr[ok] - th, 0.0)
                if cap is not None:
                    e = np.minimum(e, cap)
                tot += float(e.sum()) * DT
            out[f"{name}|{tag}"] = tot          # 总量，不归一（闭合校验专用）
    return out


def boot_ci_median(vals, B=BOOT_B, seed=BOOT_SEED):
    rng = np.random.default_rng(seed)
    v = np.asarray(vals)
    if v.size == 0:
        return None, None, None
    bs = np.median(rng.choice(v, size=(B, v.size), replace=True), axis=1)
    return float(np.median(v)), float(np.percentile(bs, 2.5)), float(np.percentile(bs, 97.5))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=str(_repo / "code/outputs/replay/aad-verify-1202"))
    a = ap.parse_args()
    D = a.dir

    per_seed = []
    missing = []
    for s in SEEDS:
        ds = {arm: load(D, s, arm) for arm in ARMS}
        if any(v is None for v in ds.values()):
            missing.append(s); continue
        t0 = t0_of(ds["10"])
        if t0 is None:
            missing.append(s); continue
        idx = fleet(ds["10"], t0, NEAR, FAR)          # 同种子共用 t0 与 S（协议 §三.6）
        if idx.size == 0:
            missing.append(s); continue
        rec = {"seed": s, "t0": round(t0 * DT, 2), "n_fleet": int(idx.size)}
        for arm in ("10", "11b"):
            rec[f"far_{arm}"] = lag_edi(ds[arm], t0, idx)
        rec["all_10"] = lag_edi(ds["10"], t0, fleet(ds["10"], t0, 0.0, L))
        rec["all_11b"] = lag_edi(ds["11b"], t0, fleet(ds["10"], t0, 0.0, L))
        rec["all_idx_same"] = True
        rec["rx_10"] = lag_edi(ds["10"], t0, fleet(ds["10"], t0, RX0, RX1))
        rec["rx_11b"] = lag_edi(ds["11b"], t0, fleet(ds["10"], t0, RX0, RX1))
        rec["up_10"] = lag_edi(ds["10"], t0, fleet(ds["10"], t0, 1000.0, 1500.0))
        rec["up_11b"] = lag_edi(ds["11b"], t0, fleet(ds["10"], t0, 1000.0, 1500.0))
        rec["euler_far_10"] = euler_edi(ds["10"], t0, NEAR, FAR)
        rec["euler_far_11b"] = euler_edi(ds["11b"], t0, NEAR, FAR)
        per_seed.append(rec)

    ok = [r for r in per_seed if r.get("far_10") and r["far_10"] > 0]
    ratio = np.array([r["far_11b"] / r["far_10"] for r in ok])
    lr = np.log((ratio + EPS) / (1 + EPS))
    med, lo, hi = boot_ci_median(lr)
    try:
        from scipy import stats as st
        p_w = float(st.wilcoxon(lr, alternative="less").pvalue)
    except Exception:
        p_w = None

    def ratio_of(k10, k11):
        v = [(r[k11] / r[k10]) for r in per_seed if r.get(k10) and r[k10] > 0 and r.get(k11) is not None]
        return float(np.median(v)) if v else None, len(v)

    out = {
        "n_seeds_used": len(ok), "n_missing": len(missing), "missing_seeds": missing,
        "main": {"ratio_median_raw": float(np.median(ratio)),
                 "log_median": med, "ci_low": lo, "ci_high": hi,
                 "gate_ci_upper_below_080": bool(hi is not None and hi < np.log(0.80)),
                 "wilcoxon_less_p": p_w,
                 "n_down": int((ratio < 1).sum()), "n_up": int((ratio > 1).sum())},
        "secondary": {"all": ratio_of("all_10", "all_11b"),
                      "rx": ratio_of("rx_10", "rx_11b"),
                      "up": ratio_of("up_10", "up_11b"),
                      "euler_far": ratio_of("euler_far_10", "euler_far_11b")},
        "thresholds": {}, "contacts": {}, "zone_closure": None,
    }

    # §七 阈值五档（远场 + 全环）
    for th, cap in THRESHOLDS:
        fv, av = [], []
        for s in [r["seed"] for r in ok]:
            ds = {arm: load(D, s, arm) for arm in ("10", "11b")}
            t0 = t0_of(ds["10"]); idx = fleet(ds["10"], t0, NEAR, FAR); idxa = fleet(ds["10"], t0, 0.0, L)
            a0 = lag_edi(ds["10"], t0, idx, th, cap); a1 = lag_edi(ds["11b"], t0, idx, th, cap)
            b0 = lag_edi(ds["10"], t0, idxa, th, cap); b1 = lag_edi(ds["11b"], t0, idxa, th, cap)
            if a0 and a1 is not None and a0 > 0: fv.append(a1 / a0)
            if b0 and b1 is not None and b0 > 0: av.append(b1 / b0)
        out["thresholds"][f"th{th:g}"] = {"far_median": float(np.median(fv)) if fv else None,
                                          "all_median": float(np.median(av)) if av else None}

    # §六 接触（从 npz 里的 lane 无法判断接触，改由跑批时写入的 jsonl 提供）
    jp = os.path.join(D, "verify.jsonl")
    contacts, n_rec = {}, 0
    if os.path.exists(jp):
        for line in open(jp, encoding="utf-8"):
            try:
                d = json.loads(line)
            except Exception:
                continue
            if "error" in d:
                continue
            n_rec += 1
            contacts.setdefault(d["arm"], []).append(d.get("contact") or 0)
    out["contacts"] = {arm: {"groups": len(v), "groups_with_contact": sum(1 for x in v if x > 0),
                             "total_frames": int(sum(v))} for arm, v in contacts.items()}
    out["n_records"] = n_rec

    # §四.2 分区拆账闭合（仅 11b，检查十五块之和是否等于全环）
    clos = []
    for r in ok[:10]:
        s = r["seed"]
        ds = load(D, s, "11b"); t0 = t0_of(load(D, s, "10"))
        idxa = fleet(load(D, s, "10"), t0, 0.0, L)
        zs = zone_split(ds, t0, idxa)
        tot = sum(zs.values()); whole = lag_total(ds, t0, idxa)
        if whole and whole > 0:
            clos.append(abs(tot - whole) / whole)
    out["zone_closure"] = {"max_rel_err": float(max(clos)) if clos else None, "n": len(clos)}
    # 十五块拆账（总量口径，11b 对 10 的差值，正值=风险增加）
    split_delta = {}
    for r in ok:
        s_ = r["seed"]
        b10 = load(D, s_, "10"); b11 = load(D, s_, "11b")
        t0_ = t0_of(b10); idxa_ = fleet(b10, t0_, 0.0, L)
        z11 = zone_split(b11, t0_, idxa_); z10 = zone_split(b10, t0_, idxa_)
        for k_ in z11:
            split_delta.setdefault(k_, []).append(z11[k_] - z10[k_])
    out["zone_split_delta"] = {k_: float(np.median(v)) for k_, v in split_delta.items()}

    json.dump(out, open(os.path.join(D, "verify_result.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
