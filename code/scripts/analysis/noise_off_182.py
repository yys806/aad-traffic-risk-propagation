#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.8.2 / Y2 机制：关掉感知噪声后效应还在吗（2x2 关键一格）。

口径与主批完全一致，只改一个开关：noise=False（关感知误差 Vs/rc）。
Tprime 保持主批实际的 1.0 s。

先跑 2 个种子判断确定性（噪声是唯一随机源 → 关了可能所有种子轨迹相同），
相同就按 n=1 报告，不把重复运行当独立样本。

用法：
  python noise_off_182.py --out <json> --seeds 240-241
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

HDM = Path(__file__).resolve().parents[1] / "hdm"
if str(HDM) not in sys.path:
    sys.path.insert(0, str(HDM))

import run_076_periodic as R   # noqa: E402
import run_s1_batch as B       # noqa: E402

DRAC_TH, CAP = 3.4, 5.6
ZONE_LEN, NEAR_SKIP = 1500.0, 400.0
L = float(B.BASE["L"])
WARM = float(B.BASE["warm"])


def edi_far_of(res):
    k0 = int(round(WARM / 0.05))
    hx = np.asarray(res["hist_x"], dtype=float)
    x_src = float(hx[min(k0, hx.shape[0] - 1), 0])
    drac = np.asarray(res["drac"], dtype=float)
    dt = float(res.get("dt", 0.05))
    tot = 0.0
    for k in range(max(k0, 1), hx.shape[0]):
        d = (x_src - hx[k, 1:]) % L
        m = (d > NEAR_SKIP) & (d <= ZONE_LEN)
        if not m.any():
            continue
        dr = drac[k, 1:][m]
        ok = np.isfinite(dr) & (dr > DRAC_TH)
        if ok.any():
            tot += float(np.minimum(np.maximum(dr[ok] - DRAC_TH, 0.0), CAP).sum()) * dt
    return tot, x_src


def run_pair(seed: int):
    MP = B._patch_controller()
    out = {}
    traj = {}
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
        kw["noise"] = False                    # 🔴 只改这一处
        t0 = time.time()
        _, res = R.run_one(run_arm, seed, **kw)
        e, x_src = edi_far_of(res)
        hx = np.asarray(res["hist_x"], dtype=np.float32)
        lane = np.asarray(res["hist_lane"], dtype=np.int8)
        traj[name] = (hx, lane.copy())
        out[name] = dict(edi=e, secs=round(time.time() - t0, 1),
                         lc=int((np.diff(lane, axis=0) != 0).sum()))
        del res
    return seed, out, traj


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="240-241")
    ap.add_argument("--control", default="D:/hermes-yan/projects/AAD/results/ledger_1.8.1.json")
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    t_all = time.time()
    results, trajs = {}, {}
    for s in seeds:
        sd, out, traj = run_pair(s)
        results[sd] = out
        trajs[sd] = traj
        print(f"  seed {sd}: A0 {out['A0']['edi']:.4f} (lc {out['A0']['lc']})  "
              f"V2A1 {out['V2A1']['edi']:.4f} (lc {out['V2A1']['lc']})  "
              f"[{out['A0']['secs']}+{out['V2A1']['secs']}s]", flush=True)

    # N1 确定性
    det = None
    if len(seeds) >= 2:
        a0, a1 = trajs[seeds[0]]["A0"][0], trajs[seeds[1]]["A0"][0]
        det = float(np.abs(a0 - a1).max())
        print(f"\nN1 确定性：seed{seeds[0]} vs seed{seeds[1]} 的 A0 hist_x 最大差 = {det:.3e}"
              f" → {'逐位相同（按 n=1 报告）' if det == 0 else '不同（可当独立样本）'}")

    # 比值
    rows = []
    for s in seeds:
        e0, e1 = results[s]["A0"]["edi"], results[s]["V2A1"]["edi"]
        r = e1 / e0 if e0 > 1e-9 else float("nan")
        rows.append(dict(seed=s, a0=e0, v2=e1, ratio=r))
    import statistics as st
    rs = [r["ratio"] for r in rows if np.isfinite(r["ratio"])]
    med = float(st.median(rs)) if rs else float("nan")

    # N2 指标是否还活
    arm_low = all(min(r["a0"], r["v2"]) < 5.0 for r in rows)
    print(f"\nN2 指标活性：A0 中位 {st.median([r['a0'] for r in rows]):.2f}，"
          f"V2A1 中位 {st.median([r['v2'] for r in rows]):.2f} → "
          f"{'❌ 两臂都 <5，EDI 在无噪声下失效，不能判方向' if arm_low else '✅ 有量级'}")

    # 对照（噪声开）
    ctrl = {}
    try:
        c = json.load(open(a.control, encoding="utf-8"))
        for r in c.get("rows", []):
            ctrl[int(r["seed"])] = (r["a0"], r["v2"])
    except Exception as exc:  # noqa: BLE001
        print(f"  [WARN] 读不到对照：{exc}")
    ctrl_med = float("nan")
    if ctrl:
        cr = [v[1] / v[0] for s, v in ctrl.items() if s in seeds and v[0] > 1e-9]
        if cr:
            ctrl_med = float(st.median(cr))
            print(f"  对照（噪声开，同种子）：中位 {ctrl_med:.4f}  逐种子 {[round(x,3) for x in cr]}")

    print(f"\n=== 噪声关：比值中位 {med:.4f}（逐种子 {[round(r['ratio'],3) for r in rows]}）===")
    print(f"    参照：噪声开主批 20 种子 = 1.7356，95% CI [1.6487, 1.9277]")

    out = dict(noise=False, tprime=1.0, seeds=seeds, rows=rows, median=med,
               determinism_maxdiff=det, edi_dead=bool(arm_low),
               control_median=ctrl_med,
               wall_s=round(time.time() - t_all, 1),
               note="只改 noise=False；其余与主批一致")
    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}；总耗时 {time.time()-t_all:.1f}s")


if __name__ == "__main__":
    main()
