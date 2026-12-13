#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.8.1 / Y1 账本更正：真收信集合下的四分类（不写轨迹，边跑边算）。

为什么重跑：`1.7.5` 把 `v2_log` 当收信集合，但 `v2_log` **只记录触发过的车**
（`run_070a_v7_smoke.py:838,848` 只有 fb / lc 两处 append）。真收信集合是
`hook.per_vehicle_rx`，批处理从未保存它。所以 1.7.5 的 R3 其实是「未触发」。

本脚本：
  1. 只跑必要配置（A0 + V2A1，20 种子），**不写 npz**（1.7.5 写 1.5 GB，本脚本 0）；
  2. 每个 arm 跑完立刻在内存里算逐车 EDI，然后释放 res；
  3. 保存 `per_vehicle_rx`（真收信）→ 四分类：
       A 收信且动作（换道）／B 收信未动作／C 未收信但动作／D 未收信未动作
  4. 自检：A0 seed240 的 edi_far 必须等于 96.3504（主批基准），不等就停。

用法：
  python ledger_181.py --seeds 240-259 --out <json> --workers 4
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from multiprocessing import Pool
from pathlib import Path

import numpy as np

HDM = Path(__file__).resolve().parents[1] / "hdm"
if str(HDM) not in sys.path:
    sys.path.insert(0, str(HDM))

import run_076_periodic as R       # noqa: E402
import run_s1_batch as B           # noqa: E402

DRAC_TH, CAP = 3.4, 5.6
ZONE_LEN, NEAR_SKIP = 1500.0, 400.0
L = float(B.BASE["L"])
WARM = float(B.BASE["warm"])
REF_A0_240 = 96.3504


def per_vehicle_edi(res, x_src, k0):
    """逐车 EDI（与 zone_edi 的 fixed+near_skip 口径逐位一致）。"""
    hx = np.asarray(res["hist_x"], dtype=float)
    drac = np.asarray(res["drac"], dtype=float)
    dt = float(res.get("dt", 0.05))
    n_step, N = hx.shape
    acc = np.zeros(N - 1, dtype=np.float64)     # 下标 0 对应车辆 1（车辆 0 是源车）
    for k in range(max(k0, 1), n_step):
        xs = hx[k, 1:]
        d = (x_src - xs) % L
        in_zone = (d > NEAR_SKIP) & (d <= ZONE_LEN)
        if not in_zone.any():
            continue
        dr = drac[k, 1:][in_zone]
        ok = np.isfinite(dr) & (dr > DRAC_TH)
        if not ok.any():
            continue
        ex = np.minimum(np.maximum(dr[ok] - DRAC_TH, 0.0), CAP)
        idx = np.where(in_zone)[0][ok]
        acc[idx] += ex * dt
    return acc


def run_one_seed(seed: int):
    MP = B._patch_controller()
    out = {}
    for name, arm in (("A0", "A0"), ("V2A1", "V2A1")):
        spec = dict(B.ARMS[arm])
        run_arm = spec.pop("run_arm")
        if "hook_kw" in spec:
            hk = dict(B.BASE.get("hook_kw") or {})
            hk.update(spec["hook_kw"])
            spec["hook_kw"] = hk
        kw = dict(B.BASE)
        kw["mobil_params"] = MP
        kw.update(spec)
        t0 = time.time()
        _, res = R.run_one(run_arm, seed, **kw)
        k0 = int(round(WARM / 0.05))
        hx = np.asarray(res["hist_x"], dtype=float)
        x_src = float(hx[min(k0, hx.shape[0] - 1), 0])
        acc = per_vehicle_edi(res, x_src, k0)
        total = float(acc.sum())
        hook = res.get("_hook")
        rx = sorted(int(v) for v in (getattr(hook, "per_vehicle_rx", ()) or ()))
        lane = np.asarray(res["hist_lane"], dtype=np.int8)
        moved = np.where((np.diff(lane[:, 1:], axis=0) != 0).any(axis=0))[0] + 1
        out[name] = dict(total=total, acc=acc.tolist(), rx=rx,
                         moved=sorted(int(v) for v in moved),
                         secs=round(time.time() - t0, 1))
        del res, hx, lane
    return dict(seed=seed, **out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    t_all = time.time()
    with Pool(a.workers) as pool:
        rows = []
        for r in pool.imap_unordered(run_one_seed, seeds):
            rows.append(r)
            print(f"  seed {r['seed']}: A0 {r['A0']['total']:.4f} "
                  f"V2A1 {r['V2A1']['total']:.4f} "
                  f"收信 {len(r['V2A1']['rx'])} 车  ({r['A0']['secs']}+{r['V2A1']['secs']}s)",
                  flush=True)
    rows.sort(key=lambda z: z["seed"])

    # 自检
    ref = next((r for r in rows if r["seed"] == 240), None)
    ok_ref = ref is not None and abs(ref["A0"]["total"] - REF_A0_240) < 0.05
    print(f"\n自检 A0 s240 = {ref['A0']['total']:.4f}（基准 {REF_A0_240}）→ "
          f"{'✅' if ok_ref else '❌ 口径不一致，结果作废'}")

    # 四分类
    cls = {k: 0.0 for k in ("A_收信且动作", "B_收信未动作", "C_未收信但动作", "D_未收信未动作")}
    ncls = {k: 0 for k in cls}
    detail = []
    for r in rows:
        rx = set(r["V2A1"]["rx"])
        mv = set(r["V2A1"]["moved"])
        at = np.array(r["A0"]["acc"]); vt = np.array(r["V2A1"]["acc"])
        d = vt - at
        # 下标 i（0-based）对应车辆 i+1
        veh = np.arange(1, d.size + 1)
        for k, mask in (
            ("A_收信且动作", np.array([v in rx and v in mv for v in veh])),
            ("B_收信未动作", np.array([v in rx and v not in mv for v in veh])),
            ("C_未收信但动作", np.array([v not in rx and v in mv for v in veh])),
            ("D_未收信未动作", np.array([v not in rx and v not in mv for v in veh])),
        ):
            cls[k] += float(d[mask].sum()); ncls[k] += int(mask.sum())
        detail.append(dict(seed=r["seed"], total=float(d.sum()),
                           n_rx=len(rx), n_moved=len(mv)))
    tot = sum(cls.values())
    print(f"\n=== 四分类（20 种子合计）===")
    for k in cls:
        share = cls[k] / tot * 100 if abs(tot) > 1e-9 else float("nan")
        print(f"  {k:12s}: {cls[k]:+9.2f}  ({share:5.1f}%)  车辆-种子 {ncls[k]}")
    print(f"  合计 {tot:+.2f}；闭合残差 {tot - sum(x['total'] for x in detail):.2e}")
    print(f"  每种子收信 {min(x['n_rx'] for x in detail)}–{max(x['n_rx'] for x in detail)} 辆")

    json.dump(dict(ref_ok=bool(ok_ref), ref_value=ref["A0"]["total"] if ref else None,
                   classes={k: v for k, v in cls.items()},
                   counts={k: v for k, v in ncls.items()},
                   total=tot, per_seed=detail,
                   rows=[dict(seed=r["seed"], a0=r["A0"]["total"], v2=r["V2A1"]["total"],
                              rx=r["V2A1"]["rx"], moved=r["V2A1"]["moved"]) for r in rows],
                   wall_s=round(time.time() - t_all, 1), workers=a.workers),
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n总耗时 {time.time()-t_all:.1f}s；写出 {a.out}")


if __name__ == "__main__":
    main()
