"""AAD 0.7 多车道集成冒烟脚本：2 车道 3 车辆单次换道

依据：
- TASK.md（任务书 B：多车道与换道，交付物 #4）
- 0.7-设计稿-v9-锁版-20261128.md §一（极小规模集成冒烟：2 车道、3 车辆、单次换道）

场景构造：
- 2 条同向车道（lane 0 与 lane 1，车道宽 3.5 m）
- 3 辆车：
  * 车 0（慢前车）：固定在 lane 1，初始 x = 240 m，稳态低速 v = 10.0 m/s
  * 车 1（换道车）：初始在 lane 1，初始 x = 200 m，初始速度 v = 22.0 m/s，受车 0 阻挡后经 MOBIL 评估向 lane 0 发起单次换道
  * 车 2（目标车道后车）：在 lane 0，初始 x = 135 m，稳态巡航速度 v = v0 = 14.0 m/s（与换道车保持安全净距，不触发 b_safe 否决；在换道车横向侵入 >= 0.5 m 时切换前车为车 1，并记录 PET）

运行方式：
    python code/scripts/hdm/smoke_multilane.py
"""
import json
import sys
from pathlib import Path
import numpy as np

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import hdm_core_v3 as H3
from mobil import MobilParams


def run_smoke(verbose=True):
    """执行 2 车道 3 车辆单次换道冒烟并返回完整结果与诊断摘要。"""
    params = MobilParams()
    res = H3.run(
        N=3,
        hw=45.0,
        n_a=1,
        Tprime=0.65,
        seed=0,
        v_target=10.0,
        ramp=0.05,
        warm=0.0,
        observe=12.0,
        noise=False,
        bmax=9.0,
        record=True,
        drac_log=True,
        n_lanes=2,
        init_lane=[1, 1, 0],
        x_init=[240.0, 200.0, 135.0],
        v_init=[10.0, 22.0, 14.0],
        v0_init=[32.0, 32.0, 14.0],
        enable_lane_change=True,
        mobil_params=params,
        fixed_vehicles=(0,),
    )

    dt = res["dt"]
    hx = res["hist_x"]
    hy = res["hist_y"]
    hv = res["hist_v"]
    ha = res["hist_a"]
    hl = res["hist_lane"]
    hlc = res["hist_lc_active"]
    hldr = res["hist_leader"]
    drac = res["drac"]

    lc_events = res["lc_events"]
    pet_events = res["pet_events"]
    ping_pong = H3.detect_ping_pong(lc_events, window_s=10.0)

    # 断言 1：仅发生一次换道（车 1 从 lane 1 -> lane 0），且完整结束
    assert len(lc_events) == 1, f"期望单次换道，实际发生 {len(lc_events)} 次：{lc_events}"
    ev = lc_events[0]
    assert ev["veh_id"] == 1, f"期望车 1 换道，实际 veh_id={ev['veh_id']}"
    assert ev["from_lane"] == 1 and ev["to_lane"] == 0, f"期望 1->0，实际 {ev['from_lane']}->{ev['to_lane']}"
    assert ev["t_end"] is not None, "换道未在仿真时间内完成"
    assert abs((ev["t_end"] - ev["t_start"]) - params.T_lc) < 1e-9, (
        f"过渡时长应为 {params.T_lc}s，实际 {ev['t_end'] - ev['t_start']}"
    )
    assert int(hl[-1, 1]) == 0, f"换道结束后车 1 应在 lane 0，实际 {hl[-1, 1]}"

    # 断言 2：横向位置 y 在过渡期内线性过渡，且纵向加速度全程连续有限
    k_start = int(round(ev["t_start"] / dt))
    k_end = int(round(ev["t_end"] / dt))
    y_from = H3.lane_center_y(1)
    y_to = H3.lane_center_y(0)
    for k in range(k_start, k_end + 1):
        frac = (k - k_start) * dt / params.T_lc
        y_exp = y_from + frac * (y_to - y_from)
        assert abs(hy[k, 1] - y_exp) < 1e-9, f"step {k}: y={hy[k, 1]} != {y_exp}"
    assert np.all(np.isfinite(ha[:, 1])), "纵向加速度含非有限值"
    assert np.all(np.isfinite(drac[:, 1])), "换道车 DRAC 含非有限值（禁止 NOT_APPLICABLE）"

    # 断言 3：目标车道后车（车 2）在车 1 横向侵入 >= 0.5 m 时切换前车为车 1
    first_intrude_k = None
    for k in range(k_start + 1, k_end + 1):
        intr = H3.lateral_intrusion(hy[k, 1], 1, 0)
        if intr >= H3.INTRUSION_THRESHOLD - 1e-12:
            first_intrude_k = k
            break
    assert first_intrude_k is not None, "未检测到横向侵入 >= 0.5 m 的帧"
    assert int(hldr[first_intrude_k - 1, 2]) == -1, (
        f"侵入阈值前车 2 前车应为 -1，实际 {hldr[first_intrude_k - 1, 2]}"
    )
    assert int(hldr[first_intrude_k, 2]) == 1, (
        f"侵入 >= 0.5 m 帧（step {first_intrude_k}）车 2 前车应切为 1，实际 {hldr[first_intrude_k, 2]}"
    )

    # 断言 4：PET 辅助事件成功记录
    assert len(pet_events) >= 1, "期望记录到至少 1 条 PET 辅助事件"
    assert pet_events[0]["lc_veh"] == 1 and pet_events[0]["follower"] == 2
    assert pet_events[0]["pet"] >= 0.0

    # 断言 5：零碰撞、零越界、零瞬移、无乒乓换道
    min_gap_nonfixed = float(np.min(res["min_gap"][1:]))
    assert min_gap_nonfixed >= 0.0, f"出现负净距：{min_gap_nonfixed}"
    assert res["contact_frames"] == 0, f"存在接触帧：{res['contact_frames']}"
    assert res["safety"]["contact_warm"] == 0 and res["safety"]["contact_obs"] == 0
    assert res["safety"]["nonfinite"] == 0 and res["safety"]["teleport"] == 0
    assert len(ping_pong) == 0, f"检测到乒乓换道：{ping_pong}"

    summary = dict(
        scenario="2-lane 3-vehicle single lane-change smoke",
        n_lanes=2,
        n_vehicles=3,
        dt=dt,
        lc_events=lc_events,
        first_intrusion_step=int(first_intrude_k),
        first_intrusion_time=round(first_intrude_k * dt, 4),
        first_intrusion_m=round(H3.lateral_intrusion(hy[first_intrude_k, 1], 1, 0), 4),
        target_follower_leader_before=int(hldr[first_intrude_k - 1, 2]),
        target_follower_leader_at_switch=int(hldr[first_intrude_k, 2]),
        pet_events=pet_events,
        min_gap_by_veh=[
            None if not np.isfinite(g) else round(float(g), 4)
            for g in res["min_gap"]
        ],
        max_drac_by_veh=[round(float(d), 4) for d in res["max_drac"]],
        final_lanes=[int(l) for l in hl[-1]],
        final_x=[round(float(x_i), 2) for x_i in hx[-1]],
        final_v=[round(float(v_i), 2) for v_i in hv[-1]],
        ping_pong_count=len(ping_pong),
        contact_frames=int(res["contact_frames"]),
        safety=res["safety"],
    )

    if verbose:
        print("=== smoke_multilane: 2-lane 3-vehicle single lane-change ===")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print("\n--- Transition trace (every 0.5 s) ---")
        step_stride = max(1, int(round(0.5 / dt)))
        for k in range(k_start, min(k_end + step_stride, len(hx)), step_stride):
            intr = H3.lateral_intrusion(hy[k, 1], 1, 0) if hlc[k, 1] else (
                H3.VEH_WIDTH if hl[k, 1] == 0 else 0.0
            )
            print(
                f"t={k*dt:5.2f}s | veh1: x={hx[k,1]:6.2f} y={hy[k,1]:5.2f} "
                f"v={hv[k,1]:5.2f} a={ha[k,1]:+6.3f} lane={hl[k,1]} lc={int(hlc[k,1])} "
                f"intr={intr:4.2f}m drac={drac[k,1]:5.3f} | "
                f"veh2: x={hx[k,2]:6.2f} ldr={hldr[k,2]:2d} drac={drac[k,2]:5.3f}"
            )
        print("SMOKE PASSED")
    return res, summary


if __name__ == "__main__":
    run_smoke(verbose=True)
