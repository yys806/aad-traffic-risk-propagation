#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD 2.7.0 效率与溢出护栏 + 时序优先性验证集复验（只读分析，不动仿真）

按 Gemini 2026-12-02 11:38 意见修订：
  · 效率侧补全环 VKT（系统总产出）与 分区x车道 平均速度/低速帧占比，避免只看目标区 TTS；
  · 吞吐保留多次穿越（符合流率定义）报 veh/h，另报 Edie 广义流率 VKT/(L*T)；
  · 时序主判据不变（源车道欧拉速度），另报两项稳健性附检：全车道均速、截至当前尚未换道的因果安全子集。

用法：python efficiency_guard.py [数据目录]
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]

import json, os, statistics, sys
import numpy as np

L, DT = 6000.0, 0.05
BF = int(round(19.0 / DT))
SECTIONS = (400.0, 550.0, 700.0, 850.0)
DROP, HOLD_S = 5.0, 3.0
ZONES = [("0-400", 0.0, 400.0), ("400-1000", 400.0, 1000.0), ("1000-1500", 1000.0, 1500.0),
         ("1500-3000", 1500.0, 3000.0), ("3000-6000", 3000.0, 6000.0)]

def load(D, seed, arm):
    p = os.path.join(D, "s%d_%s.npz" % (seed, arm))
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

def vkt(d, t0):
    v = d["v"][t0:]
    ok = np.isfinite(v)
    return float(np.nansum(np.where(ok, v, 0.0)) * DT), float(v.shape[0] * DT)

def zone_speed(d, t0):
    x, v, lane = d["x"], d["v"], d["lane"]
    out = {}
    for name, lo, hi in ZONES:
        for lk, tag in ((0, "src"), (1, "side"), (2, "third")):
            vals = []
            for k in range(t0, x.shape[0]):
                ds = (x[t0, 0] - x[k]) % L
                m = (ds > lo) & (ds <= hi) & (lane[k] == lk) & (np.arange(len(ds)) != 0)
                if not m.any():
                    continue
                vv = v[k][m]; ok = np.isfinite(vv); vals.append(vv[ok])
            allv = np.concatenate(vals) if vals else np.zeros(0)
            out["%s|%s" % (name, tag)] = {
                "mean_speed": float(allv.mean()) if allv.size else None,
                "low_speed_frac": float((allv < 8.0).mean()) if allv.size else None,
                "n": int(allv.size)}
    return out

def cross_flow(d, t0, section):
    x = d["x"]; anchor = float(x[t0, 0]); cnt = 0
    for vid in range(1, x.shape[1]):
        prev = (anchor - x[t0, vid]) % L
        for k in range(t0 + 1, x.shape[0]):
            cur = (anchor - x[k, vid]) % L
            if prev > section >= cur:
                cnt += 1
            prev = cur
    dur = (x.shape[0] - t0) * DT
    return cnt, (cnt / dur * 3600.0 if dur > 0 else None)

def wavefront(d, t0, section, mode="src_lane"):
    x, v, lane = d["x"], d["v"], d["lane"]
    anchor = float(x[t0, 0]); lane0 = lane[t0].copy()
    def sel(k):
        ds = (anchor - x[k]) % L
        base = (np.abs(ds - section) <= 75.0) & (np.arange(len(ds)) != 0)
        if mode == "all_lane":
            return base
        if mode == "causal_src":
            return base & (lane[k] == lane0)
        return base & (lane[k] == 0)
    bvals = []
    for k in range(max(0, t0 - int(19.0 / DT)), t0):
        m = sel(k)
        if m.any():
            bvals.append(float(np.nanmean(v[k][m])))
    if not bvals:
        return None
    u_base = float(np.median(bvals)); need = int(round(HOLD_S / DT)); streak = 0
    for k in range(t0, x.shape[0]):
        m = sel(k); ok = False
        if m.any():
            ok = float(np.nanmean(v[k][m])) <= u_base - DROP
        streak = streak + 1 if ok else 0
        if streak >= need:
            return (k - need + 1 - t0) * DT
    return None

def main():
    D = sys.argv[1] if len(sys.argv) > 1 else str(_repo / "code/outputs/replay/aad-verify-1202")
    seeds = [s for s in range(203, 235) if load(D, s, "10") is not None]
    rows = []
    for s in seeds:
        b = load(D, s, "10"); h = load(D, s, "11b")
        t0 = t0_of(b)
        if t0 is None:
            continue
        rec = {"seed": s}
        for arm, d in (("10", b), ("11b", h)):
            if d is None:
                continue
            vk, T = vkt(d, t0)
            rec[arm + "_vkt"] = vk; rec[arm + "_T"] = T
            rec[arm + "_edie"] = vk / (L * T) if T > 0 else None
            cf, fr = cross_flow(d, t0, 1000.0)
            rec[arm + "_cross"] = cf; rec[arm + "_flow"] = fr
            rec[arm + "_zones"] = zone_speed(d, t0)
        for sec in SECTIONS:
            for mode in ("src_lane", "all_lane", "causal_src"):
                rec["t_%d_%s" % (int(sec), mode)] = wavefront(b, t0, sec, mode)
        rows.append(rec)

    def med(k):
        v = [r[k] for r in rows if r.get(k) is not None]
        return float(statistics.median(v)) if v else None

    out = {"n": len(rows)}
    for arm in ("10", "11b"):
        out[arm] = {"vkt_median": med(arm + "_vkt"), "edie_median": med(arm + "_edie"),
                    "cross_median": med(arm + "_cross"), "flow_vehh_median": med(arm + "_flow")}
        zs = [r[arm + "_zones"] for r in rows if r.get(arm + "_zones")]
        if zs:
            out[arm]["zone"] = {}
            for k in zs[0]:
                ms = [z[k]["mean_speed"] for z in zs if z[k]["mean_speed"] is not None]
                lf = [z[k]["low_speed_frac"] for z in zs if z[k]["low_speed_frac"] is not None]
                out[arm]["zone"][k] = {"speed": round(statistics.median(ms), 2) if ms else None,
                                       "low_frac": round(statistics.median(lf), 4) if lf else None}
    v10 = [r["10_vkt"] for r in rows if r.get("10_vkt")]
    v11 = [r["11b_vkt"] for r in rows if r.get("11b_vkt")]
    if v10 and v11:
        out["vkt_ratio"] = float(statistics.median([b / a for a, b in zip(v10, v11) if a > 0]))
    out["temporal"] = {}
    for sec in SECTIONS:
        for mode in ("src_lane", "all_lane", "causal_src"):
            vals = [r["t_%d_%s" % (int(sec), mode)] for r in rows]
            hit = [x for x in vals if x is not None]
            out["temporal"]["%d_%s" % (int(sec), mode)] = {
                "hit": len(hit), "n": len(vals),
                "censor": round(1 - len(hit) / max(len(vals), 1), 3),
                "median_s": round(statistics.median(hit), 2) if hit else None}
    json.dump(out, open(os.path.join(D, "efficiency_guard.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0

if __name__ == "__main__":
    sys.exit(main())
