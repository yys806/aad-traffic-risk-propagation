# 0.7.3 集成 runner 审计

审计对象：`code/scripts/hdm/run_070a_v7_smoke.py`、`code/scripts/hdm/hdm_core_v3.py`（`acc_hook` 挂载点）及其与 `code/scripts/hdm/controller_v7.py`、`code/scripts/hdm/msg_lifecycle.py` 的集成逻辑。
对照依据：`0.7-P0-协议锁-v1-20261128.md`、`0.7-设计稿-v9-锁版-20261128.md`。

---

## 致命问题（会导致结论错误，必须改）

### 1. 源车（0 号车）未从 `acc_hook` / 执行器排除，叠加 `a_obs` 回写导致 `(1,0)/(1,1)` 源车制动剖面被双重减速破坏

**位置**：
- `code/scripts/hdm/hdm_core_v3.py:581-583, 676-689`
- `code/scripts/hdm/run_070a_v7_smoke.py:97-104, 122, 124`

**代码片段**：
```python
# hdm_core_v3.py:581-583, 676-689
        if 0 in fixed_set:
            v[0] = head_profile(t, v_eq, v_target, warm, ramp)
            acc[0] = 0.0
...
        if acc_hook is not None:
            new_acc = acc_hook(
                k=k, t=t_end, x=x, v=v, a_hdm=new_acc,
                lane=lane, lane_index=lane_index,
            )
        v_new = np.maximum(v + new_acc * dt, 0.0)
        acc = new_acc
...
        x_new = x + 0.5 * (v + v_new) * dt
        v, x = v_new, x_new
```
```python
# run_070a_v7_smoke.py:97-104, 122
        for vid in range(self.n_veh):
            st = self._state(vid)
            st.x_v = float(x[vid])
            st.v_v = float(v[vid])
            if self._prev_v is not None:
                st.a_exec = float((v[vid] - self._prev_v[vid]) / DT)
            st.a_hdm = float(a_hdm[vid])
            ...
            a_exec[vid] = self.ctl.execute(vid, safety)
```

**问题机制**：
`fixed_vehicles=(0,)` 的语义是 0 号车速度由外生 `head_profile` 写死、`new_acc[0]` 恒为 `0.0`。但 `hdm_core_v3.py` 在调用 `acc_hook` 后未保护 `fixed_vehicles`，`ControllerHook` 也把 `vid=0` 纳入循环。在 `(1,0)/(1,1)` 的 6 s 线性制动期（`t ∈ [20.0, 26.0] s`）：
1. 步初 `L582` 已把 `v[0]` 降为 `head_profile(t)`，于是 `L103` 算出 `st.a_exec = (v[0] - _prev_v[0]) / DT ≈ -3.08 m/s²`，而 `st.a_hdm = 0.0`；
2. `Executor.apply`（`controller_v7.py:119`）按一阶滞后从 `-3.08` 向 `0.0` 过渡，输出 `a_exec[0] ≈ -2.57 m/s²`；
3. 回到 `hdm_core_v3.py:681,688` 后，`v_new[0] = head_profile(t) + (-2.57)*0.05 ≈ head_profile(t) - 0.128 m/s`，0 号车在同一步被**二次减速**：`hist_v[:, 0]` 在 `t=26.05 s` 跌破目标速度 `3.0 m/s` 至约 `2.872 m/s`，随后下一帧又瞬间跳回 `3.0 m/s`，且位置 `x[0]` 相对规定剖面积累滞后。

**会导致什么错误结论**：
`(1,0)` 与 `(1,1)` 的源事件实际轨迹违背协议锁 §5 冻结的“6 s 线性降至 3 m/s”曲线，1 号车经反应延迟读到带阶跃伪影的 `hist_v[:, 0]` 与偏移的 `hist_x[:, 0]`，在物理波源头系统性扭曲传播强度、DRAC 与 `(1,1)−(1,0)` 对比。

---

### 2. `INFEASIBLE` 时绕过执行器直接注入瞬时 `-9.0 m/s²`，且未按协议锁记录 `AVOIDABLE=false`

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:117-122`
- `code/scripts/hdm/controller_v7.py:359-360`

**代码片段**：
```python
# run_070a_v7_smoke.py:117-122
            if safety.u_safe is None:
                # 不可避撞：不虚构控制量，退回最大制动力并计数
                self.infeasible_steps += 1
                a_exec[vid] = self.ctl.config.a_min
            else:
                a_exec[vid] = self.ctl.execute(vid, safety)
```
```python
# controller_v7.py:359-360
        if result.u_safe is None:
            return result
```

**问题机制**：
1. 协议锁 §4 写死：“不可避撞时返回 `INFEASIBLE` 并记 `AVOIDABLE=false`，不虚构控制量”（设计稿 §2.3 还要求记录 `min_predicted_gap`）。此处注释声称“不虚构控制量”，代码却偷偷直接赋 `a_exec[vid] = -9.0`，且未向 `LifecycleRecord` 或任何逐车/逐帧日志写入 `INFEASIBLE / AVOIDABLE=false / min_predicted_gap`（仅累加一个全臂标量 `infeasible_steps`）。
2. 更严重的是，L120 **完全绕过 `self.ctl.execute(vid, safety)`（即 `Executor.apply`）**：没有 `τ_act=0.2 s` 延迟、没有 `T_act=0.3 s` 一阶滞后、没有 jerk 限制，一步把加速度瞬移到 `-9.0 m/s²`；同时 `Executor._queues[vid]` 延迟队列未出队入队（旧指令冻结并错位），且下一帧 `L103` 又把 `-9.0` 回写进 `st.a_exec`，污染后续一阶滞后状态。

**会导致什么错误结论**：
每当制动波使安全层判 `INFEASIBLE` 时，车辆获得物理上不可能的“零延迟满制动”作弊避撞能力，人为压低 `max_drac`、抬高 `min_gap`、掩盖真实追尾风险；而且因为 `(1,0)`（无预警）与 `(1,1)`（有预警）触发 `INFEASIBLE` 的次数和时机不同，该执行器旁路会不对称地扭曲 `(1,1)−(1,0)` 因果效应，甚至翻转效应量大小或符号。

---

### 3. 完全未执行配对响应判定（`ResponseDetector`），所有采纳记录被强制标为右删失

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:78-81, 125, 180`
- `code/scripts/hdm/controller_v7.py:397-400`

**代码片段**：
```python
# run_070a_v7_smoke.py:78-81, 125, 180
        self.a_exec_hist = []
        self.a_msg_hist = []
        self.a_hdm_hist = []
        self.u_safe_hist = []
...
        self.a_exec_hist.append(a_exec.copy())
...
    ctl.finish_responses()
```
```python
# controller_v7.py:397-400
    def finish_responses(self) -> None:
        for record in self.records:
            if record.t_adopt is not None and record.t_resp is None:
                mark_right_censored(record)
```

**问题机制**：
`ControllerHook` 预留了 `a_msg_hist / a_hdm_hist / u_safe_hist` 三个空列表但全程从未写入；整个 `run_070a_v7_smoke.py` 从未调用 `ctl.detect_response` / `ResponseDetector.first_response` / `ctl.set_response`，而是直接在仿真结束后调 `ctl.finish_responses()`，将 `(1,1)` 和 `(0,1)` 全部 29 条采纳记录一刀切写成 `t_resp=None, censored=True`。

**会导致什么错误结论**：
日志中 `(1,1)` 臂的消息响应率恒为 **0%（100% 右删失）**，与判据 3 报告的速度轨迹差异直接矛盾；同时因缺失 `a_msg_hist / a_hdm_hist`，事后无法按设计稿 §2.4（H4）的“消息主导条件 `a_msg < a_hdm`”补算 `t_resp`，会导致“消息被采纳却无人响应”或无法区分直接响应与跟驰溢出的错误结论。

---

### 4. `enable_lane_change=False` 架空多车道集成测试，且 `acc_hook` 缺失换道状态导致换道车安全层对目标车道前车失明

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:106-116, 176, 238`
- `code/scripts/hdm/hdm_core_v3.py:496-498, 676-680, 702`

**代码片段**：
```python
# run_070a_v7_smoke.py:171-178, 238
    res = V3.run(
        ...
        n_lanes=N_LANES, enable_lane_change=False, fixed_vehicles=(0,),
        acc_hook=_Wrapper(),
    )
...
    print("\n结果：", "✅ 五条判据通过，两模块可组合" if ok else "❌ 未通过 " + str(bad))
```
```python
# hdm_core_v3.py:676-680
        if acc_hook is not None:
            new_acc = acc_hook(
                k=k, t=t_end, x=x, v=v, a_hdm=new_acc,
                lane=lane, lane_index=lane_index,
            )
```
```python
# run_070a_v7_smoke.py:106-116
            lead = None
            lead_id = lane_index.get_leader(vid)
            if lead_id is not None:
                lead = self._state(lead_id)
                ...
            safety = self.ctl.apply_safety(vid, control, lead=lead)
```

**问题机制**：
1. 脚本顶部声称验证“0.7.1 控制器与 0.7.2 多车道合起来不互相打架”，但 L176 写死 `enable_lane_change=False` 且未传 `init_lane`，导致 30 辆车全程锁死在中间车道、零次换道，从未触及设计稿 §1 要求提前暴露的“前车 ID 阶跃”“换道轨迹分叉”等合流风险。
2. `hdm_core_v3.py:677-680` 的 `acc_hook` 接口根本没有传 `lc_active / lc_from / lc_to`。在换道 3 s 过渡期内 `lane[vid]` 仍保持原车道 `lc_from[vid]`（直到 `L702` 过渡结束才切到 `lc_to[vid]`）。`ControllerHook:107` 仅调用 `lane_index.get_leader(vid)`，只检查原车道前车，**完全忽略目标车道前车**——与 `car_accels_multilane`（`hdm_core_v3.py:283-297`）和 `compute_frame_risk_multilane`（`hdm_core_v3.py:333-356`）同时检查双车道前车的设计直接冲突。

**会导致什么错误结论**：
在从未启用换道的情况下打出“✅ 五条判据通过，两模块可组合”，造成多车道集成已验通的假象；一旦正式实验打开 `enable_lane_change=True`，换道车在并入较慢目标车道时安全监督器对目标车道前车失明，导致静默追尾或漏记 `SAFETY_OVERRIDE / INFEASIBLE`。

---

### 5. 总判据 `ok` 漏检判据 1、3、5 及日志非空性，且安慰剂在采纳层短路使决策层旁路成为死代码

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:220-238`
- `code/scripts/hdm/controller_v7.py:291-292, 340-341`

**代码片段**：
```python
# run_070a_v7_smoke.py:228-238
    print("\n=== 判据 4：日志按 (event_id, vehicle_id) 唯一 ===")
    keys = [(r.event_id, r.vehicle_id) for r in out["(1,1)"]["ctl"].records]
    ...
    print("\n=== 判据 5：无锁死（车速不低于目标速度时不得被压制）===")
    h100 = out["(1,0)"]["hook"]
    print(f"  infeasible 步数 (1,0)={h100.infeasible_steps}  "
          f"(1,1)={out['(1,1)']['hook'].infeasible_steps}")

    ok = (not bad) and (len(keys) == len(set(keys)))
    print("\n结果：", "✅ 五条判据通过，两模块可组合" if ok else "❌ 未通过 " + str(bad))
```
```python
# controller_v7.py:291-292, 340-341
        if record.reject_code is not None or message.kind == "PLACEBO":
            return record
...
        if item.message.kind == "PLACEBO":
            return ControlResult(state.a_hdm, math.inf, False, record)
```

**问题机制**：
1. `L237` 的 `ok` 只检查了判据 2（`not bad`）和 `len(keys) == len(set(keys))`：
   - 判据 3（`(1,1)` 与 `(1,0)` 有可测差异）根本没进 `ok`；
   - 判据 4 未校验 `len(keys) > 0`（0 条记录也通过）且完全没校验 `(0,1)` 臂日志；
   - 判据 5 标题把 G7 语义写反（应为“车速**低于**目标速度时不得被压制”，却写成“不低于”），代码块只打印了无关的 `infeasible_steps`，既没测低速再加速，也没进 `ok`。
2. `controller_v7.py:291-292` 对 `PLACEBO` 在 `adopt_message` 提前返回，未加入 `self._active[vehicle_id]`、未填 `v_base/v_tgt`、从未进入 `_expire_active`，导致 `request_control` L340–341 的决策层 `a_msg=+inf` 旁路成为**不可达死代码**，违背协议锁 §2“安慰剂走完 A1–A4 与全链路日志，决策层强制 `a_msg=+∞` 旁路”。

**会导致什么错误结论**：
即使风险消息完全失效（`v11 ≡ v10`）、`(0,1)/(1,1)` 未生成任何日志、车辆在低速锁死、或安慰剂从未走到决策层，脚本仍返回 `0` 并宣称“五条判据通过”，产生假阳性验收结论。

---

### 6. 消息送达发生在 `VehicleState` 更新之前，且 `t_src` / `(x_src, v_src)` 与真实源事件时刻严重错位

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:42, 128-145, 153, 158-168`
- `code/scripts/hdm/hdm_core_v3.py:579-582, 677-680`
- `code/scripts/hdm/hdm_core_v2.py:77-84`

**代码片段**：
```python
# run_070a_v7_smoke.py:153, 158-168
    t_src = WARM + 1.0
    ...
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
```
```python
# hdm_core_v2.py:81-84 (由 hdm_core_v3.py:582 调用)
    if t < warm:
        return v_eq
    tt = min(t - warm, ramp)
    return v_eq + (v_target - v_eq) * (tt / ramp)
```

**问题机制**：
1. **送达时读上一帧过期状态**：`_Wrapper.__call__` 在 `L165` 调用 `inner.deliver(...)` 时，`inner(**kw)`（`L168`）尚未把本帧 `kw["x"], kw["v"]` 写入 `VehicleState`；因此 `adopt_message` 校验 A3（`x_src > x_v + 1.0`）和锁定 `v_base` 全部读取的是**上一帧 (`k-1`)** 的旧位置与旧车速（如果将来在 `k=0` 送达，甚至会把 `v_base` 锁成初始值 `0.0`）。同时 `hdm_core_v3.py:678` 把步末时间 `t_end=(k+1)*dt` 与步初状态 `x, v`（`k*dt`）混传，导致 `x_src` 处于 `k*dt`、`x_v` 处于 `(k-1)*dt`、`t_adopt` 处于 `(k+1)*dt`，三者横跨两个时间步。
2. **源事件时刻错位 1.0 s + 载荷取未来值**：`head_profile` 在 `t = WARM = 20.0 s` 即开始减速，而 `L153` 写死 `t_src = WARM + 1.0 = 21.0 s`，使 `t_evt` 比真实急刹晚 1.0 s、送达时刻滞后真实急刹 1.6 s；同时 `L163-164` 把 `t=21.55 s` 的 0 号车位置/速度塞进 `t_gen=21.0 s` 的消息载荷中（时间倒挂，包含未来运动学）。

**会导致什么错误结论**：
1) `v_base / v_tgt` 与 A3 空间准入基于错位时间步计算；2) `x_src` 向前多漂移了 1.55 s（约 25–30 m），系统性推迟下游车辆的 `x_v > x_src + L_clear` 空间退出；3) 任何基于 `t_evt` 计算的响应延迟与物理波提前量均少算 1.0 s，直接扭曲“提前预警窗口”评估。

---

## 严重问题（影响可解释性）

### 1. `TTL_net`、`TTL_info`、`TTL_ctrl` 与四类拒绝码在最小闭环中全部被架空

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:44, 49, 54, 134-145, 165`
- `code/scripts/hdm/controller_v7.py:38-40`
- `code/scripts/hdm/msg_lifecycle.py:114-126`

**代码片段**：
```python
# run_070a_v7_smoke.py:44, 49, 54, 135-145
OBSERVE = 60.0
T_DELIVER_AFTER_SRC = 0.6
...
        eligible_vehicles=range(1, N_VEH),
...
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
```

**问题机制**：
- `t_recv - t_gen = 0.6 s <= TTL_net (2.0 s)` 恒成立；
- `t_adopt - t_evt = 0.6 s <= TTL_info (30.0 s)` 恒成立；
- 仿真总长 `WARM + OBSERVE = 80 s`，采纳后最大历时 `58.4 s < TTL_ctrl (120.0 s)` 恒不触发 `TTL` 退出；
- `t_evt == t_gen`（检测延迟 0 s）且 `t_send == t_recv`（信道传输时延 0 s），与设计稿 §5（检测 0.5 s + 传输 0.1 s）不符；
- `eligible_vehicles == deliver 列表 == range(1, 30)` 且全员在 0 号车后方，使 `R_PAYLOAD / R_ELIGIBLE / R_BEHIND / R_STALE` 全部 0 触发。

**会导致什么错误结论**：
若据此认为 A1–A4 采纳闸、TTL 过期逻辑和拒绝日志已在集成中测过，将掩盖未来接入真实通信时延/丢包与 25% 装备率时的接线缺陷。

---

### 2. 用轨迹差分 `a_obs` 覆写 `st.a_exec` 及循环内覆写 `lead.a_exec`，破坏执行器状态连续性

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:102-103, 109-113, 122, 124`
- `code/scripts/hdm/hdm_core_v3.py:681`

**代码片段**：
```python
# run_070a_v7_smoke.py:102-103, 109-113
            if self._prev_v is not None:
                st.a_exec = float((v[vid] - self._prev_v[vid]) / DT)
            ...
            if lead_id is not None:
                lead = self._state(lead_id)
                lead.x_v = float(x[lead_id])
                lead.v_v = float(v[lead_id])
                if self._prev_v is not None:
                    lead.a_exec = float((v[lead_id] - self._prev_v[lead_id]) / DT)
```

**问题机制**：
- 第 0 帧 `self._prev_v is None` 时跳过更新、`st.a_exec` 保持 `0.0`，在平衡态起步（`v_init=v_eq, acc=0`）下本身不引入偏差。
- 但从第 1 帧起，用 `a_obs = (v - _prev_v) / DT` 覆写 `Executor` 本身已维护的 `st.a_exec`，混淆了协议锁 §1 的 `a_exec` 与 `a_obs`：
  1. 除前述破坏 0 号车外，任何车辆一旦刹停被 `hdm_core_v3.py:681` 截断为 `v=0.0`，下一帧 `(0 - 0)/DT = 0.0` 会把执行器内部正在保持的制动状态强行归零；
  2. 循环中 `vid`（如车 1）处理完 `lead_id=0` 或车 2 处理 `lead_id=1` 时，`L113` 会把已完成本帧 `execute` 更新的前车 `lead.a_exec` 覆写回上一帧的 `a_obs`（目前只靠下一帧 `L103` 再次覆写掩盖了该篡改）；
  3. 触发 `INFEASIBLE` 绕过执行器后，下一帧 `L103` 又把瞬时 `-9.0` 注入执行器状态。

**会导致什么错误结论**：
在停走或强扰动场景（如 `v_target=0` 停死事件）下，制动保持与释放滞后被静默重置，导致再加速轨迹与执行器动力学不可解释。

---

### 3. 安慰剂零副作用判据过弱，无法防止静默失活或非纵向状态污染

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:209-218`

**代码片段**：
```python
# run_070a_v7_smoke.py:210-218
    bad = []
    for key in ["hist_x", "hist_v", "hist_a"]:
        a = np.asarray(out["(0,0)"]["res"][key], dtype=float)
        b = np.asarray(out["(0,1)"]["res"][key], dtype=float)
        eq = np.array_equal(a, b)
        d = float(np.nanmax(np.abs(a - b)))
```

**问题机制**：
只比对 `hist_x / hist_v / hist_a`，漏检四类关键不变量：
1. `(0,1)` 是否真实产生预期的 `PLACEBO` 采纳日志且 `(0,0)` 为 0 条（否则发信静默失败也会 100% 逐位相等）；
2. 控制中间量 `u_cmd == a_hdm`、`a_msg == +inf`、`suppress_code is None`、`infeasible_steps` 一致（设计稿 §7 判据 17 明确要求验证 `u_cmd ≡ a_hdm`）；
3. 风险指标 `drac / ttc / max_drac / min_gap / event / contact_frames`；
4. 开启换道后的横向与多车道状态 `hist_y / hist_lane / hist_lc_active / lc_events / pet_events`。

**会导致什么错误结论**：
安慰剂管线若因未送达、在采纳层提前丢弃、或仅污染横向/日志通道而失效，判据 2 仍报 `max|diff|=0`，错误认定安慰剂机制已严密通过。

---

### 4. `delta_a=0.05` 偏离协议锁下限；`SUPPRESSED` 漏检“消息主导”且跨帧状态覆写导致日志自相矛盾

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:62`
- `code/scripts/hdm/controller_v7.py:344, 361-367`

**代码片段**：
```python
# run_070a_v7_smoke.py:62
            delta_a=0.05,
```
```python
# controller_v7.py:344, 361-367
        record.update_state("ACTIONABLE")
...
        if control.record is not None and control.active and math.isfinite(control.a_msg):
            if result.u_safe > control.u_cmd + self.config.delta_a:
                control.record.suppress_code = "SUPPRESSED"
                control.record.update_state("SUPPRESSED")
            elif result.u_safe < control.u_cmd - self.config.delta_a:
                control.record.suppress_code = "SAFETY_OVERRIDE"
                control.record.update_state("SAFETY_OVERRIDE")
```

**问题机制**：
1. 协议锁 §3 定义 `δ_a = max(q_0.99(|d_0|), 0.02 m/s²)` 且须在独立校准种子上标定；runner 硬编码 `0.05`（下限的 2.5 倍），抬高了 `SUPPRESSED / SAFETY_OVERRIDE` 判定门槛。
2. 协议锁 §4 与设计稿 §2.2 要求 `SUPPRESSED` 仅记“**消息主导（`a_msg < a_hdm`）**且约束削弱了减速度”。但 `controller_v7.py:361` 未检查 `control.a_msg < state.a_hdm`，当跟驰主导（`a_hdm <= a_msg`）被 jerk 削弱时，也会错记为消息 `SUPPRESSED`。
3. `L344` 每帧都把 `record.state` 覆写回 `"ACTIONABLE"`，导致某一帧触发 `SUPPRESSED` 后下一帧若未压制，日志终态变为 `state="ACTIONABLE"` 却挂着 `suppress_code="SUPPRESSED"`；若更晚触发 `SAFETY_OVERRIDE` 则会覆盖抹除先前的 `SUPPRESSED`。

**会导致什么错误结论**：
错误估计消息压制率与安全接管率（一边因 `delta_a=0.05` 低报、一边因漏检 `a_msg < a_hdm` 混入跟驰 jerk 限幅而高报），且最终日志中 `state` 与 `suppress_code` 自相矛盾。

---

### 5. 输出 JSON 中 `event_count` 因 `np.isscalar` 误判恒为 `null`

**位置**：
- `code/scripts/hdm/run_070a_v7_smoke.py:251`
- `code/scripts/hdm/hdm_core_v3.py:422-424`

**代码片段**：
```python
# run_070a_v7_smoke.py:251
            event_count=int(r["res"]["event"]) if np.isscalar(r["res"]["event"]) else None,
```
```python
# hdm_core_v3.py:422-424
    @property
    def event(self):
        return self.drac_max_run >= DRAC_MIN_DURATION
```

**问题机制**：
`r["res"]["event"]` 是长度 `N` 的布尔 `ndarray`，`np.isscalar` 恒为 `False`，导致四个臂落盘的 `event_count` 永远是 `null`（应统计 `int(np.sum(r["res"]["event"][1:]))` 或目标区事件数）。

**会导致什么错误结论**：
汇总 JSON 静默丢失风险事件计数，下游汇总脚本读取时易误判为无风险事件或字段缺失。

---

### 6. 安全层在 `ordinary_gap >= 0` 时 jerk 限幅后未复检碰撞，且避撞时未做词典序求解

**位置**：
- `code/scripts/hdm/controller_v7.py:188-194`

**代码片段**：
```python
# controller_v7.py:188-194
        ordinary_gap = self._predict_min_gap(state, physical, lead)
        if ordinary_gap < 0.0:
            safe_index = int(np.argmax(gaps))
            u_safe = float(candidates[safe_index])
        else:
            u_safe = self._propagate_acceleration(state.u_safe_previous, physical)
        return SafetyResult(u_safe, "OK", True, best_gap)
```

**问题机制**：
1. 当 `physical`（如 `-5.0 m/s²`）预测不碰撞时，L193 对其施加 `jerk_max=2.0` 限幅（例如从 `0.0` 限成 `-0.1 m/s²`），但未验证该削弱后的 `u_safe` 是否仍满足 `min_gap >= 0`，使 jerk 实际上压过了更高优先级的碰撞避免（违背协议锁 §4）。
2. 当 `ordinary_gap < 0` 时，`np.argmax(gaps)` 恒选最极端的 `candidates[0] = -9.0`，未按设计稿 §2.3 在可行集内再优化 jerk 与消息意图。
3. 叠加换道场景（`effective` 列表在侵入 `>=0.5 m` 时突切前车、净距骤降）后，会放大“先因 jerk 延误、后突跳 `-9.0` 或 `INFEASIBLE`”的剧烈抖动。

**会导致什么错误结论**：
人为制造高频极端制动脉冲与异常 `SAFETY_OVERRIDE / INFEASIBLE` 计数，干扰对消息策略平顺性与风险缓解机制的解释。

---

## 建议（不阻塞）

1. **按协议锁 §8 改用随机键派生 CRN，避免开启换道后 RNG 消费错位**
   - 位置：`code/scripts/hdm/run_070a_v7_smoke.py:172`；`code/scripts/hdm/hdm_core_v3.py:276-288, 475`。
   - 原因：当前单车道禁换道尚可勉强同序消耗 `rng`；一旦启用换道，`car_accels_multilane` 在某车前方无车时跳过 `rng.standard_normal()`，顺序消费全局 `rng` 会立刻破坏四臂 CRN 配对。
2. **`msg_lifecycle.validate_adoption` 补齐 `t_gen <= t_send <= t_recv` 与 `t_adopt >= t_recv` 校验**
   - 位置：`code/scripts/hdm/msg_lifecycle.py:114`。
   - 原因：当前仅检查 `t_evt <= t_gen <= t_recv`，漏检 `t_send` 倒挂或 `t_adopt < t_recv` 的非法时序载荷。
3. **规范产物落盘路径并统一 `dt` 来源**
   - 位置：`code/scripts/hdm/run_070a_v7_smoke.py:103, 113, 253`。
   - 原因：`run_070a_v7_smoke.json` 写回源码目录 `code/scripts/hdm/` 违背仓库产物落位规程（应落 `code/outputs/`）；`L103,113` 应使用 `self.ctl.config.dt` 而非全局常量 `DT`。

---

## 逐条清单结论表

| 条目 | 结论 | 依据 |
|---|---|---|
| A. `(0,0)` 无急刹无消息 | 通过 | `run_070a_v7_smoke.py:195,173,160`：`v_target=None`、`msg_kind=None`，确实无源事件且不发消息（0 号车因定速 `v_eq`，经过 `acc_hook` 恰好输出 `0.0`）。 |
| A. `(0,1)` 无急刹 + 安慰剂 | 有问题 | 虽经 `msg_lifecycle.adopt` 跑了 A1–A4，但 `controller_v7.py:291-292` 对 `PLACEBO` 在采纳层提前 `return`，使 `340-341` 决策层 `a_msg=+inf` 旁路成死代码且未填 `v_base/v_tgt/exit_reason`；且 `run_070a_v7_smoke.py:165-168` 送达早于状态更新。 |
| A. `(1,0)` 有急刹无消息 | 有问题 | 源事件虽由 0 号车 `head_profile` 制造且无消息，但 `hdm_core_v3.py:581-583,676-689` 与 `run_070a_v7_smoke.py:97-104,122` 把 0 号车也送进执行器，使其每步被二次减速并跌破 `3.0 m/s`；且 `t_src=WARM+1.0` 与实际刹车起始 `WARM` 错 1.0 s。 |
| A. `(1,1)` 有急刹 + 风险消息（源车排除） | 有问题 | 源车排除为接收者本身**通过**（`run_070a_v7_smoke.py:54,165` 仅 `range(1, N_VEH)`）；但存在 0 号车执行器双重减速、送达读取 `k-1` 帧过期状态、`t_src/x_src/v_src` 时序错位及 `t_resp` 全缺失。 |
| B. 四臂是否统一挂 `acc_hook` | 通过 | `run_070a_v7_smoke.py:177,194-203`：四臂全部经 `run_arm` 挂载 `acc_hook=_Wrapper()`。 |
| B. 无消息车是否经 `Executor.apply` | 有问题 | 可行步经过；但 `run_070a_v7_smoke.py:117-120` 在 `INFEASIBLE` 时直接赋 `a_min` 彻底绕过 `Executor.apply` 并卡死队列；同时 0 号车不该经过执行器却被送入。 |
| B. `(v - prev_v)/DT` 反推 `a_exec` 与第 0 帧跳过 | 有问题 | 第 0 帧 `prev_v is None` 保持 `a_exec=0.0` 在平衡态起步下**本身无偏差**；但 `k>=1` 用 `a_obs` 覆写 `st.a_exec` 导致 0 号车二次减速、刹停 `v=0` 归零执行器状态、`INFEASIBLE` 跳变回灌，且 `L113` 在循环内覆写已更新的 `lead.a_exec`。 |
| C. `TTL_net=2.0` 是否恒成立 | 有问题 | `run_070a_v7_smoke.py:49,140-142` 硬编码 `t_recv - t_gen = 0.6 <= 2.0`，`TTL_net` 恒成立被架空；且 `t_send == t_recv` 无真实传输时延。 |
| C. `TTL_info=30.0` 是否被架空 | 有问题 | `run_070a_v7_smoke.py:44,49,139,167` 中 `t_adopt - t_evt = 0.6 <= 30.0` 恒成立，且 `OBSERVE=60 s < TTL_ctrl=120 s` 亦恒不超时；同时 `t_evt=WARM+1.0` 晚于真实刹车起始 `WARM` 1.0 s。 |
| D. 安慰剂零副作用判据是否足够强 | 有问题 | `run_070a_v7_smoke.py:209-218,237` 仅比对 `hist_x/v/a`，未验 `(0,1)` 是否真实落库 29 条采纳日志、未验 `u_cmd==a_hdm` / `a_msg==+inf`、未验风险指标与多车道/换道字段。 |
| E. 协议锁第七节日志字段核对 | 有问题 | `t_resp` 全员未计算被 `finish_responses()` 强标 `censored=True`；`(1,1)` 的 `v_base/v_tgt` 用错上一帧车速；`(0,1)` 的 `v_base/v_tgt/exit_reason` 全为 `None`；`controller_v7.py:344` 每帧覆写 `state="ACTIONABLE"` 与 `suppress_code` 冲突；缺 `INFEASIBLE/AVOIDABLE=false` 记录；`event_count` 恒为 `null`。 |
| E. `(1,1)` 臂记录车辆与记录数 | 有问题 | 当前 `V_msg == delivered == range(1,30)` 共 29 条与 100% 装备设定一致，但未测试非 `V_msg` 车辆的 `R_ELIGIBLE` 留痕，且 `L237` 仅验键唯一不验非空（0 条也过）。 |
| E. 被拒消息（`reject_code` 非空）是否留记录 | 有问题 | `msg_lifecycle.py:159,171-174` 底层机制会保留被拒记录；但 `run_070a_v7_smoke.py` 未构造任何触发 `R_PAYLOAD/R_ELIGIBLE/R_BEHIND/R_STALE` 的样本，集成 runner 对该路径 0 验证。 |
| F. `lane_index.get_leader(vid)` 与 `effective` 侵入前车 | 有问题 | `hdm_core_v3.py:677-680` 未传 `lc_active/lc_from/lc_to`，`ControllerHook:107` 致换道车安全层对目标车道前车失明；目标车道后车在侵入 `>=0.5 m` 突切前车时叠加 `-9.0` 最坏假设会触发 `INFEASIBLE` 绕过执行器急刹；而 `L176` `enable_lane_change=False` 将上述缺陷完全隐藏。 |
| F. `infeasible` 赋 `a_min (-9)` 是否虚构控制量 | 有问题 | 是虚构且更严重：直接违背协议锁 §4“返回 `INFEASIBLE` 并记 `AVOIDABLE=false`，不虚构控制量”，且绕过 `Executor.apply` 注入零延迟满制动、冻结队列并污染下帧状态。 |
| F. `_prev_v` 更新时机对不对 | 有问题 | 对常规行驶的 `vid>=1` 在 `L124` 保存步初 `v` 使下步 `(v_k - v_{k-1})/DT` 帧对齐，但与 `hdm_core_v3:582` 覆写 `v[0]`、`L681` 零速截断、`L120` 绕过执行器及 `L113` 覆写 `lead.a_exec` 叠加后产生多处静默错误。 |
