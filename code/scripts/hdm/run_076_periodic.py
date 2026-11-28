"""0.7.6 持续车流场景入口（周期环绕 + 三车道均匀初始化 + 源车有限脉冲）。

与 0.7.5 及以前的区别：
  · 车队不再是「一次性注入的一列」，而是在长度为 L 的环路上持续行驶
  · 三车道**均匀**初始化（不再全塞中间道靠 MOBIL 分散）
  · 源事件是**有限脉冲**（降速→维持 M 秒→恢复），事件只触发一次

用法：
  python run_076_periodic.py --arm 00 --seed 0 [--obs 140] [--L 6000] [--hw 45] [--hold 15]
"""
import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hdm_core_v3 as V3  # noqa: E402
from hdm_core_v3 import P  # noqa: E402

DT = 0.05
WARM = 20.0
RAMP = 6.0
V_TARGET_EVENT = 3.0


def build_initial(n_per_lane, hw, L, n_lanes, seed):
    """三车道均匀初始化：每道 n_per_lane 辆，等间距铺满环路。

    车道内按 hw 间距排列，起点错开使三道的空隙位置不同（避免完全对称）。
    """
    rng = np.random.default_rng(seed)
    n = n_per_lane * n_lanes
    x = np.zeros(n)
    lane = np.zeros(n, dtype=int)
    pitch = L / n_per_lane
    for li in range(n_lanes):
        off = (li * pitch / n_lanes) % pitch
        for j in range(n_per_lane):
            i = li * n_per_lane + j
            x[i] = off + j * pitch
            lane[i] = li
    return x, lane


def zone_edi(res, x_src, L, zone_len=1000.0, k0=0, drac_th=3.4, cap=5.6):
    """目标区内 EDI（主结局）与区内车·秒。

    目标区 = 源车上游 zone_len 米（按行驶方向），环形下用「源车到该车的后退距离」判定：
        d = (x_src - x) mod L，0 < d <= zone_len 即在区内（d = 0 是源车本身）。
    EDI = dt * Σ_v Σ_t min(max(DRAC - drac_th, 0), cap)，只统计区内、净距 > 0 的帧。
    """
    hx = np.asarray(res["hist_x"], dtype=float)
    drac = np.asarray(res["drac"], dtype=float)
    dt = float(res.get("dt", DT))
    n_step, N = hx.shape
    tot = 0.0
    car_s = 0.0
    zone_frames = 0
    all_frames = 0
    for k in range(max(k0, 1), n_step):
        xs = hx[k, 1:]
        d = (x_src - xs) % L
        in_zone = (d > 1e-9) & (d <= zone_len)
        zone_frames += int(in_zone.sum())
        all_frames += len(xs)
        if not in_zone.any():
            continue
        car_s += float(in_zone.sum()) * dt   # 分母：区内全部车·秒
        dr = drac[k, 1:][in_zone]
        # DRAC 只在净距 > 0 的车上计算，净距非正的帧 DRAC 记为 0，天然排除
        ok = np.isfinite(dr) & (dr > drac_th)
        if not ok.any():
            continue
        excess = np.minimum(np.maximum(dr[ok] - drac_th, 0.0), cap)
        tot += float(excess.sum()) * dt
    norm = tot / car_s if car_s > 0 else 0.0
    frac = zone_frames / all_frames if all_frames else 0.0
    return tot, norm, car_s, None, frac


def run_one(arm, seed, obs=140.0, L=6000.0, hw=45.0, n_lanes=3, hold=15.0, event_gap=500.0):
    """arm: 00 / 01 / 10 / 11"""
    src, opn = arm[0] == "1", arm[1] == "1"
    # 每车道车数由**车头距**决定：pitch = L / n_per_lane 必须等于 hw
    n_per_lane = int(round(L / hw))
    N = n_per_lane * n_lanes
    x_init, lane_init = build_initial(n_per_lane, hw, L, n_lanes, seed)

    # 源车 = 0 号车，放在目标区下游边界外 event_gap 处
    # 取当前 0 号车的纵向位置为起点，其余车辆随之平移
    shift = L - L * 0.35  # 源车放在环上 65% 处以远离接缝
    x_init = x_init - x_init[0] + shift

    t0 = time.time()
    res = V3.run(
        N=N,
        hw=hw,
        n_a=1,
        Tprime=1.0,
        seed=seed,
        v_target=(V_TARGET_EVENT if src else None),
        ramp=RAMP,
        warm=WARM,
        observe=obs,
        record=True,
        drac_log=True,
        n_lanes=n_lanes,
        init_lane=lane_init,
        x_init=x_init,
        enable_lane_change=True,
        fixed_vehicles=(0,),
        periodic=True,
        L_period=L,
        head_hold=hold,
    )
    elapsed = time.time() - t0

    mg = np.asarray(res["min_gap"], dtype=float)[1:]
    drac = np.asarray(res["max_drac"], dtype=float)[1:]

    # 源车位置：t_evt 那一帧的纵向坐标
    k_src = int(round(WARM / DT))
    hx = np.asarray(res["hist_x"], dtype=float)
    x_src = float(hx[min(k_src, hx.shape[0] - 1), 0])

    edi, edi_norm, zone_car_s, segs_in_zone, zone_car_frac = zone_edi(
        res, x_src, L, zone_len=1000.0, k0=k_src, drac_th=3.4, cap=5.6
    )
    out = dict(
        arm=arm, seed=seed, obs=obs, L=L, hw=hw, N=N, n_per_lane=n_per_lane,
        hold=hold, elapsed_s=round(elapsed, 1),
        min_gap=float(np.nanmin(mg)) if np.isfinite(mg).any() else None,
        max_drac=float(np.nanmax(drac)) if np.isfinite(drac).any() else None,
        contact_frames=res.get("contact_frames"),
        infeasible=res["hook"].infeasible_steps if "hook" in res else None,
        x_src=x_src,
        edi=round(edi, 4),
        edi_normalized=round(edi_norm, 6),
        zone_car_seconds=round(zone_car_s, 1),
        zone_car_frac=round(zone_car_frac, 4),
        segs_in_zone=segs_in_zone,
    )
    return out, res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arm", default="00")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--obs", type=float, default=140.0)
    ap.add_argument("--L", type=float, default=6000.0)
    ap.add_argument("--hw", type=float, default=45.0)
    ap.add_argument("--hold", type=float, default=15.0)
    ap.add_argument("--json", default=None)
    a = ap.parse_args()

    t0 = time.time()
    out, res = run_one(a.arm, a.seed, obs=a.obs, L=a.L, hw=a.hw, hold=a.hold)
    wall = time.time() - t0
    out["wall_s"] = round(wall, 1)
    print(json.dumps(out, ensure_ascii=False))
    if a.json:
        Path(a.json).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()