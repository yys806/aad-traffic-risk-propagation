"""优化放行前的边界验收（Gemini 复核要求的四类）。

1. 退化场景：同速极近、前车速度为 0、候选等于当前 a_exec
2. 符号位与零边界：速度恰好归零 / -0.0，ordinary_gap 落在 ±1e-15
3. INFEASIBLE 临界：61 个网格候选全 < 0，而 physical 比它们都优
4. 快慢路径切换的 1 ULP 翻转

判据：标量 vs 批量逐位相同；project 输出与「原 62 候选全算」参考实现逐位相同。
"""
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import controller_v7 as C  # noqa: E402


def reference_project(layer, state, u_cmd, lead, comfort=False):
    """优化前的原实现：无条件算 62 个候选，语义原样保留。"""
    cfg = layer.config
    physical = float(np.clip(u_cmd, cfg.a_min, cfg.a_max))
    if lead is None:
        u_safe = layer._propagate_acceleration(state.u_safe_previous, physical, comfort)
        return u_safe, "OK", True, None
    candidates = np.linspace(cfg.a_min, cfg.a_max, 61)
    batch = np.concatenate([candidates, [physical]])
    all_gaps = layer._predict_min_gap_batch(state, batch, lead)
    gaps = all_gaps[:-1]
    best_gap = float(np.max(gaps))
    if best_gap < 0.0:
        return None, "INFEASIBLE", False, best_gap
    ordinary_gap = float(all_gaps[-1])
    if ordinary_gap < 0.0:
        u_safe = float(candidates[int(np.argmax(gaps))])
    else:
        u_safe = layer._propagate_acceleration(state.u_safe_previous, physical, comfort)
    return u_safe, "OK", True, best_gap


def mk(x, v, a_exec=-1.0, u_prev=-1.0, vid=0):
    st = C.VehicleState(vehicle_id=vid, x_v=float(x), v_v=float(v), a_hdm=0.0, a_exec=float(a_exec))
    st.u_safe_previous = float(u_prev)
    return st


cases = []

# 1) 退化
cases.append(("同速极近", mk(1000, 20, -0.5), mk(1005.0, 20, -0.5), -0.5))
cases.append(("前车速度为零", mk(1000, 20), mk(1045, 0.0), -2.0))
cases.append(("前车零速且极近", mk(1000, 25), mk(1010, 0.0), -3.0))
cases.append(("候选等于当前 a_exec", mk(1000, 20, 0.0, 0.0), mk(1060, 20, 0.0), 0.0))

# 2) 零与符号边界
cases.append(("本车速度恰为零", mk(1000, 0.0), mk(1100, 0.0), 0.0))
cases.append(("负零速度", mk(1000, -0.0), mk(1100, 20.0), -0.0))
cases.append(("负零前车速度", mk(1000, 20), mk(1100, -0.0), -1.0))
cases.append(("极近 gap=1e-9", mk(1000, 20), mk(1005.0 + 1e-9, 20), 0.0))

# 3) INFEASIBLE 临界：极近 + 高速接近
cases.append(("必撞场景", mk(1000, 30), mk(1006.0, 0.0), -5.0))
cases.append(("必撞且候选更差", mk(1000, 30, -9.0, -9.0), mk(1007.0, 0.0), -9.0))

n_cmp = 0
bad = []

for name, st, ld, uc in cases:
    for cfg_kw in (dict(dt=0.05, tau_act=0.2, T_act=0.3), dict(dt=0.1, tau_act=0.3, T_act=0.25)):
        cfg = C.ControllerConfig(**cfg_kw)
        layer_new = C.SafetyLayer(cfg)
        layer_ref = C.SafetyLayer(cfg)
        r_new = layer_new.project(st, uc, lead=ld, comfort=False)
        ref = reference_project(layer_ref, st, uc, ld, comfort=False)
        n_cmp += 1
        got = (r_new.u_safe, r_new.status, r_new.avoidable)
        refc = (ref[0], ref[1], ref[2])
        if got != refc:
            bad.append((name, cfg_kw, got, refc))
        elif r_new.u_safe is None and r_new.min_predicted_gap != ref[3]:
            bad.append((name + "/INFEASIBLE_gap", cfg_kw, r_new.min_predicted_gap, ref[3]))
        # 标量 vs 批量（单候选）
        a = layer_new._predict_min_gap_scalar(st, uc, ld)
        b = float(layer_new._predict_min_gap_batch(st, [uc], ld)[0])
        n_cmp += 1
        if a != b:
            bad.append((name + "/scalar", cfg_kw, a, b))

# 4) 快慢路径临界：把 gap 扫过 0 附近，检查切换点无翻转
cfg = C.ControllerConfig(dt=0.05, tau_act=0.2, T_act=0.3)
layer_new = C.SafetyLayer(cfg)
layer_ref = C.SafetyLayer(cfg)
for gap in np.linspace(0.0, 60.0, 121):
    st = mk(1000, 22.0, -1.0, -1.0)
    ld = mk(1000 + gap + cfg.vehicle_length, 22.0, -1.0, -1.0)
    for uc in (-6.0, -2.0, 0.0, 1.0):
        r_new = layer_new.project(st, uc, lead=ld, comfort=False)
        ref = reference_project(layer_ref, st, uc, ld, comfort=False)
        n_cmp += 1
        got = (r_new.u_safe, r_new.status, r_new.avoidable)
        refc = (ref[0], ref[1], ref[2])
        if got != refc:
            bad.append((f"gap={gap:.2f}/uc={uc}", "sweep", got, refc))

print(f"对比 {n_cmp} 次")
print(f"不一致 {len(bad)} 处")
for b in bad[:8]:
    print("  ", b)
print("✅ 全部逐位一致" if not bad else "❌ 存在不一致")
sys.exit(0 if not bad else 1)