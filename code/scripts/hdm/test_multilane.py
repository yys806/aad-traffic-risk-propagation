"""AAD 0.7 多车道与 MOBIL 换道单元测试（覆盖 TASK.md 全部 12 条单测）

12 条清单（与 TASK.md 逐条对应）：
 1. test_lane_index_rebuild         — 换道后前车查询立即正确
 2. test_leader_lookup_same_lane    — 前车只从同车道找
 3. test_no_lane_change_zeroside    — enable_lane_change=False 时与单车道基线逐位相同
 4. test_mobil_incentive            — 构造有收益的换道，断言执行
 5. test_mobil_safety_veto          — 构造会造成新后车急刹的换道，断言拒绝
 6. test_cooldown                   — 冷却期内不再换道
 7. test_transition_no_nesting      — 过渡期内不发起新换道
 8. test_risk_max_of_two_lanes      — 换道车风险取两车道最大值（不是 NOT_APPLICABLE）
 9. test_target_follower_switch     — 侵入 >= 0.5 m 时目标车道后车的前车切换正确
10. test_no_segment_split           — 前车 ID 切换不把连续风险帧拆段
11. test_zone_membership_ignores_lane — 目标区归属只看纵向位置
12. test_no_collision               — 全场景最小净距 >= 0
"""
import sys
from pathlib import Path
import numpy as np
import pytest

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import hdm_core_v2 as H2
import hdm_core_v3 as H3
from hdm_msg import Message, MsgState, count_episodes
from mobil import (
    MobilParams,
    decide_vehicle_lane_change,
    evaluate_candidate_lane,
)


# ---------------------------------------------------------------------------
# 1. test_lane_index_rebuild — 换道后前车查询立即正确
# ---------------------------------------------------------------------------
def test_lane_index_rebuild():
    x = np.array([300.0, 250.0, 200.0, 280.0, 210.0])
    lane = np.array([1, 1, 1, 0, 0])

    idx_before = H3.build_lane_index(x, lane, n_lanes=3)
    assert idx_before.get_leader(1) == 0
    assert idx_before.get_follower(1) == 2
    assert idx_before.get_leader(2) == 1
    assert idx_before.get_leaders(2, n_a=2) == [1, 0]
    assert idx_before.get_leader(4) == 3
    assert idx_before.get_follower(3) == 4

    # 车 1 从 lane 1 换至 lane 0，重建车道索引后应立即生效
    lane_after = lane.copy()
    lane_after[1] = 0
    idx_after = H3.build_lane_index(x, lane_after, n_lanes=3)

    assert idx_after.get_leader(1) == 3
    assert idx_after.get_follower(1) == 4
    assert idx_after.get_leader(4) == 1
    assert idx_after.get_leaders(4, n_a=2) == [1, 3]
    assert idx_after.get_follower(3) == 1
    # 原车道后车（车 2）的前车立即切回原前车（车 0）
    assert idx_after.get_leader(2) == 0
    assert idx_after.get_follower(0) == 2


# ---------------------------------------------------------------------------
# 2. test_leader_lookup_same_lane — 前车只从同车道找
# ---------------------------------------------------------------------------
def test_leader_lookup_same_lane():
    # 故意让车号顺序与纵向位置交错，且相邻车号分布在不同车道
    x = np.array([500.0, 450.0, 420.0, 400.0, 350.0, 470.0])
    lane = np.array([0, 2, 1, 0, 1, 1])

    idx = H3.build_lane_index(x, lane, n_lanes=3)

    # lane 0: [0(500), 3(400)] — 尽管车 2(420) 在纵向更近，但不在 lane 0
    assert idx.get_leader(3) == 0
    assert idx.get_leader(0) is None

    # lane 1: [5(470), 2(420), 4(350)] — 车 5 索引大于车 2，仍应被识别为车 2 的前车
    assert idx.get_leader(4) == 2
    assert idx.get_leaders(4, n_a=2) == [2, 5]
    assert idx.get_leader(2) == 5
    assert idx.get_leader(5) is None

    # lane 2: [1(450)] — 同车道无前车，尽管 lane 0/1 有车在更前方
    assert idx.get_leader(1) is None
    assert idx.get_leaders(1, n_a=3) == []


# ---------------------------------------------------------------------------
# 3. test_no_lane_change_zeroside — enable_lane_change=False 时与单车道基线逐位相同
# ---------------------------------------------------------------------------
def test_no_lane_change_zeroside():
    # 场景 A：对齐 run_060A_spatial.py A0 单车道基线参数（N=100, Tprime=1.0, x0=5000）
    common_a = dict(
        N=100,
        hw=45.0,
        n_a=1,
        Tprime=1.0,
        seed=0,
        v_target=3.0,
        ramp=6.0,
        warm=40.0,
        observe=100.0,
        noise=True,
        bmax=9.0,
        record=True,
        drac_log=True,
        x0=5000.0,
    )
    r2_a = H2.run(**common_a)
    r3_a = H3.run(**common_a, n_lanes=3, enable_lane_change=False)

    for key in ("hist_x", "hist_v", "hist_a", "drac", "max_drac", "min_gap", "event"):
        assert np.array_equal(r2_a[key], r3_a[key]), f"A0 场景 {key} 非逐位相同"
    assert np.array_equal(r2_a["arrival"], r3_a["arrival"], equal_nan=True)
    assert r2_a["contact_frames"] == r3_a["contact_frames"]
    assert r2_a["v_eq"] == r3_a["v_eq"]
    assert r2_a["s_eq"] == r3_a["s_eq"]
    assert r2_a["preclip_min"] == r3_a["preclip_min"]
    assert r2_a["preclip_steps"] == r3_a["preclip_steps"]
    assert r2_a["preclip_max_cars"] == r3_a["preclip_max_cars"]
    assert r2_a["safety"] == r3_a["safety"]
    assert r3_a["lc_events"] == []
    assert r3_a["pet_events"] == []
    assert np.all(r3_a["hist_lane"] == 1)

    # 对齐 run_060A_spatial.py 空间窗切段统计口径
    dt = r3_a["dt"]
    k_src = int(np.where(r2_a["hist_v"][:, 0] < r2_a["v_eq"] - 0.5)[0][0])
    cars_all = list(range(1, 100))
    segs_v2 = []
    for i in cars_all:
        for a, b, dd in count_episodes(r2_a["drac"][k_src:, i], dt, th=H2.DRAC_THRESHOLD, merge_gap_s=0.30):
            k = a + k_src
            x_s = float(r2_a["hist_x"][min(k + 1, len(r2_a["hist_x"]) - 1), i])
            segs_v2.append((int(k), int(b + k_src), float(dd), x_s, int(i)))
    az_v3 = H3.analyze_zone(r3_a, k_src=k_src, lo=H3.ZONE_LO, hi=H3.ZONE_HI, cars=cars_all)
    assert az_v3["total_all"] == len(segs_v2)
    assert az_v3["in_zone"] == sum(1 for s in segs_v2 if H3.ZONE_LO <= s[3] <= H3.ZONE_HI)
    assert az_v3["overflow_up"] == sum(1 for s in segs_v2 if s[3] > H3.ZONE_HI)
    assert az_v3["overflow_down"] == sum(1 for s in segs_v2 if s[3] < H3.ZONE_LO)

    # 场景 B：带 MsgState + 多前车前瞻 n_a=2 + Markkula bmax 随机抽样，确认 RNG 消费顺序完全零污染
    t_src = k_src * dt
    x_src = float(r2_a["hist_x"][k_src, 0])
    v_src = float(r2_a["hist_v"][k_src, 0])
    receivers = [10, 15, 20, 25]
    msg2 = Message(event_id=7, t_src=t_src, x_src=x_src, v_src=v_src, receivers=receivers, t_deliver=t_src + 0.6)
    ms2 = MsgState(receivers=receivers, t_deliver=t_src + 0.6, N=30, message=msg2)
    msg3 = Message(event_id=7, t_src=t_src, x_src=x_src, v_src=v_src, receivers=receivers, t_deliver=t_src + 0.6)
    ms3 = MsgState(receivers=receivers, t_deliver=t_src + 0.6, N=30, message=msg3)

    common_b = dict(
        N=30,
        hw=45.0,
        n_a=2,
        Tprime=0.65,
        seed=7,
        v_target=3.0,
        ramp=6.0,
        warm=40.0,
        observe=50.0,
        noise=True,
        bmax="markkula",
        record=True,
        drac_log=True,
        x0=5000.0,
    )
    r2_b = H2.run(**common_b, msg_state=ms2)
    r3_b = H3.run(**common_b, msg_state=ms3, n_lanes=3, enable_lane_change=False)

    for key in ("hist_x", "hist_v", "hist_a", "drac", "max_drac", "min_gap", "event"):
        assert np.array_equal(r2_b[key], r3_b[key]), f"MsgState+na=2 场景 {key} 非逐位相同"
    assert np.array_equal(r2_b["arrival"], r3_b["arrival"], equal_nan=True)
    assert r2_b["safety"] == r3_b["safety"]


# ---------------------------------------------------------------------------
# 4. test_mobil_incentive — 构造有收益的换道，断言执行
# ---------------------------------------------------------------------------
def test_mobil_incentive():
    params = MobilParams()
    # 车 1 在 lane 1 被慢车 0 阻挡，lane 0 前方畅通
    x = np.array([125.0, 100.0])
    v = np.array([8.0, 24.0])
    lane = np.array([1, 1])
    idx = H3.build_lane_index(x, lane, n_lanes=2)

    dec = evaluate_candidate_lane(
        veh_id=1, from_lane=1, to_lane=0, x=x, v=v, lane_index=idx, params=params
    )
    assert dec.approved is True
    assert dec.reason == "approved"
    assert dec.gain_self > params.a_th
    assert dec.incentive >= params.a_th

    # 闭环仿真确认实际执行换道并完成横向过渡
    res = H3.run(
        N=2,
        Tprime=0.65,
        seed=0,
        v_target=8.0,
        ramp=0.05,
        warm=0.0,
        observe=10.0,
        noise=False,
        record=True,
        n_lanes=2,
        init_lane=[1, 1],
        x_init=[150.0, 100.0],
        v_init=[8.0, 24.0],
        enable_lane_change=True,
        mobil_params=params,
        fixed_vehicles=(0,),
    )
    assert len(res["lc_events"]) == 1
    ev = res["lc_events"][0]
    assert ev["veh_id"] == 1
    assert ev["from_lane"] == 1 and ev["to_lane"] == 0
    assert ev["t_end"] == pytest.approx(ev["t_start"] + params.T_lc)
    assert int(res["hist_lane"][-1, 1]) == 0


# ---------------------------------------------------------------------------
# 5. test_mobil_safety_veto — 构造会造成新后车急刹的换道，断言拒绝
# ---------------------------------------------------------------------------
def test_mobil_safety_veto():
    params = MobilParams()
    # 车 1 在 lane 1 被慢车 0 阻挡（有强激励），但 lane 0 后方有高速逼近的新后车 2
    x = np.array([120.0, 100.0, 88.0])
    v = np.array([8.0, 15.0, 30.0])
    lane = np.array([1, 1, 0])
    idx = H3.build_lane_index(x, lane, n_lanes=2)

    dec = evaluate_candidate_lane(
        veh_id=1, from_lane=1, to_lane=0, x=x, v=v, lane_index=idx, params=params
    )
    assert dec.gain_self > params.a_th  # 激励充足，拒绝纯粹来自安全否决
    assert dec.a_new_follower < -params.b_safe
    assert dec.approved is False
    assert dec.reason == "safety_veto"

    lc_active = np.zeros(3, dtype=bool)
    cooldown_until = np.full(3, -np.inf)
    chosen = decide_vehicle_lane_change(
        veh_id=1, t=0.0, x=x, v=v, lane=lane, n_lanes=2,
        lane_index=idx, lc_active=lc_active, cooldown_until=cooldown_until, params=params,
    )
    assert chosen is None


# ---------------------------------------------------------------------------
# 6. test_cooldown — 冷却期内不再换道
# ---------------------------------------------------------------------------
def test_cooldown():
    params = MobilParams()
    # (a) 决策层单元验证：冷却期内强制返回 None，到期后立即可换
    x = np.array([125.0, 100.0])
    v = np.array([8.0, 24.0])
    lane = np.array([1, 1])
    idx = H3.build_lane_index(x, lane, n_lanes=2)
    lc_active = np.zeros(2, dtype=bool)
    cooldown_until = np.array([-np.inf, 15.0])

    assert decide_vehicle_lane_change(
        1, 10.0, x, v, lane, 2, idx, lc_active, cooldown_until, params=params
    ) is None
    assert decide_vehicle_lane_change(
        1, 14.95, x, v, lane, 2, idx, lc_active, cooldown_until, params=params
    ) is None
    dec_ready = decide_vehicle_lane_change(
        1, 15.0, x, v, lane, 2, idx, lc_active, cooldown_until, params=params
    )
    assert dec_ready is not None and dec_ready.approved is True

    # (b) 闭环 3 车道验证：车 0 先从 lane 0 -> lane 1，遇 lane 1 慢车 2 后再换至 lane 2
    #     路线 0 -> 1 -> 2 不是乒乓换道，纯粹检验 5.0 s 冷却期约束
    res = H3.run(
        N=3,
        Tprime=0.65,
        seed=0,
        warm=0.0,
        observe=20.0,
        noise=False,
        record=True,
        n_lanes=3,
        init_lane=[0, 0, 1],
        x_init=[100.0, 130.0, 225.0],
        v_init=[24.0, 10.0, 10.0],
        enable_lane_change=True,
        mobil_params=params,
        fixed_vehicles=(1, 2),
    )
    ego_evs = [ev for ev in res["lc_events"] if ev["veh_id"] == 0]
    assert len(ego_evs) >= 2, f"期望车 0 连续完成 0->1 与 1->2 两次换道，实际 {ego_evs}"
    assert ego_evs[0]["from_lane"] == 0 and ego_evs[0]["to_lane"] == 1
    assert ego_evs[1]["from_lane"] == 1 and ego_evs[1]["to_lane"] == 2
    gap_after_end = ego_evs[1]["t_start"] - ego_evs[0]["t_end"]
    assert gap_after_end >= params.cooldown - 1e-9, (
        f"冷却期违规：首次结束 {ego_evs[0]['t_end']}，二次开始 {ego_evs[1]['t_start']}，"
        f"间隔 {gap_after_end} < {params.cooldown}"
    )


# ---------------------------------------------------------------------------
# 7. test_transition_no_nesting — 过渡期内不发起新换道
# ---------------------------------------------------------------------------
def test_transition_no_nesting():
    params = MobilParams()
    # (a) 决策层单元验证：lc_active=True 时一律拒绝新换道
    x = np.array([125.0, 100.0])
    v = np.array([8.0, 24.0])
    lane = np.array([1, 1])
    idx = H3.build_lane_index(x, lane, n_lanes=3)
    lc_active = np.array([False, True])
    cooldown_until = np.full(2, -np.inf)
    assert decide_vehicle_lane_change(
        1, 0.0, x, v, lane, 3, idx, lc_active, cooldown_until, params=params
    ) is None

    # (b) 闭环验证：0->1 过渡期间 lane 1 前方即有慢车 2，lane 2 空旷；确认不嵌套/不中断
    res = H3.run(
        N=3,
        Tprime=0.65,
        seed=0,
        warm=0.0,
        observe=15.0,
        noise=False,
        record=True,
        n_lanes=3,
        init_lane=[0, 0, 1],
        x_init=[100.0, 130.0, 170.0],
        v_init=[24.0, 10.0, 10.0],
        enable_lane_change=True,
        mobil_params=params,
        fixed_vehicles=(1, 2),
    )
    ego_evs = [ev for ev in res["lc_events"] if ev["veh_id"] == 0]
    assert len(ego_evs) >= 1
    ev0 = ego_evs[0]
    assert ev0["from_lane"] == 0 and ev0["to_lane"] == 1
    assert ev0["t_end"] == pytest.approx(ev0["t_start"] + params.T_lc)

    # 任意相邻两次换道不得重叠
    for prev_ev, next_ev in zip(ego_evs[:-1], ego_evs[1:]):
        assert next_ev["t_start"] >= prev_ev["t_end"] - 1e-12

    # 横向位置在首次过渡期内严格线性从 lane 0 中心走到 lane 1 中心，纵向加速度全程有限
    dt = res["dt"]
    k0 = int(round(ev0["t_start"] / dt))
    k1 = int(round(ev0["t_end"] / dt))
    y0 = H3.lane_center_y(0)
    y1 = H3.lane_center_y(1)
    for k in range(k0, k1 + 1):
        frac = (k - k0) * dt / params.T_lc
        assert res["hist_y"][k, 0] == pytest.approx(y0 + frac * (y1 - y0), abs=1e-9)
    assert np.all(np.isfinite(res["hist_a"][k0 : k1 + 1, 0]))


# ---------------------------------------------------------------------------
# 8. test_risk_max_of_two_lanes — 换道车风险取两车道最大值（不是 NOT_APPLICABLE）
# ---------------------------------------------------------------------------
def test_risk_max_of_two_lanes():
    # 车 1 正在从 lane 1 向 lane 0 换道；车 0 在 lane 1 前方，车 2 在 lane 0 前方
    lane = np.array([1, 1, 0])
    lc_active = np.array([False, True, False])
    lc_from = np.array([-1, 1, -1])
    lc_to = np.array([-1, 0, -1])

    # 子情形 1：原车道风险更高
    x1 = np.array([120.0, 100.0, 145.0])  # gap_orig=15, gap_tgt=40
    v1 = np.array([10.0, 22.0, 16.0])     # dv_orig=12, dv_tgt=6
    idx1 = H3.build_lane_index(x1, lane, n_lanes=2)
    dr1, ttc1, gap1, ldr1 = H3.compute_frame_risk_multilane(
        x1, v1, idx1, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to, fixed_vehicles=()
    )
    dr_orig_1 = 12.0 ** 2 / (2.0 * 15.0)
    dr_tgt_1 = 6.0 ** 2 / (2.0 * 40.0)
    assert np.isfinite(dr1[1])
    assert dr1[1] == pytest.approx(max(dr_orig_1, dr_tgt_1))
    assert ldr1[1] == 0
    assert gap1[1] == pytest.approx(15.0)
    assert ttc1[1] == pytest.approx(15.0 / 12.0)

    # 子情形 2：目标车道风险更高
    x2 = np.array([150.0, 100.0, 117.0])  # gap_orig=45, gap_tgt=12
    v2 = np.array([18.0, 24.0, 10.0])     # dv_orig=6, dv_tgt=14
    idx2 = H3.build_lane_index(x2, lane, n_lanes=2)
    dr2, ttc2, gap2, ldr2 = H3.compute_frame_risk_multilane(
        x2, v2, idx2, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to, fixed_vehicles=()
    )
    dr_orig_2 = 6.0 ** 2 / (2.0 * 45.0)
    dr_tgt_2 = 14.0 ** 2 / (2.0 * 12.0)
    assert np.isfinite(dr2[1])
    assert dr2[1] == pytest.approx(max(dr_orig_2, dr_tgt_2))
    assert ldr2[1] == 2
    assert gap2[1] == pytest.approx(12.0)
    assert ttc2[1] == pytest.approx(12.0 / 14.0)

    # 验证 MetricsMultiLane 在换道过渡期同样记录最大 DRAC 而非跳过
    M = H3.MetricsMultiLane(N=3, v_eq=22.0, dt=0.05)
    M.update(0, x2, v2, steps_warm=0, lane_index=idx2, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to, fixed_vehicles=())
    assert M.max_drac[1] == pytest.approx(dr_tgt_2)
    assert M.min_gap[1] == pytest.approx(12.0)


# ---------------------------------------------------------------------------
# 9. test_target_follower_switch — 侵入 >= 0.5 m 时目标车道后车的前车切换正确
# ---------------------------------------------------------------------------
def test_target_follower_switch():
    # lane 0: 远前车 0 (x=300, v=25) + 目标车道后车 2 (x=100, v=25)
    # lane 1: 换道车 1 (x=125, v=15) 正在 1 -> 0 换道
    x = np.array([300.0, 125.0, 100.0])
    v = np.array([25.0, 15.0, 25.0])
    lane = np.array([0, 1, 0])
    lc_active = np.array([False, True, False])
    lc_from = np.array([-1, 1, -1])
    lc_to = np.array([-1, 0, -1])

    # 几何关系：lane 1 中心 5.25，边界 3.5，半车宽 0.9 -> intrusion = 4.4 - y
    # (a) y=4.00 -> intrusion=0.40 m < 0.50 m -> 后车 2 前车仍为 0
    y_below = np.array([H3.lane_center_y(0), 4.00, H3.lane_center_y(0)])
    assert H3.lateral_intrusion(y_below[1], 1, 0) == pytest.approx(0.40)
    ext_below = H3._collect_intrusion_extras(y_below, lc_active, lc_from, lc_to, 2, H3.LANE_WIDTH, H3.VEH_WIDTH)
    idx_below = H3.build_lane_index(x, lane, n_lanes=2, effective_extra=ext_below)
    dr_b, _, _, ldr_b = H3.compute_frame_risk_multilane(
        x, v, idx_below, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to, fixed_vehicles=()
    )
    assert idx_below.get_leader(2) == 0
    assert ldr_b[2] == 0
    assert dr_b[2] == 0.0

    # (b) y=3.91 -> intrusion=0.49 m < 0.50 m -> 仍未切换
    y_just_below = np.array([H3.lane_center_y(0), 3.91, H3.lane_center_y(0)])
    assert H3.lateral_intrusion(y_just_below[1], 1, 0) == pytest.approx(0.49)
    ext_jb = H3._collect_intrusion_extras(y_just_below, lc_active, lc_from, lc_to, 2, H3.LANE_WIDTH, H3.VEH_WIDTH)
    idx_jb = H3.build_lane_index(x, lane, n_lanes=2, effective_extra=ext_jb)
    assert idx_jb.get_leader(2) == 0

    # (c) y=3.90 -> intrusion=0.50 m >= 0.50 m -> 立即切换为换道车 1，DRAC 按车 1 计入
    y_at = np.array([H3.lane_center_y(0), 3.90, H3.lane_center_y(0)])
    assert H3.lateral_intrusion(y_at[1], 1, 0) == pytest.approx(0.50)
    ext_at = H3._collect_intrusion_extras(y_at, lc_active, lc_from, lc_to, 2, H3.LANE_WIDTH, H3.VEH_WIDTH)
    idx_at = H3.build_lane_index(x, lane, n_lanes=2, effective_extra=ext_at)
    dr_a, ttc_a, _, ldr_a = H3.compute_frame_risk_multilane(
        x, v, idx_at, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to, fixed_vehicles=()
    )
    expected_dr = (25.0 - 15.0) ** 2 / (2.0 * (125.0 - 100.0 - H3.P.L))
    assert idx_at.get_leader(2) == 1
    assert ldr_a[2] == 1
    assert dr_a[2] == pytest.approx(expected_dr)
    assert ttc_a[2] == pytest.approx(20.0 / 10.0)


# ---------------------------------------------------------------------------
# 10. test_no_segment_split — 前车 ID 切换不把连续风险帧拆段
# ---------------------------------------------------------------------------
def test_no_segment_split():
    dt = 0.05
    # (a) extract_segments：连续 20 帧（1.0 s）超阈，第 10 帧处前车 ID 从 0 切到 1，必须合为 1 段
    T = 40
    hx = np.zeros((T, 3))
    hx[:, 2] = 4500.0 + np.arange(T) * 1.0
    drac = np.zeros((T, 3))
    drac[10:30, 2] = 4.2
    hist_leader = np.full((T, 3), -1, dtype=int)
    hist_leader[10:20, 2] = 0
    hist_leader[20:30, 2] = 1
    fake_res = dict(dt=dt, hist_x=hx, drac=drac, hist_leader=hist_leader)

    segs = H3.extract_segments(fake_res, k_src=0, cars=[2], dt=dt)
    assert len(segs) == 1, f"前车 ID 切换不应拆段，实际得到 {segs}"
    k_start, k_end, dur, x_start, car = segs[0]
    assert (k_start, k_end, car) == (10, 29, 2)
    assert dur == pytest.approx(20 * dt)

    # (b) MetricsMultiLane：连续 6 帧（3 帧前车为 0 + 3 帧前车切为 1），每段仅 0.15 s < 0.20 s，
    #     若因前车 ID 切换清零计数则不会触发事件；正确实现应合并累计 0.30 s >= 0.20 s
    M = H3.MetricsMultiLane(N=3, v_eq=22.0, dt=dt)
    lane = np.array([0, 1, 0])
    lc_active = np.array([False, True, False])
    lc_from = np.array([-1, 1, -1])
    lc_to = np.array([-1, 0, -1])
    # 车 2 对车 0 与车 1 的 DRAC 均 >= 3.4
    x = np.array([120.0, 118.0, 100.0])   # gap_to_0=15, gap_to_1=13
    v = np.array([10.0, 10.0, 22.0])      # dv=12 -> DRAC = 144/30=4.8 与 144/26=5.54

    # 前 3 帧：未达 0.5 m 侵入，前车为 0
    y_pre = np.array([1.75, 4.10, 1.75])
    idx_pre = H3.build_lane_index(
        x, lane, n_lanes=2,
        effective_extra=H3._collect_intrusion_extras(y_pre, lc_active, lc_from, lc_to, 2, H3.LANE_WIDTH, H3.VEH_WIDTH),
    )
    assert idx_pre.get_leader(2) == 0
    for k in range(3):
        M.update(k, x, v, steps_warm=0, lane_index=idx_pre, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to, fixed_vehicles=())

    # 后 3 帧：侵入 >= 0.5 m，前车切为 1
    y_post = np.array([1.75, 3.80, 1.75])
    idx_post = H3.build_lane_index(
        x, lane, n_lanes=2,
        effective_extra=H3._collect_intrusion_extras(y_post, lc_active, lc_from, lc_to, 2, H3.LANE_WIDTH, H3.VEH_WIDTH),
    )
    assert idx_post.get_leader(2) == 1
    for k in range(3, 6):
        M.update(k, x, v, steps_warm=0, lane_index=idx_post, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to, fixed_vehicles=())

    assert M.drac_max_run[2] == pytest.approx(6 * dt)
    assert bool(M.event[2]) is True


# ---------------------------------------------------------------------------
# 11. test_zone_membership_ignores_lane — 目标区归属只看纵向位置
# ---------------------------------------------------------------------------
def test_zone_membership_ignores_lane():
    dt = 0.05
    T = 50
    N = 5  # 车 0 占位，分析车 1..4
    hx = np.zeros((T, N))
    hl = np.ones((T, N), dtype=int)
    hlc = np.zeros((T, N), dtype=bool)
    drac = np.zeros((T, N))

    # 车 1：事件起始在窗内（4500 m）且在 lane 0，随后换到 lane 2 并驶出窗外（> 5879.6 m）
    hx[:, 1] = np.linspace(4400.0, 6200.0, T)
    hl[:20, 1] = 0
    hl[20:, 1] = 2
    hlc[15:25, 1] = True
    drac[5:15, 1] = 4.5  # k_start=5 -> x_start ≈ 4620 in [ZONE_LO, ZONE_HI]

    # 车 2：事件起始在窗内（5200 m）且在 lane 2
    hx[:, 2] = 5200.0
    hl[:, 2] = 2
    drac[10:18, 2] = 4.0

    # 车 3：事件起始在窗上游外（3800 m < ZONE_LO）且在中间车道 lane 1，即使后续进窗也不归窗内
    hx[:, 3] = np.linspace(3800.0, 4600.0, T)
    hl[:, 3] = 1
    drac[0:10, 3] = 4.0  # k_start=0 -> x_start ≈ 3816 < ZONE_LO

    # 车 4：事件起始在窗下游外（6000 m > ZONE_HI）且在 lane 1
    hx[:, 4] = 6000.0
    hl[:, 4] = 1
    drac[10:18, 4] = 4.0

    fake_res = dict(
        dt=dt,
        hist_x=hx,
        hist_lane=hl,
        hist_lc_active=hlc,
        drac=drac,
        lc_events=[
            dict(veh_id=1, from_lane=0, to_lane=2, t_start=15 * dt, t_end=25 * dt, x_start=float(hx[15, 1]), x_end=float(hx[25, 1])),
        ],
        pet_events=[
            dict(lc_veh=1, follower=2, target_lane=2, t_enter=18 * dt, t_follower=22 * dt, x_zone=4800.0, pet=0.20),
        ],
    )

    az = H3.analyze_zone(fake_res, k_src=0, lo=H3.ZONE_LO, hi=H3.ZONE_HI, cars=[1, 2, 3, 4])
    assert az["total_all"] == 4
    assert az["in_zone"] == 2
    assert {seg[4] for seg in az["in_zone_segments"]} == {1, 2}
    assert az["overflow_down"] == 1
    assert az["overflow_up"] == 1
    assert az["zone_lc_count"] == 1
    assert az["zone_lc_vehicles"] == 1
    assert az["zone_car_seconds"] > 0.0
    assert az["zone_risk_exposure_seconds"] > 0.0
    # M5：PET 辅助指标单列输出，不计入主结局 in_zone
    assert az["pet_auxiliary"]["count"] == 1
    assert az["pet_auxiliary"]["min"] == pytest.approx(0.20)


# ---------------------------------------------------------------------------
# 12. test_no_collision — 全场景最小净距 >= 0
# ---------------------------------------------------------------------------
def test_no_collision():
    # (a) 2 车道 3 车辆单次换道冒烟场景
    from smoke_multilane import run_smoke

    res_smoke, _ = run_smoke(verbose=False)
    assert float(np.min(res_smoke["min_gap"][1:])) >= 0.0
    assert res_smoke["contact_frames"] == 0
    assert res_smoke["safety"]["contact_warm"] == 0
    assert res_smoke["safety"]["contact_obs"] == 0
    assert res_smoke["safety"]["nonfinite"] == 0
    assert res_smoke["safety"]["teleport"] == 0

    # (b) 3 车道车队源急刹 + 换道场景（含噪声）
    res_3l = H3.run(
        N=30,
        hw=45.0,
        n_a=1,
        Tprime=1.0,
        seed=0,
        v_target=3.0,
        ramp=6.0,
        warm=40.0,
        observe=100.0,
        noise=True,
        bmax=9.0,
        record=True,
        drac_log=True,
        x0=5000.0,
        n_lanes=3,
        enable_lane_change=True,
    )
    finite_gaps = res_3l["min_gap"][1:][np.isfinite(res_3l["min_gap"][1:])]
    assert len(finite_gaps) > 0
    assert float(np.min(finite_gaps)) >= 0.0, f"最小净距为负：{float(np.min(finite_gaps))}"
    assert res_3l["contact_frames"] == 0
    assert res_3l["safety"]["contact_warm"] == 0
    assert res_3l["safety"]["contact_obs"] == 0
    assert res_3l["safety"]["nonfinite"] == 0
    assert res_3l["safety"]["teleport"] == 0
    assert H3.detect_ping_pong(res_3l["lc_events"], window_s=10.0) == []
