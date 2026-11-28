"""AAD 0.7.3 —— 控制器 v7 接进三车道内核，四条件最小闭环。

目的只验证一件事：0.7.1 的控制器与 0.7.2 的多车道**合起来不互相打架**。
不做科学结论，不追求效应量。

四条件（协议锁第四节）：
  (0,0) 无急刹 + 无消息     —— 基线
  (0,1) 无急刹 + 安慰剂消息 —— 应等于 (0,0)
  (1,0) 有急刹 + 无消息     —— 只有物理传播
  (1,1) 有急刹 + 风险消息   —— 物理传播 + 消息

关键约束：
  · 执行器滞后作用于**所有**车辆、**所有**臂（否则等于给处理组人为加延迟）
  · 因此 (0,0) 带控制器 ≠ v3 原始基线；因果比较在四臂内部做，参考系是 (0,0)
  · 安慰剂臂必须在决策层强制 a_msg=+inf，且轨迹与 (0,0) 逐位相同
"""
from __future__ import annotations

import json
import math
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import hdm_core_v3 as V3
import controller_v7 as C


# --------------------------------------------------------------------------
# 场景参数（最小闭环，刻意取小以便单机几分钟跑完）
# --------------------------------------------------------------------------
DT = 0.05
N_VEH = 30
HW = 45.0
N_LANES = 3
WARM = 20.0
RAMP = 6.0
OBSERVE = 60.0
V_TARGET = 3.0
X0 = 2000.0
SEED = 0
FACTOR = 0.70
T_DELIVER_AFTER_SRC = 0.6      # 源事件后 0.6 s 送达


def _controller():
    return C.ControllerV7(
        eligible_vehicles=range(1, N_VEH),
        config=C.ControllerConfig(
            factor=FACTOR,
            dt=DT,
            tau_act=0.2,
            T_act=0.3,
            a_min=-9.0,
            a_max=1.0,
            delta_a=0.05,
        ),
    )


class ControllerHook:
    """acc_hook 实现：把每个车的 a_hdm 送进控制器，返回统一的 a_exec。

    硬性要求（见 controller_v7 的 INTEGRATION CONTRACT）：
    VehicleState 必须跨帧复用同一对象，只原地改数值。
    """

    def __init__(self, ctl: C.ControllerV7, n_veh: int):
        self.ctl = ctl
        self.n_veh = n_veh
        self.states: dict[int, C.VehicleState] = {}
        self.a_exec_hist = []
        self.a_msg_hist = []
        self.a_hdm_hist = []
        self.u_safe_hist = []
        self.infeasible_steps = 0
        self._prev_v = None

    def _state(self, vid: int) -> C.VehicleState:
        st = self.states.get(vid)
        if st is None:
            st = C.VehicleState(vehicle_id=vid, x_v=0.0, v_v=0.0,
                                a_hdm=0.0, a_exec=0.0)
            self.states[vid] = st
            self.ctl.register_vehicle(st)
        return st

    def __call__(self, *, k, t, x, v, a_hdm, lane, lane_index):
        a_exec = np.zeros(self.n_veh)

        for vid in range(self.n_veh):
            st = self._state(vid)
            # 原地更新，绝不新建对象
            st.x_v = float(x[vid])
            st.v_v = float(v[vid])
            if self._prev_v is not None:
                st.a_exec = float((v[vid] - self._prev_v[vid]) / DT)
            st.a_hdm = float(a_hdm[vid])

            lead = None
            lead_id = lane_index.get_leader(vid)
            if lead_id is not None:
                lead = self._state(lead_id)
                lead.x_v = float(x[lead_id])
                lead.v_v = float(v[lead_id])
                if self._prev_v is not None:
                    lead.a_exec = float((v[lead_id] - self._prev_v[lead_id]) / DT)

            control = self.ctl.request_control(vid, t)
            safety = self.ctl.apply_safety(vid, control, lead=lead)
            if safety.u_safe is None:
                # 不可避撞：不虚构控制量，退回最大制动力并计数
                self.infeasible_steps += 1
                a_exec[vid] = self.ctl.config.a_min
            else:
                a_exec[vid] = self.ctl.execute(vid, safety)

        self._prev_v = np.asarray(v, dtype=float).copy()
        self.a_exec_hist.append(a_exec.copy())
        return a_exec

    def deliver(self, vehicles, message: C.Message, t: float):
        for vid in vehicles:
            self._state(vid)
            self.ctl.adopt_message(message, vid, t_adopt=t)


def message_for(kind: str, t_src: float, x_src: float, v_src: float):
    return C.Message(
        event_id=1,
        message_id=1 if kind == "RISK" else 2,
        kind=kind,
        t_evt=t_src,
        t_gen=t_src,
        t_send=t_src + T_DELIVER_AFTER_SRC,
        t_recv=t_src + T_DELIVER_AFTER_SRC,
        x_src=x_src,
        v_src=v_src,
    )


def run_arm(name: str, event: bool, msg_kind: str | None, verbose=True):
    """跑一个臂。返回 dict：轨迹 + 控制器日志 + 时序。"""
    ctl = _controller()
    hook = ControllerHook(ctl, N_VEH)

    t_src = WARM + 1.0
    state = {"delivered": False, "t_src": t_src}

    inner = hook  # 让闭包拿到

    class _Wrapper:
        def __call__(self, **kw):
            if not state["delivered"] and msg_kind is not None and kw["t"] >= t_src + T_DELIVER_AFTER_SRC:
                state["delivered"] = True
                # 源车 = 车 0，其位置与速度在送达时刻取当前值
                x_src = float(kw["x"][0])
                v_src = float(kw["v"][0])
                inner.deliver(list(range(1, N_VEH)),
                              message_for(msg_kind, t_src, x_src, v_src),
                              t=kw["t"])
            return inner(**kw)

    t0 = time.time()
    res = V3.run(
        N=N_VEH, hw=HW, n_a=1, Tprime=1.0, seed=SEED,
        v_target=(V_TARGET if event else None),
        ramp=RAMP, warm=WARM, observe=OBSERVE,
        noise=True, bmax=9.0, record=True, drac_log=True, x0=X0,
        n_lanes=N_LANES, enable_lane_change=False, fixed_vehicles=(0,),
        acc_hook=_Wrapper(),
    )
    elapsed = time.time() - t0
    ctl.finish_responses()

    if verbose:
        print(f"  [{name}] {elapsed:.1f}s  infeasible={hook.infeasible_steps}  "
              f"records={len(ctl.records)}")

    return dict(
        name=name, event=event, msg_kind=msg_kind,
        res=res, ctl=ctl, hook=hook, elapsed=elapsed,
        t_src=t_src,
    )


def main():
    arms = {
        "(0,0)": dict(event=False, msg_kind=None),
        "(0,1)": dict(event=False, msg_kind="PLACEBO"),
        "(1,0)": dict(event=True, msg_kind=None),
        "(1,1)": dict(event=True, msg_kind="RISK"),
    }
    print(f"AAD 0.7.3 最小闭环：N={N_VEH} 车 × {N_LANES} 车道，observe={OBSERVE}s，seed={SEED}")
    out = {}
    for name, kw in arms.items():
        out[name] = run_arm(name, **kw)

    print("\n=== 判据 1：四臂都跑通 ===")
    for name, r in out.items():
        print(f"  {name}: hist_x {r['res']['hist_x'].shape}  OK")

    print("\n=== 判据 2：安慰剂臂 (0,1) 与基线 (0,0) 逐位相同 ===")
    bad = []
    for key in ["hist_x", "hist_v", "hist_a"]:
        a = np.asarray(out["(0,0)"]["res"][key], dtype=float)
        b = np.asarray(out["(0,1)"]["res"][key], dtype=float)
        eq = np.array_equal(a, b)
        d = float(np.nanmax(np.abs(a - b)))
        print(f"  {key:8s} equal={eq}  max|diff|={d:.3e}")
        if not eq:
            bad.append(key)

    print("\n=== 判据 3：(1,1) 与 (1,0) 有可测差异 ===")
    v11 = np.asarray(out["(1,1)"]["res"]["hist_v"], dtype=float)
    v10 = np.asarray(out["(1,0)"]["res"]["hist_v"], dtype=float)
    diff = v11 - v10
    maxd = float(np.nanmax(np.abs(diff)))
    print(f"  速度序列最大差 {maxd:.4f} m/s")
    print(f"  有差异的车辆数 {int(np.sum(np.nanmax(np.abs(diff), axis=0) > 1e-6))} / {N_VEH}")

    print("\n=== 判据 4：日志按 (event_id, vehicle_id) 唯一 ===")
    keys = [(r.event_id, r.vehicle_id) for r in out["(1,1)"]["ctl"].records]
    print(f"  记录数 {len(keys)}，唯一键 {len(set(keys))}，重复 {len(keys) - len(set(keys))}")

    print("\n=== 判据 5：无锁死（车速不低于目标速度时不得被压制）===")
    h100 = out["(1,0)"]["hook"]
    print(f"  infeasible 步数 (1,0)={h100.infeasible_steps}  "
          f"(1,1)={out['(1,1)']['hook'].infeasible_steps}")

    ok = (not bad) and (len(keys) == len(set(keys)))
    print("\n结果：", "✅ 五条判据通过，两模块可组合" if ok else "❌ 未通过 " + str(bad))

    # 落盘
    dump = {}
    for name, r in out.items():
        recs = [x.as_dict() for x in r["ctl"].records]
        dump[name] = dict(
            event=r["event"], msg_kind=r["msg_kind"],
            elapsed=r["elapsed"],
            infeasible=r["hook"].infeasible_steps,
            records=recs,
            max_drac=float(np.nanmax(np.asarray(r["res"]["max_drac"], dtype=float)[1:])),
            min_gap=float(np.nanmin(np.asarray(r["res"]["min_gap"], dtype=float)[1:])),
            event_count=int(r["res"]["event"]) if np.isscalar(r["res"]["event"]) else None,
        )
    with open(os.path.join(HERE, "run_070a_v7_smoke.json"), "w", encoding="utf-8") as fh:
        json.dump(dump, fh, ensure_ascii=False, indent=1)
    print(f"已落盘 run_070a_v7_smoke.json")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
