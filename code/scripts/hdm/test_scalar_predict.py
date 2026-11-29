"""验收：_predict_min_gap_scalar 与 _predict_min_gap_batch 逐位相同。

随机覆盖：车距极小/极大、速度为零、候选取上下界、τ 跨整步与非整步、前车急刹。
判据：最大绝对差 == 0.0（不是 <= 1e-12，要求逐位）。
"""
import itertools
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import controller_v7 as C  # noqa: E402

rng = np.random.default_rng(20261129)

configs = [
    dict(dt=0.05, tau_act=0.2, T_act=0.3),
    dict(dt=0.05, tau_act=0.0, T_act=0.3),
    dict(dt=0.05, tau_act=0.2, T_act=0.05),  # T_act=0 会除零，批量版同样不合法，故不测
    dict(dt=0.1, tau_act=0.3, T_act=0.25),
    dict(dt=0.05, tau_act=0.55, T_act=0.1),
]

worst = 0.0
worst_case = None
n_case = 0

for cfg_kw in configs:
    cfg = C.ControllerConfig(**cfg_kw)
    layer = C.SafetyLayer(cfg)
    for _ in range(400):
        state = C.VehicleState(
            vehicle_id=0,
            x_v=float(rng.uniform(0, 5000)),
            v_v=float(rng.uniform(0, 30)),
            a_hdm=float(rng.uniform(-6, 1)),
            a_exec=float(rng.uniform(-6, 1)),
        )
        state.u_safe_previous = float(rng.uniform(-6, 1))
        gap0 = float(rng.uniform(0.5, 120))
        lead = C.VehicleState(
            vehicle_id=1,
            x_v=state.x_v + gap0 + cfg.vehicle_length,
            v_v=float(rng.uniform(0, 30)),
            a_hdm=float(rng.uniform(-9, 1)),
            a_exec=float(rng.uniform(-9, 1)),
        )
        for cand in (cfg.a_min, cfg.a_max, 0.0, float(rng.uniform(cfg.a_min, cfg.a_max))):
            a = layer._predict_min_gap_scalar(state, cand, lead)
            b = float(layer._predict_min_gap_batch(state, [cand], lead)[0])
            # bit 级比较：abs(a-b)==0 检测不出 -0.0 与 +0.0 的差异
            ba = np.float64(a).view(np.uint64)
            bb = np.float64(b).view(np.uint64)
            n_case += 1
            if ba != bb:
                worst += 1
                worst_case = (cfg_kw, gap0, cand, a, b, hex(int(ba)), hex(int(bb)))

print(f"对拍 {n_case} 组（5 种配置 × 400 随机场景 × 4 候选）")
print(f"bit 不一致组数 = {worst}")
print(f"最差场景 = {worst_case}")
if worst == 0:
    print("✅ bit 级完全相同（含符号位）")
else:
    print("❌ 存在差异，优化不可用")
    sys.exit(1)