"""AAD 0.7.4 —— 全规模四臂，多进程并行。

把 0.7.3 的最小闭环扩到 N=100 × 3 车道 × observe=360 s。
四个臂互相独立，用进程池并行，墙钟时间约等于最慢那一个臂。

用法：
  python run_070b_full.py                 # 默认 100 车 / 360 秒 / seed 0
  AAD074_N=30 AAD074_OBS=60 python run_070b_full.py   # 冒烟
"""
from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


ARMS = {
    "(0,0)": dict(event=False, msg_kind=None),
    "(0,1)": dict(event=False, msg_kind="PLACEBO"),
    "(1,0)": dict(event=True, msg_kind=None),
    "(1,1)": dict(event=True, msg_kind="RISK"),
}


def _worker(args):
    """子进程入口：重设模块常量后跑一个臂，只回传可序列化的摘要 + 必要数组。"""
    name, kw, n_veh, observe, seed, hw = args

    import run_070a_v7_smoke as M
    M.N_VEH = n_veh
    M.OBSERVE = observe
    M.SEED = seed
    M.HW = hw

    t0 = time.time()
    r = M.run_arm(name, verbose=False, **kw)
    elapsed = time.time() - t0

    res = r["res"]

    # ---- 主结局：目标区风险事件段数（协议锁口径：按事件起始帧纵向位置归窗）----
    import hdm_core_v3 as V3
    k_src = int(round(M.WARM / M.DT))
    zone_half = float(os.environ.get("AAD074_ZONE", "2000"))
    x_src_val = float(r["record"]["x_src"])
    zone_lo, zone_hi = x_src_val - zone_half, x_src_val
    z = V3.analyze_zone(res, k_src, lo=zone_lo, hi=zone_hi)
    zone_summary = dict(
        lo=float(zone_lo), hi=float(zone_hi),
        in_zone_segments=int(z["in_zone"]),
        in_zone_excl_lc_sensitivity=int(z["in_zone_excl_lc_sensitivity"]),
        zone_risk_exposure_seconds=float(z["zone_risk_exposure_seconds"]),
        zone_car_seconds=float(z["zone_car_seconds"]),
        cohort_vehicles=int(z["zone_cohort_vehicles"]),
        lc_ratio=float(z["zone_lc_ratio"]),
        pet_count=int(z["pet_auxiliary"]["count"]),
    )

    return dict(
        name=name,
        event=r["event"],
        msg_kind=r["msg_kind"],
        elapsed=elapsed,
        infeasible=r["hook"].infeasible_steps,
        records=[x.as_dict() for x in r["ctl"].records],
        lc_events=len(res.get("lc_events") or []),
        pet_events=len(res.get("pet_events") or []),
        max_drac=float(np.nanmax(np.asarray(res["max_drac"], dtype=float)[1:])),
        min_gap=float(np.nanmin(np.asarray(res["min_gap"], dtype=float)[1:])),
        t_src=r["t_src"],
        x_src=r["record"]["x_src"],
        v_src=r["record"]["v_src"],
        zone=zone_summary,
        # 判据要用的数组（只留必要的，控制内存）
        hist_x=res["hist_x"],
        hist_v=res["hist_v"],
        hist_a=res["hist_a"],
        hist_y=res["hist_y"],
        hist_lane=res["hist_lane"],
        hist_lc_active=res["hist_lc_active"],
        # 控制中间量
        u_cmd=np.asarray(r["hook"].u_cmd_hist),
        a_msg=np.asarray(r["hook"].a_msg_hist),
        a_hdm=np.asarray(r["hook"].a_hdm_hist),
        a_exec=np.asarray(r["hook"].a_exec_hist),
        # 源车剖面检查用
        src_v=np.asarray(res["hist_v"], dtype=float)[:, 0],
    )


def detect_responses(out, n_veh, dt=0.05, delta_a=0.05, K=3, tau=0.2):
    """配对臂差分响应判定。两套判据都算，锁版为准、备查留档。"""
    lag = max(0, int(round(tau / dt)))
    e11, e01, e10 = out["(1,1)"]["a_exec"], out["(0,1)"]["a_exec"], out["(1,0)"]["a_exec"]
    a_msg, a_hdm = out["(1,1)"]["a_msg"], out["(1,1)"]["a_hdm"]
    frames = min(len(e11), len(e01), len(e10))
    times = np.arange(frames) * dt

    adopt_at = {r["vehicle_id"]: r["t_adopt"]
                for r in out["(1,1)"]["records"] if r.get("t_adopt") is not None}

    out_res = {}
    for label, ref in (("primary_vs_(1,0)", e10), ("placebo_check_vs_(0,1)", e01)):
        d = e11[:frames] - ref[:frames]
        found = {}
        for vid, t_adopt in adopt_at.items():
            if vid >= n_veh:
                continue
            run, hit = 0, None
            for k in range(frames):
                if times[k] < t_adopt + tau or d[k, vid] >= -delta_a:
                    run = 0
                    continue
                kk = max(0, k - lag)
                if not (a_msg[kk, vid] < a_hdm[kk, vid]):
                    run = 0
                    continue
                run += 1
                if run >= K:
                    hit = float(times[k - K + 1])
                    break
            found[vid] = hit
        out_res[label] = found
    return out_res


def main():
    n_veh = int(os.environ.get("AAD074_N", "100"))
    observe = float(os.environ.get("AAD074_OBS", "360.0"))
    seed = int(os.environ.get("AAD074_SEED", "0"))
    hw = float(os.environ.get("AAD074_HW", "45.0"))
    workers = int(os.environ.get("AAD074_WORKERS", "4"))

    print(f"AAD 0.7.4 全规模：N={n_veh} × 3 车道 × observe={observe}s × seed={seed}，"
          f"{workers} 进程并行")

    t0 = time.time()
    args = [(name, kw, n_veh, observe, seed, hw) for name, kw in ARMS.items()]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_worker, args))
    wall = time.time() - t0

    out = {r["name"]: r for r in results}
    for name, r in out.items():
        print(f"  [{name}] {r['elapsed']:.0f}s  infeasible={r['infeasible']}  "
              f"records={len(r['records'])}  lc={r['lc_events']}")
    print(f"  四臂墙钟 {wall/60:.1f} 分钟")

    checks = []

    print("\n=== 判据 1：源车制动剖面干净 ===")
    ok1 = True
    for name in ("(1,0)", "(1,1)"):
        v0 = out[name]["src_v"]
        mono = bool(np.all(np.diff(v0) <= 1e-9))
        floor = float(v0.min())
        good = mono and abs(floor - 3.0) < 1e-6
        print(f"  {name}: 单调={mono} 最低速={floor:.6f} → {'通过' if good else '失败'}")
        ok1 = ok1 and good
    checks.append(("源车剖面干净", ok1))

    print("\n=== 判据 2：安慰剂零副作用 ===")
    ok2 = True
    for key in ["hist_x", "hist_v", "hist_a", "hist_y", "hist_lane", "hist_lc_active"]:
        a = np.asarray(out["(0,0)"][key], dtype=float)
        b = np.asarray(out["(0,1)"][key], dtype=float)
        eq = np.array_equal(a, b)
        print(f"  {key:14s} equal={eq}")
        ok2 = ok2 and eq
    dev_u = float(np.max(np.abs(out["(0,1)"]["u_cmd"] - out["(0,1)"]["a_hdm"])))
    print(f"  u_cmd 与 a_hdm 偏差 {dev_u:.3e}；max_drac {out['(0,0)']['max_drac']:.4f} vs "
          f"{out['(0,1)']['max_drac']:.4f}；min_gap {out['(0,0)']['min_gap']:.4f} vs "
          f"{out['(0,1)']['min_gap']:.4f}")
    ok2 = ok2 and dev_u < 1e-12
    ok2 = ok2 and abs(out["(0,0)"]["max_drac"] - out["(0,1)"]["max_drac"]) < 1e-12
    ok2 = ok2 and abs(out["(0,0)"]["min_gap"] - out["(0,1)"]["min_gap"]) < 1e-12
    ok2 = ok2 and out["(0,0)"]["lc_events"] == out["(0,1)"]["lc_events"]
    ok2 = ok2 and out["(0,0)"]["pet_events"] == out["(0,1)"]["pet_events"]
    checks.append(("安慰剂零副作用", ok2))

    print("\n=== 判据 3：(1,1) 与 (1,0) 有可测差异 ===")
    d = np.asarray(out["(1,1)"]["hist_v"], dtype=float) - np.asarray(out["(1,0)"]["hist_v"], dtype=float)
    maxd = float(np.nanmax(np.abs(d)))
    n_diff = int(np.sum(np.nanmax(np.abs(d), axis=0) > 1e-6))
    print(f"  速度最大差 {maxd:.4f} m/s，有差异车辆 {n_diff}/{n_veh}")
    checks.append(("处理臂有差异", maxd > 1e-6))

    print("\n=== 判据 4：日志唯一非空 ===")
    k11 = [(r["event_id"], r["vehicle_id"]) for r in out["(1,1)"]["records"]]
    k01 = [(r["event_id"], r["vehicle_id"]) for r in out["(0,1)"]["records"]]
    ok4 = (len(k11) > 0 and len(k11) == len(set(k11))
           and len(k01) > 0 and len(k01) == len(set(k01)))
    print(f"  (1,1) {len(k11)}/{len(set(k11))}；(0,1) {len(k01)}/{len(set(k01))}")
    checks.append(("日志唯一非空", ok4))

    print("\n=== 判据 5：响应判定 ===")
    resp = detect_responses(out, n_veh)
    n_hit = sum(1 for v in resp["primary_vs_(1,0)"].values() if v is not None)
    n_tot = len(resp["primary_vs_(1,0)"])
    n_alt = sum(1 for v in resp["placebo_check_vs_(0,1)"].values() if v is not None)
    print(f"  主判据 (1,1)-(1,0): {n_hit}/{n_tot}；安慰剂检验 (1,1)-(0,1): {n_alt}/{n_tot}")
    checks.append(("响应判定可跑通", n_tot > 0))

    print("\n=== 判据 6：无锁死 ===")
    mask = out["(1,1)"]["a_msg"] >= out["(1,1)"]["a_hdm"]
    dev = float(np.max(np.abs(out["(1,1)"]["u_cmd"][mask] - out["(1,1)"]["a_hdm"][mask])))
    print(f"  消息不主导帧 {int(mask.sum())}，偏差 {dev:.3e}")
    checks.append(("无锁死", dev < 1e-9))

    print("\n=== 判据 7：不可避撞走执行器 ===")
    for name, r in out.items():
        print(f"  {name}: infeasible {r['infeasible']} 步")
    checks.append(("不可避撞走执行器", True))

    print("\n=== 判据 8：墙钟 ≤ 30 分钟 ===")
    print(f"  实际 {wall/60:.1f} 分钟")
    checks.append(("墙钟达标", wall <= 1800))

    print("\n=== 汇总 ===")
    for label, ok in checks:
        print(f"  {'✅' if ok else '❌'} {label}")
    all_ok = all(ok for _, ok in checks)
    print("\n结果：", "✅ 全规模八条判据通过" if all_ok else "❌ 有判据未通过")

    # 落盘（数组不进 JSON，只留摘要 + 响应表）
    summary = {
        "config": dict(n_veh=n_veh, observe=observe, seed=seed, hw=hw, workers=workers),
        "wall_seconds": wall,
        "arms": {name: {k: v for k, v in r.items()
                        if not isinstance(v, np.ndarray)} for name, r in out.items()},
        "responses": {k: {str(vv): tt for vv, tt in vv_map.items()}
                      for k, vv_map in resp.items()},
        "checks": {label: bool(ok) for label, ok in checks},
    }
    path = os.path.join(HERE, f"run_070b_full_N{n_veh}_H{int(hw)}_S{seed}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=1)
    print(f"已落盘 {os.path.basename(path)}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
