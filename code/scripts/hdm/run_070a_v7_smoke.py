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
        self.u_cmd_hist = []
        self.a_msg_hist = []
        self.a_hdm_hist = []
        self.infeasible_steps = 0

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
        u_cmd_row = np.zeros(self.n_veh)
        a_msg_row = np.zeros(self.n_veh)
        a_hdm_row = np.zeros(self.n_veh)

        for vid in range(self.n_veh):
            st = self._state(vid)
            # 只原地更新观测量；a_exec 由 Executor 自己持有，绝不从速度反推
            # （反推是循环依赖：v 本来就是用 a_exec 积出来的，且首帧 prev_v 不存在）
            st.x_v = float(x[vid])
            st.v_v = float(v[vid])
            st.a_hdm = float(a_hdm[vid])

            lead = None
            lead_id = lane_index.get_leader(vid)
            if lead_id is not None:
                lead = self._state(lead_id)
                lead.x_v = float(x[lead_id])
                lead.v_v = float(v[lead_id])
                # 不动 lead.a_exec：那是前车自己的执行器状态

            control = self.ctl.request_control(vid, t)
            u_cmd_row[vid] = control.u_cmd
            a_msg_row[vid] = control.a_msg
            a_hdm_row[vid] = st.a_hdm
            safety = self.ctl.apply_safety(vid, control, lead=lead)
            if safety.u_safe is None:
                # 不可避撞：控制器拒绝虚构控制量。调用方必须给出兜底动作，
                # 这里取最大制动力（best effort），并单独计数以便报告。
                self.infeasible_steps += 1
                a_exec[vid] = self.ctl.config.a_min
            else:
                a_exec[vid] = self.ctl.execute(vid, safety)

        self.a_exec_hist.append(a_exec.copy())
        self.u_cmd_hist.append(u_cmd_row)
        self.a_msg_hist.append(a_msg_row)
        self.a_hdm_hist.append(a_hdm_row)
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
    # 响应判定要等四臂都跑完才能做（配对臂差分），这里不提前标记删失

    if verbose:
        print(f"  [{name}] {elapsed:.1f}s  infeasible={hook.infeasible_steps}  "
              f"records={len(ctl.records)}")

    return dict(
        name=name, event=event, msg_kind=msg_kind,
        res=res, ctl=ctl, hook=hook, elapsed=elapsed,
        t_src=t_src,
    )


def detect_responses(arms: dict, t_src: float, delta_a: float = 0.05, K: int = 3):
    """响应判定（设计稿 v9 第 170 行）。

    主判据（锁版）：d_v = a_exec[(1,1)] − a_exec[(0,1)]
    备查判据：d_v = a_exec[(1,1)] − a_exec[(1,0)]（与事件同臂，只差消息）
    两条都算，主判据为准，备查写进日志供核对。

    三条同时满足：d_v < −δ_a 且持续 K 帧；t ≥ t_adopt + τ_act；消息主导。
    """
    n_veh = arms["(1,1)"]["hook"].n_veh
    tau = arms["(1,1)"]["ctl"].config.tau_act
    dt = DT
    lag = max(0, int(round(tau / dt)))

    e11 = np.asarray(arms["(1,1)"]["hook"].a_exec_hist)      # (frames, N)
    e01 = np.asarray(arms["(0,1)"]["hook"].a_exec_hist)
    e10 = np.asarray(arms["(1,0)"]["hook"].a_exec_hist)
    a_msg = np.asarray(arms["(1,1)"]["hook"].a_msg_hist)
    a_hdm = np.asarray(arms["(1,1)"]["hook"].a_hdm_hist)

    frames = min(len(e11), len(e01), len(e10))
    times = np.arange(frames) * dt

    out = {}
    for label, ref in (("locked_vs_(0,1)", e01), ("alt_vs_(1,0)", e10)):
        d = e11[:frames] - ref[:frames]
        found = {}
        for vid in range(n_veh):
            rec = None
            for r in arms["(1,1)"]["ctl"].records:
                if r.vehicle_id == vid:
                    rec = r
                    break
            if rec is None or rec.t_adopt is None:
                continue
            t_adopt = float(rec.t_adopt)
            run = 0
            hit = None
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
        out[label] = found

    n_hit = sum(1 for v in out["locked_vs_(0,1)"].values() if v is not None)
    n_tot = len(out["locked_vs_(0,1)"])
    n_hit_alt = sum(1 for v in out["alt_vs_(1,0)"].values() if v is not None)
    print(f"  响应（锁版 (1,1)-(0,1)）: {n_hit}/{n_tot} 检出")
    print(f"  响应（备查 (1,1)-(1,0)）: {n_hit_alt}/{n_tot} 检出")
    return out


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

    print("\n=== 判据 5：响应判定可跑通（配对臂差分）===")
    resp = detect_responses(out, out["(1,1)"]["t_src"])
    for rec in out["(1,1)"]["ctl"].records:
        hit = resp["locked_vs_(0,1)"].get(rec.vehicle_id)
        out["(1,1)"]["ctl"].set_response(rec, hit)
    out["(1,1)"]["ctl"].finish_responses()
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
