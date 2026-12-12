#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Y1 事件级归账（离线，零仿真）：验证 GPT 提的时序与空间归因。

要回答三个问题：
  Q1 换道后源道直接后车的响应时序：先「净距变大」→ 再「额外加速」→ 再「逼近新前车」→ 才「超阈值」？
     若超阈值的增量出现在后车加速之前，M1 的因果链顺序就错了。
  Q2 增量落在哪条道？若主要在目标道（被插入变得拥挤），那是另一种机制。
  Q3 同一辆车、同一时刻，换成「前车留在源道」的对照，差异有多大（配对）。

做法：
  · 取处理组（V2A1）的事件清单 `*_events.json`：每条的 `veh_id`（换出车）、`from_lane`、`t_start`。
  · 在 t_start 那一帧，找源道（from_lane）里紧邻换出车之后的**直接后车** f。
  · 在【处理组】与【对照组 A0】里同时跟踪 f 在 [t_start, t_start+H] 的行为：
      gap_f  = f 到其在源道前车的净距（扣车长 5 m）
      a_f    = 有限差分加速度
      drac_f = npz 里的 drac（超阈值为 >3.4）
  · 配对比较（同一 f、同一时刻），并检查超阈值事件是否先于加速。
  · 空间归因：把窗口 EDI 按车道拆开（需 --edi-by-lane）。

口径与 `y1_metric_decomp.py` 一致：锚点 = t=20 s 源车位置，窗口 (400,1500] m，EDI 乘 dt=0.05。
"""
import argparse
import glob
import json
import os

import numpy as np

L = 15000.0
DT = 0.05
KS = 400
CAR_LEN = 5.0
DRAC_TH, DRAC_CAP = 3.4, 5.6
D_LO, D_HI = 400.0, 1500.0


def leader_of(x, lane, i):
    """同车道、紧邻其前方的车辆下标；无则 -1。"""
    ln = lane[i]
    same = np.where(lane == ln)[0]
    dx = (x[same] - x[i]) % L
    dx[dx <= 0] = np.inf
    if not np.isfinite(dx).any():
        return -1
    j = int(np.argmin(dx))
    return int(same[j]) if np.isfinite(dx[j]) else -1


def follower_of(x, lane, i):
    """同车道、紧邻其**后方**的车辆下标；无则 -1。"""
    ln = lane[i]
    same = np.where(lane == ln)[0]
    dx = (x[i] - x[same]) % L
    dx[dx <= 0] = np.inf
    if not np.isfinite(dx).any():
        return -1
    j = int(np.argmin(dx))
    return int(same[j]) if np.isfinite(dx[j]) else -1


def gap_to_leader(x, lane, i):
    j = leader_of(x, lane, i)
    if j < 0:
        return np.inf
    return float((x[j] - x[i]) % L) - CAR_LEN


def track(z, fid, k0, H_steps, arrays=None):
    """跟踪一辆车在 [k0, k0+H] 的 gap / a / drac。

    2026-12-12：npz 的**每次成员访问都会重新解压整个数组**（6000x709），
    旧版在 events 循环里反复调用本函数 → 每个事件多解压 4 次全量数组，
    20 个种子要跑 3 小时以上。现在由调用方预解压一次并传 arrays。
    """
    if arrays is not None:
        X, V, LN, D = arrays
    else:
        X, V, LN, D = z["x"], z["v"], z["lane"], z["drac"]
    n = X.shape[0]
    k1 = min(k0 + H_steps, n - 1)
    gaps, accs, dracs, vels = [], [], [], []
    for k in range(k0, k1 + 1):
        x = np.asarray(X[k]); lane = np.asarray(LN[k])
        if int(lane[fid]) != int(np.asarray(LN[k0])[fid]):
            break  # 该车自己换出去了，后续不可比
        gaps.append(gap_to_leader(x, lane, fid))
        vels.append(float(V[k, fid]))
        dracs.append(float(D[k, fid]))
    if len(vels) < 3:
        return None
    v = np.array(vels)
    a = np.diff(v) / DT
    return dict(gap=np.array(gaps), a=a, drac=np.array(dracs), v=v,
                n=len(vels))


def first_time(mask, times):
    idx = np.where(mask)[0]
    return float(times[idx[0]]) if idx.size else np.nan


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="含 A0_*.npz / V2A1_*.npz / *_events.json")
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--H", type=float, default=8.0, help="事件后跟踪时长（秒）")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = [int(s) for s in range(int(lo), int(hi) + 1)]
    Hs = int(round(a.H / DT))

    rows = []
    for s in seeds:
        pt = os.path.join(a.dir, f"V2A1_{s}.npz")
        pa = os.path.join(a.dir, f"A0_{s}.npz")
        pe = os.path.join(a.dir, f"V2A1_{s}_events.json")
        if not (os.path.exists(pt) and os.path.exists(pa) and os.path.exists(pe)):
            print(f"[跳过] seed {s} 文件不全")
            continue
        zt, za = np.load(pt), np.load(pa)
        # 2026-12-12：npz 成员每次访问都重新解压，这里一次性取出（性能关键）
        AT = (zt["x"], zt["v"], zt["lane"], zt["drac"])
        AA = (za["x"], za["v"], za["lane"], za["drac"])
        ev = json.load(open(pe, encoding="utf-8"))
        if isinstance(ev, dict):
            ev = ev.get("lc_events") or ev.get("events") or []
        n_used = 0
        for e in ev:
            try:
                vid = int(e["veh_id"]); tl = float(e["t_start"]); fl = int(e["from_lane"])
            except Exception:
                continue
            k0 = int(round(tl / DT))
            if k0 < KS or k0 >= AT[0].shape[0] - Hs - 2:
                continue
            xt = np.asarray(AT[0][k0]); lt = np.asarray(AT[2][k0])
            xa = np.asarray(AA[0][k0]); la = np.asarray(AA[2][k0])
            if int(lt[vid]) != fl:
                continue
            f = follower_of(xt, lt, vid)
            if f < 0 or f == vid:
                continue
            T = track(None, f, k0, Hs, arrays=AT)
            if T is None:
                continue
            A = track(None, f, k0, Hs, arrays=AA)
            if A is None:
                continue
            m = min(T["n"], A["n"])
            tt = np.arange(m) * DT
            g_t, g_a = T["gap"][:m], A["gap"][:m]
            a_t, a_a = T["a"][:m - 1], A["a"][:m - 1]
            d_t, d_a = T["drac"][:m], A["drac"][:m]
            # 截顶超额贡献
            ex_t = np.minimum(np.maximum(d_t - DRAC_TH, 0.0), DRAC_CAP)
            ex_a = np.minimum(np.maximum(d_a - DRAC_TH, 0.0), DRAC_CAP)
            # 时序：首次净距正跳（>1 m，相对对照）、首次额外加速（>0.3）、首次超阈
            dgap = g_t - g_a
            t_gap = first_time(dgap > 1.0, tt)
            t_acc = first_time((a_t - a_a) > 0.3, tt[:-1])
            t_thr = first_time((ex_t > 0) & (ex_a <= 0), tt)
            rows.append(dict(seed=s, veh=vid, follower=f, t_lc=tl,
                             gap0=float(g_a[0]),
                             d_gap_2s=float(np.nanmean(dgap[min(int(2 / DT), m - 1):]) if m > 40 else np.nan),
                             d_gap_max=float(np.nanmax(dgap)),
                             extra_acc_max=float(np.nanmax(a_t - a_a)) if a_t.size else np.nan,
                             d_edi=float((ex_t.sum() - ex_a.sum()) * DT),
                             t_gap=t_gap, t_acc=t_acc, t_thr=t_thr,
                             thr_before_acc=bool(np.isfinite(t_thr) and (not np.isfinite(t_acc) or t_thr < t_acc))))
            n_used += 1
        print(f"  seed {s}: 事件 {len(ev)}，可用配对 {n_used}", flush=True)

    if not rows:
        print("没有可用配对"); return
    de = np.array([r["d_gap_2s"] for r in rows], dtype=float)
    ea = np.array([r["extra_acc_max"] for r in rows], dtype=float)
    ed = np.array([r["d_edi"] for r in rows], dtype=float)
    tg = np.array([r["t_gap"] for r in rows], dtype=float)
    ta = np.array([r["t_acc"] for r in rows], dtype=float)
    tt_ = np.array([r["t_thr"] for r in rows], dtype=float)
    out = dict(n=len(rows), H=a.H,
               d_gap_2s_med=float(np.nanmedian(de)),
               extra_acc_max_med=float(np.nanmedian(ea)),
               d_edi_sum=float(np.nansum(ed)),
               d_edi_med=float(np.nanmedian(ed)),
               frac_pos_edi=float(np.nanmean(ed > 0)),
               t_gap_med=float(np.nanmedian(tg)),
               t_acc_med=float(np.nanmedian(ta)),
               t_thr_med=float(np.nanmedian(tt_)),
               n_thr=float(np.isfinite(tt_).sum()),
               thr_before_acc=float(np.mean([r["thr_before_acc"] for r in rows])),
               rows=rows)
    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print(f"\n=== 事件级配对（{len(rows)} 条，跟踪 {a.H}s）===")
    print(f"2 s 后净距变化（处理−对照）中位      {out['d_gap_2s_med']:+.2f} m")
    print(f"额外加速度峰值 中位                  {out['extra_acc_max_med']:+.2f} m/s²")
    print(f"该车截顶 EDI 增量 合计               {out['d_edi_sum']:+.3f}")
    print(f"其中增量 >0 的比例                   {out['frac_pos_edi']:.1%}")
    print(f"首次净距正跳 中位                    {out['t_gap_med']:.2f} s（n={int(np.isfinite(tg).sum())}）")
    print(f"首次额外加速 中位                    {out['t_acc_med']:.2f} s（n={int(np.isfinite(ta).sum())}）")
    print(f"首次超阈（对照未超）中位             {out['t_thr_med']:.2f} s（n={int(out['n_thr'])}）")
    print(f"🔴 超阈先于额外加速的比例            {out['thr_before_acc']:.1%}")
    print(f"\n写出 {a.out}")


if __name__ == "__main__":
    main()
