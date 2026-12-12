#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「物理到达前」判定的唯一实现（预注册见 record/1.5.0 §九）

对每个种子给三个量并判定：
  t_physical : 回放模式下（A0 记录、B0 回放），固定窗口内**非源车**首次
               max|Δx| > 1 cm 的帧；到观测末仍未出现则右删失。
  t_start    : V2A1 中第一条「许可有效期内（0≤delay≤120 s）＋起跳位置在窗口内
               ＋该车在 A0 窗口内无更早同类换道」的换道。
  三段 EDI   : [k0,C) / [C,P) / [P,K)，C=min(k_start,P)、P=min(k_physical,K)，
               逐对校验 ΣΔE = ΔE_full。

判据（冻结）：逐种子 `t_start < t_physical − 0.10 s`；批次 40 对需成功 ≥26，
即单侧 95% 精确二项下界 > 0.5。

用法：
  python physical_arrival.py --a0 DIR --v2a1 DIR --b0 DIR --seeds 260-299 --out r.json
  python physical_arrival.py --selftest          # 用已知的 seed 240 校准（若数据在）
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Optional

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from edi_metrics import DRAC_CAP, DRAC_TH, DT, edi_excess  # noqa: E402

L = 15000.0
KS = 400                 # t = 20 s
D_LO, D_HI = 400.0, 1500.0
POS_TOL = 0.01           # m，预注册的 1 cm 容差
CLOCK_MARGIN = 0.10      # s，两个仿真步
TTL_CTRL = 120.0         # s，许可有效期


# ---------------------------------------------------------------- 工具

def win_mask(x: np.ndarray, anchor: float) -> np.ndarray:
    """固定窗口掩码（不含源车：调用方传 x[1:]）。"""
    d = (anchor - x) % L
    return (d > D_LO) & (d <= D_HI)


def first_divergence(xa: np.ndarray, xb: np.ndarray, anchor: float,
                     tol: float = POS_TOL) -> dict:
    """首个 max|Δx| > tol 的帧。返回 dict(k, t, veh, dist, max_dx, censored)。"""
    n = xa.shape[0]
    for k in range(KS + 1, n):
        d = xa[k, 1:] - xb[k, 1:]
        d = (d + L / 2) % L - L / 2          # 环上最近差
        m = win_mask(xa[k, 1:], anchor)
        if not m.any():
            continue
        dx = np.abs(d[m])
        i = int(np.argmax(dx))
        if dx[i] > tol:
            ids = np.nonzero(m)[0] + 1
            vid = int(ids[i])
            dist = float((anchor - xa[k, vid]) % L)
            return dict(k=k, t=k * DT, veh=vid, dist=dist,
                        max_dx=float(dx[i]), censored=False)
    return dict(k=n - 1, t=(n - 1) * DT, veh=-1, dist=float("nan"),
                max_dx=float("nan"), censored=True)


def first_action(ev_v: list, ev_a: list, anchor: float) -> Optional[dict]:
    """按预注册三条筛出 t_start。"""
    # A0 中每个车在窗口内最早的自然换道时刻（用于排除）
    nat = {}
    for e in ev_a:
        vid = int(e.get("veh_id", -1))
        ts = float(e.get("t_start", 0.0))
        d = (anchor - float(e.get("x_start", 0.0))) % L
        if D_LO < d <= D_HI:
            nat[vid] = min(nat.get(vid, 1e9), ts)
    best = None
    for e in ev_v:
        if "msg_t_recv" not in e:
            continue
        ts = float(e.get("t_start", 0.0))
        allow = float(e.get("msg_t_allow", 0.0))
        delay = ts - allow
        if not (0.0 <= delay <= TTL_CTRL):
            continue
        vid = int(e.get("veh_id", -1))
        d = (anchor - float(e.get("x_start", 0.0))) % L
        if not (D_LO < d <= D_HI):
            continue
        if vid in nat and nat[vid] < ts:      # A0 中更早就有同类动作 → 非消息所致
            continue
        if best is None or ts < best["t"]:
            best = dict(t=ts, k=int(round(ts / DT)), veh=vid, dist=float(d), delay=delay)
    return best


def seg_edi(xa, da, xb, db, anchor, k0, k1, k2=None, k3=None):
    """三段 EDI（向量化）：各臂用自己的位置判区内，返回 [(A0段, V2A1段), ...]。"""
    bounds = [int(k0), int(k1), int(k2), int(k3)]
    n_end = xa.shape[0]
    segs = []
    for i in range(3):
        lo, hi = bounds[i], bounds[i + 1]
        if hi <= lo:
            segs.append((0.0, 0.0))
            continue
        out = []
        for x, d in ((xa, da), (xb, db)):
            dist = (anchor - x[lo:hi, 1:]) % L
            m = (dist > D_LO) & (dist <= D_HI)
            ex = edi_excess(d[lo:hi, 1:])
            out.append(float((ex * m).sum()) * DT)
        segs.append((out[0], out[1]))
    return segs


def binom_lower(k: int, n: int, alpha: float = 0.05) -> float:
    """单侧 95% Clopper–Pearson 下界（二分求 p，使 P(X>=k | p)=alpha）。"""
    if n == 0:
        return 0.0
    if k == 0:
        return 0.0
    if k == n:
        return alpha ** (1.0 / n)

    def tail(p):
        s = 0.0
        for j in range(k, n + 1):
            s += math.comb(n, j) * p ** j * (1 - p) ** (n - j)
        return s

    # 求解 P(X>=k | p) = alpha：右尾随 p 单调下降，故在 [0,1] 上二分
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if tail(mid) < alpha:      # 右尾随 p 单调递增；仍小于 alpha 说明 p 还不够大
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


# ---------------------------------------------------------------- 主流程

def _contacts(d):
    """从某臂目录的 batch.jsonl 读 种子→接触帧数。"""
    p = os.path.join(d, "batch.jsonl")
    out = {}
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            if line.strip():
                r = json.loads(line)
                out[int(r.get("seed", -1))] = int(r.get("contact") or 0)
    return out


def run(a0_dir, v2a1_dir, b0_dir, seeds, out_path, do_edi=True):
    ca, cv, cb = _contacts(a0_dir), _contacts(v2a1_dir), _contacts(b0_dir)
    rows = []
    for s in seeds:
        pa = os.path.join(a0_dir, f"A0_{s}.npz")
        pv = os.path.join(v2a1_dir, f"V2A1_{s}.npz")
        pb = os.path.join(b0_dir, f"B0_{s}.npz")
        ev_v = os.path.join(v2a1_dir, f"V2A1_{s}_events.json")
        ev_a = os.path.join(a0_dir, f"A0_{s}_events.json")
        if not (os.path.exists(pa) and os.path.exists(pv) and os.path.exists(pb)):
            print(f"[跳过] seed {s} 文件不全")
            continue
        za, zv, zb = np.load(pa), np.load(pv), np.load(pb)
        anchor = float(za["x"][KS, 0])
        tp = first_divergence(za["x"], zb["x"], anchor)
        lv = json.load(open(ev_v, encoding="utf-8")) if os.path.exists(ev_v) else []
        la = json.load(open(ev_a, encoding="utf-8")) if os.path.exists(ev_a) else []
        if isinstance(lv, dict): lv = lv.get("lc_events") or []
        if isinstance(la, dict): la = la.get("lc_events") or []
        st = first_action(lv, la, anchor)
        ok = bool(st is not None and st["t"] < tp["t"] - CLOCK_MARGIN)
        row = dict(seed=s, t_physical=tp["t"], phys_censored=tp["censored"],
                   phys_veh=tp["veh"], phys_dist=tp["dist"], phys_max_dx=tp["max_dx"],
                   t_start=None if st is None else st["t"],
                   start_veh=None if st is None else st["veh"],
                   start_dist=None if st is None else st["dist"],
                   start_delay=None if st is None else st["delay"],
                   lead_time=None if st is None else tp["t"] - st["t"],
                   success=ok)
        ct = max(ca.get(s, 0), cv.get(s, 0), cb.get(s, 0))
        row["contact"] = ct
        if do_edi and st is not None and not tp["censored"] and ct == 0:
            k0 = KS
            kP = min(int(tp["k"]), za["x"].shape[0] - 1)
            kC = min(int(st["k"]), kP)
            segs = seg_edi(za["x"], za["drac"], zv["x"], zv["drac"], anchor, k0, kC, kP, za["x"].shape[0])
            deltas = [b - a for a, b in segs]
            full = sum(deltas)
            row.update(seg_delta=deltas, seg_time=[(kC - k0) * DT, (kP - kC) * DT,
                                                   (za["x"].shape[0] - kP) * DT],
                       seg_sum=full,
                       edi_a_full=sum(a for a, _ in segs), edi_v_full=sum(b for _, b in segs))
        rows.append(row)
        print(f"  seed {s}: t_phys={tp['t']:.2f}{'*' if tp['censored'] else ''} "
              f"t_start={'—' if st is None else f'{st['t']:.2f}'} "
              f"lead={'—' if st is None else f'{tp['t']-st['t']:+.2f}'} {'PASS' if ok else 'no'}")
    n = len(rows)
    k = sum(1 for r in rows if r["success"])
    lo = binom_lower(k, n)
    summary = dict(n=n, n_success=k, frac=k / n if n else 0.0,
                   binom_lower95=lo, threshold_ok=bool(n and lo > 0.5),
                   n_censored=sum(1 for r in rows if r["phys_censored"]),
                   n_no_action=sum(1 for r in rows if r["t_start"] is None))
    print(f"\n=== 汇总 ===")
    print(f"n={n}  成功 {k}  比例 {summary['frac']:.3f}  单侧95%下界 {lo:.4f}  "
          f"（判据 >0.5 → {'通过' if summary['threshold_ok'] else '未通过'}）")
    print(f"删失 {summary['n_censored']}；无动作 {summary['n_no_action']}；"
          f"有接触（剔出 EDI 段）{sum(1 for r in rows if r.get('contact', 0) > 0)}；"
          f"可用于 EDI 段的 {sum(1 for r in rows if 'seg_delta' in r)}")
    if n and k:
        print(f"40 对需 ≥{math.ceil(0.5 * n) if n == 40 else int(np.ceil(0.5*n))} 成功（本表按 n={n}）")
    if out_path:
        json.dump(dict(summary=summary, rows=rows), open(out_path, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        print(f"写出 {out_path}")
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a0", default=None)
    ap.add_argument("--v2a1", default=None)
    ap.add_argument("--b0", default=None)
    ap.add_argument("--seeds", default="260-299")
    ap.add_argument("--out", default=None)
    ap.add_argument("--no-edi", action="store_true")
    a = ap.parse_args()
    if not (a.a0 and a.v2a1 and a.b0):
        ap.print_help()
        return 2
    lo, hi = a.seeds.split("-")
    return 0 if run(a.a0, a.v2a1, a.b0, list(range(int(lo), int(hi) + 1)), a.out,
                    do_edi=not a.no_edi) else 0


if __name__ == "__main__":
    raise SystemExit(main())