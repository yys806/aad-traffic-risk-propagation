"""安全层向量化等价性验证：新实现 vs 原实现逐位对拍。

原实现原样复制为 reference，不做任何改动。
"""
import math
import sys

import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import controller_v7 as C


def predict_reference(cfg, state, candidate, lead):
    """原实现逐字复制（标量、每候选重演前车轨迹）。"""
    dt = cfg.dt
    steps = max(1, int(math.ceil(cfg.prediction_horizon / dt)))
    delay_steps = max(0, int(math.ceil(cfg.tau_act / dt)))
    follower_x, follower_v, follower_a = state.x_v, state.v_v, state.a_exec
    lead_x, lead_v, lead_a = lead.x_v, lead.v_v, lead.a_exec
    min_gap = lead_x - follower_x - cfg.vehicle_length
    for index in range(steps):
        requested = follower_a if index < delay_steps else candidate
        lagged = follower_a + (requested - follower_a) * dt / cfg.T_act
        follower_a = float(np.clip(lagged, cfg.a_min, cfg.a_max))
        lead_a = float(np.clip(min(lead_a, cfg.a_min), cfg.a_min, cfg.a_max))
        next_follower_v = max(0.0, follower_v + follower_a * dt)
        next_lead_v = max(0.0, lead_v + lead_a * dt)
        follower_x += 0.5 * (follower_v + next_follower_v) * dt
        lead_x += 0.5 * (lead_v + next_lead_v) * dt
        follower_v, lead_v = next_follower_v, next_lead_v
        min_gap = min(min_gap, lead_x - follower_x - cfg.vehicle_length)
    return float(min_gap)


def main():
    rng = np.random.default_rng(20261128)
    layer = C.SafetyLayer(C.ControllerConfig())
    cfg = layer.config
    cands = np.linspace(cfg.a_min, cfg.a_max, 61)

    worst = 0.0
    worst_case = None
    n_cases = 400

    for case in range(n_cases):
        # 覆盖极端：车距从 0.1 m 到 300 m，速度 0 到 40，加速度覆盖全界
        gap = float(rng.choice([
            rng.uniform(0.1, 5.0),
            rng.uniform(5.0, 50.0),
            rng.uniform(50.0, 300.0),
        ]))
        v_v = float(rng.choice([0.0, rng.uniform(0.0, 40.0)]))
        v_l = float(rng.choice([0.0, rng.uniform(0.0, 40.0)]))
        a_v = float(rng.choice([cfg.a_min, cfg.a_max, 0.0, rng.uniform(cfg.a_min, cfg.a_max)]))
        a_l = float(rng.choice([cfg.a_min, cfg.a_max, 0.0, rng.uniform(cfg.a_min, cfg.a_max)]))
        u_prev = float(rng.uniform(cfg.a_min, cfg.a_max))

        me = C.VehicleState(vehicle_id=1, x_v=0.0, v_v=v_v, a_hdm=0.0,
                            a_exec=a_v, u_safe_previous=u_prev)
        lead = C.VehicleState(vehicle_id=2, x_v=gap + cfg.vehicle_length, v_v=v_l,
                              a_hdm=0.0, a_exec=a_l, u_safe_previous=0.0)

        new = layer._predict_min_gap_batch(me, cands, lead)
        old = np.asarray([predict_reference(cfg, me, float(c), lead) for c in cands])
        d = float(np.max(np.abs(new - old)))
        if d > worst:
            worst = d
            worst_case = (case, gap, v_v, v_l, a_v, a_l)

        # 标量包装也要一致
        mid = float(cands[30])
        d1 = abs(layer._predict_min_gap(me, mid, lead) - predict_reference(cfg, me, mid, lead))
        if d1 > worst:
            worst = d1
            worst_case = ("scalar", case)

    print(f"对拍 {n_cases} 组随机场景 × 61 候选 + 标量抽查")
    print(f"最大绝对差 = {worst:.3e}")
    print(f"最差场景 = {worst_case}")
    if worst > 1e-12:
        print("❌ 未达等价要求（>1e-12）")
        return 1
    print("✅ 等价性通过（≤1e-12）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
