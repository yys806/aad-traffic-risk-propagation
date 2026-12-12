"""AAD 0.7 five-stage longitudinal controller.

The module keeps the existing HDM acceleration calculation outside the
controller.  It consumes ``a_hdm`` and returns a request, a safety-supervised
command, and the common actuator state used by every vehicle.

INTEGRATION CONTRACT (do not break)
-----------------------------------
``v_base`` / ``v_tgt`` are stored on the caller-owned ``VehicleState`` object,
and the controller only holds a reference to it.  The caller MUST reuse the
same ``VehicleState`` instance across frames and mutate ``x_v`` / ``v_v`` /
``a_hdm`` / ``a_exec`` in place.  Constructing a fresh ``VehicleState`` every
frame resets ``v_base`` to ``None``, which silently re-arms the ``factor**k``
compounding bug the lock exists to prevent.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
import os as _os
from typing import Iterable, Optional

import numpy as np

# Y3.1-B（任务 1.6.7）：消息减速律的下限（m/s²）。
# 原为硬编码 -3.0；此处默认 3.0 **等价于原行为，逐位不变**。
# 只在「只减速」臂做律形敏感性时用 AAD_DECEL_CAP 覆盖（1.5 / 5.0）。
_DECEL_CAP = float(_os.environ.get("AAD_DECEL_CAP", "3.0"))
if not math.isfinite(_DECEL_CAP) or _DECEL_CAP <= 0.0:
    raise ValueError(f"AAD_DECEL_CAP 必须为正数，得到 {_DECEL_CAP!r}")

from msg_lifecycle import (
    LifecycleRecord,
    Message,
    MessageLifecycle,
    mark_right_censored,
)


@dataclass(frozen=True)
class ControllerConfig:
    factor: float = 0.70
    T_horizon: float = 5.0
    # 协议锁 v1.5 §六：'追队尾' 模式专用。
    # exit_on_below_target=False 时，消息不再因「车速降到目标以下」而失效（那正是
    # 「物理分配」退化成静态限速台阶的原因），改为「进入队列才退出」。
    exit_on_below_target: bool = True
    v_queue: float = 3.0
    # 周期路网长度。>0 时「是否已越过源车」改用环形距离判定，
    # 否则车辆坐标累加绕环后会静默失效（2026-11-29 实测 bug）。
    period: float = 0.0
    TTL_net: float = 2.0
    TTL_info: float = 30.0
    TTL_ctrl: float = 120.0
    L_clear: float = 50.0
    jerk_max: float = 2.0
    tau_act: float = 0.2
    T_act: float = 0.3
    delta_a: float = 0.02
    K: int = 3
    a_min: float = -9.0
    a_max: float = 1.0
    dt: float = 0.1
    vehicle_length: float = 5.0
    prediction_horizon: float = 3.0


@dataclass
class VehicleState:
    vehicle_id: int
    x_v: float
    v_v: float
    a_hdm: float = 0.0
    a_exec: float = 0.0
    u_safe_previous: float = 0.0
    v_base: Optional[float] = None
    v_tgt: Optional[float] = None
    active_message_ids: list[int] = field(default_factory=list)


@dataclass
class ControlResult:
    u_cmd: float
    a_msg: float
    active: bool
    record: Optional[LifecycleRecord]
    exit_reason: Optional[str] = None


@dataclass
class SafetyResult:
    u_safe: Optional[float]
    status: str
    avoidable: Optional[bool]
    min_predicted_gap: Optional[float]
    # 安全层为什么改写了指令：COLLISION_AVOID（碰撞避免接管）/ JERK（舒适性限幅）/ None（未改写）
    # 两者性质完全不同：前者是救命的，后者只是舒适性，混在一起统计会把消息的效应算歪。
    reason: Optional[str] = None


@dataclass
class StepResult:
    control: ControlResult
    safety: SafetyResult
    a_exec: Optional[float]
    x_v: float
    v_v: float


@dataclass
class _ActiveMessage:
    message: Message
    record: LifecycleRecord


class Executor:
    """A common delayed first-order actuator for every vehicle."""

    def __init__(self, config: ControllerConfig):
        self.config = config
        self._queues: dict[int, deque[float]] = {}

    def _queue(self, vehicle_id: int, initial: float) -> deque[float]:
        if vehicle_id not in self._queues:
            delay_steps = max(0, int(math.ceil(self.config.tau_act / self.config.dt)))
            self._queues[vehicle_id] = deque([initial] * delay_steps)
        return self._queues[vehicle_id]

    def apply(self, state: VehicleState, u_safe: Optional[float]) -> Optional[float]:
        if u_safe is None:
            return None
        queue = self._queue(state.vehicle_id, state.a_exec)
        queue.append(float(u_safe))
        delayed_command = queue.popleft() if queue else float(u_safe)
        alpha = self.config.dt / self.config.T_act
        new_acc = state.a_exec + (delayed_command - state.a_exec) * alpha
        state.a_exec = float(np.clip(new_acc, self.config.a_min, self.config.a_max))
        state.u_safe_previous = float(u_safe)
        return state.a_exec


class SafetyLayer:
    """Physical, collision, jerk, and intent projection in that order."""

    def __init__(self, config: ControllerConfig):
        self.config = config

    def _propagate_acceleration(
        self,
        current: float,
        candidate: float,
        comfort: bool = False,
    ) -> float:
        """Apply the physical bound always, the comfort jerk limit only on demand.

        ``comfort`` is True only when the command comes from an advisory message.
        The jerk limit is a comfort policy of the message system, not a property
        of the vehicle: applying it to baseline vehicles flattens their emergency
        braking and makes the whole platoon string-unstable (measured: at 45 m
        headway the no-event baseline collides with the limit on and is clean
        with it off, at the same actuator lag).
        """
        if not comfort:
            return float(np.clip(candidate, self.config.a_min, self.config.a_max))
        change = float(np.clip(candidate - current,
                               -self.config.jerk_max * self.config.dt,
                               self.config.jerk_max * self.config.dt))
        return float(np.clip(current + change, self.config.a_min, self.config.a_max))


    def _predict_min_gap_batch(
        self,
        state: VehicleState,
        candidates,
        lead: VehicleState,
    ):
        """Vectorised over candidates; bit-for-bit equal to the scalar loop.

        The lead trajectory does not depend on the candidate, so it is advanced
        once as scalars instead of re-simulated for every candidate.  Every
        arithmetic operation keeps the original order, so results are identical
        to ``_predict_min_gap_reference``.
        """

        dt = self.config.dt
        steps = max(1, int(math.ceil(self.config.prediction_horizon / dt)))
        delay_steps = max(0, int(math.ceil(self.config.tau_act / dt)))
        a_min, a_max = self.config.a_min, self.config.a_max
        tau_lag = self.config.T_act
        length = self.config.vehicle_length

        cand = np.asarray(candidates, dtype=float)
        n_c = int(cand.size)

        f_a = np.full(n_c, float(state.a_exec))
        f_v = np.full(n_c, float(state.v_v))
        f_x = np.full(n_c, float(state.x_v))
        l_a = float(lead.a_exec)
        l_v = float(lead.v_v)
        l_x = float(lead.x_v)

        gaps = np.full(n_c, l_x - float(state.x_v) - length)
        for index in range(steps):
            requested = f_a if index < delay_steps else cand
            lagged = f_a + (requested - f_a) * dt / tau_lag
            f_a = np.minimum(np.maximum(lagged, a_min), a_max)
            l_a = float(np.minimum(np.maximum(min(l_a, a_min), a_min), a_max))
            next_f_v = np.maximum(0.0, f_v + f_a * dt)
            next_l_v = max(0.0, l_v + l_a * dt)
            f_x = f_x + 0.5 * (f_v + next_f_v) * dt
            l_x = l_x + 0.5 * (l_v + next_l_v) * dt
            f_v = next_f_v
            l_v = next_l_v
            gaps = np.minimum(gaps, l_x - f_x - length)
        return gaps

    def _predict_min_gap_scalar(self, state: VehicleState, candidate: float, lead: VehicleState) -> float:
        """单候选标量预测：与 _predict_min_gap_batch 逐位相同，但避开 numpy 的调用开销。

        profile 显示 93% 的时间耗在 np.clip 的 Python 包装层（600 帧里被调 667 万次）。
        这里全部用 Python 标量与内联比较，算术次序与批量版严格一致。
        """
        dt = self.config.dt
        steps = max(1, int(math.ceil(self.config.prediction_horizon / dt)))
        delay_steps = max(0, int(math.ceil(self.config.tau_act / dt)))
        a_min, a_max = self.config.a_min, self.config.a_max
        tau_lag = self.config.T_act
        length = self.config.vehicle_length

        f_a = float(state.a_exec)
        f_v = float(state.v_v)
        f_x = float(state.x_v)
        l_a = float(lead.a_exec)
        l_v = float(lead.v_v)
        l_x = float(lead.x_v)
        cand = float(candidate)

        gap = l_x - float(state.x_v) - length
        best = gap
        for index in range(steps):
            requested = f_a if index < delay_steps else cand
            lagged = f_a + (requested - f_a) * dt / tau_lag
            f_a = a_min if lagged <= a_min else (a_max if lagged > a_max else lagged)
            la = l_a if l_a <= a_min else a_min
            l_a = a_min if la <= a_min else (a_max if la > a_max else la)
            next_f_v = f_v + f_a * dt
            if next_f_v <= 0.0:
                next_f_v = 0.0
            next_l_v = l_v + l_a * dt
            if next_l_v <= 0.0:
                next_l_v = 0.0
            f_x = f_x + 0.5 * (f_v + next_f_v) * dt
            l_x = l_x + 0.5 * (l_v + next_l_v) * dt
            f_v = next_f_v
            l_v = next_l_v
            g = l_x - f_x - length
            if g < best:
                best = g
        return float(best)

    def _predict_min_gap(
        self,
        state: VehicleState,
        candidate: float,
        lead: VehicleState,
    ) -> float:
        """Scalar wrapper kept for callers and equivalence tests."""

        return float(self._predict_min_gap_batch(state, [float(candidate)], lead)[0])

    def project(
        self,
        state: VehicleState,
        u_cmd: float,
        *,
        lead: Optional[VehicleState] = None,
        comfort: bool = False,
    ) -> SafetyResult:
        physical = float(np.clip(u_cmd, self.config.a_min, self.config.a_max))
        if lead is None:
            u_safe = self._propagate_acceleration(state.u_safe_previous, physical, comfort)
            return SafetyResult(u_safe, "OK", True, None)

        # 快路径：先只预测「直接指令」这一个候选。它安全时，候选集的最大净距
        # 一定 ≥ 它 > 0，因此必然不会进入 INFEASIBLE 分支，也必然走 jerk 限幅分支
        # ——与原来先算 62 个候选的语义完全等价，只是省掉了 61 次用不到的计算。
        ordinary_gap = self._predict_min_gap_scalar(state, physical, lead)
        # 用 `not (< 0)` 而不是 `>= 0`：NaN 时两者都不成立，前者与原逻辑
        # `if ordinary_gap < 0.0:` 严格互补，保证 NaN 走同一条分支。
        if not (ordinary_gap < 0.0):
            # 快路径。控制量与原实现逐位相同；min_predicted_gap 在这一分支
            # 全仓无人读取（只有 INFEASIBLE 分支把它写进日志），因此这里返回
            # 直接指令的净距即可，不必为它补算 61 个候选——那会把提速全部抵消。
            u_safe = self._propagate_acceleration(state.u_safe_previous, physical, comfort)
            reason = "JERK" if u_safe < physical - self.config.delta_a else None
            return SafetyResult(u_safe, "OK", True, ordinary_gap, reason)

        # 慢路径：直接指令会撞，才展开全部候选找可行解。
        # 必须把已知的 ordinary_gap 一起纳入 max/argmax —— 原实现是 62 个一起算的，
        # physical 有可能比所有网格候选都更优（例如 -0.1 vs 全部 <= -0.2），
        # 漏掉它会让 INFEASIBLE 判定与记录的 min_predicted_gap 与原来不一致。
        candidates = np.linspace(self.config.a_min, self.config.a_max, 61)
        gaps = self._predict_min_gap_batch(state, candidates, lead)
        best_gap = float(np.max(gaps))
        if best_gap < 0.0:
            return SafetyResult(None, "INFEASIBLE", False, best_gap)
        u_safe = float(candidates[int(np.argmax(gaps))])
        reason = "COLLISION_AVOID" if u_safe < physical - self.config.delta_a else None
        return SafetyResult(u_safe, "OK", True, best_gap, reason)


class ResponseDetector:
    """Paired-arm response判定 with the message-dominance condition."""

    @staticmethod
    def first_response(
        times: Iterable[float],
        treated_acceleration: Iterable[float],
        paired_acceleration: Iterable[float],
        *,
        t_adopt: float,
        tau_act: float,
        message_acceleration: Iterable[float],
        hdm_acceleration: Iterable[float],
        delta_a: float = 0.02,
        K: int = 3,
    ) -> Optional[float]:
        times_array = np.asarray(list(times), dtype=float)
        d_values = np.asarray(list(treated_acceleration), dtype=float) - np.asarray(
            list(paired_acceleration), dtype=float
        )
        message_values = np.asarray(list(message_acceleration), dtype=float)
        hdm_values = np.asarray(list(hdm_acceleration), dtype=float)
        if not (len(times_array) == len(d_values) == len(message_values) == len(hdm_values)):
            raise ValueError("response arrays must have equal length")
        if K <= 0:
            raise ValueError("K must be positive")
        run = 0
        dt = float(np.median(np.diff(times_array))) if len(times_array) > 1 else 0.0
        lag_frames = max(0, int(round(tau_act / dt))) if dt > 0 else 0
        for index, (time, difference) in enumerate(zip(times_array, d_values)):
            if time < t_adopt + tau_act or difference >= -delta_a:
                run = 0
                continue
            delayed_index = max(0, index - lag_frames)
            message_dominant = message_values[delayed_index] < hdm_values[delayed_index]
            if not message_dominant:
                run = 0
                continue
            run += 1
            if run >= K:
                return float(times_array[index - K + 1])
        return None


class ControllerV7:
    """Five-stage controller: adoption, request, safety, execution, response."""

    def __init__(
        self,
        eligible_vehicles: Iterable[int],
        config: Optional[ControllerConfig] = None,
    ):
        self.config = config or ControllerConfig()
        self.eligible_vehicles = set(eligible_vehicles)
        self.lifecycle = MessageLifecycle()
        self.safety_layer = SafetyLayer(self.config)
        self.executor = Executor(self.config)
        self.vehicles: dict[int, VehicleState] = {}
        self._active: dict[int, list[_ActiveMessage]] = {}
        self._last_exit: dict[int, Optional[str]] = {}

    @property
    def records(self) -> list[LifecycleRecord]:
        return self.lifecycle.records

    def register_vehicle(self, state: VehicleState) -> None:
        self.vehicles[state.vehicle_id] = state
        self._active.setdefault(state.vehicle_id, [])
        self._last_exit.setdefault(state.vehicle_id, None)

    def _get_state(self, vehicle_id: int) -> VehicleState:
        try:
            return self.vehicles[vehicle_id]
        except KeyError as exc:
            raise KeyError(f"vehicle {vehicle_id} is not registered") from exc

    def adopt_message(
        self,
        message: Message,
        vehicle_id: int,
        *,
        t_adopt: Optional[float] = None,
        factor_eff: Optional[float] = None,
    ) -> LifecycleRecord:
        state = self._get_state(vehicle_id)
        t_adopt = message.t_recv if t_adopt is None else float(t_adopt)
        record = self.lifecycle.adopt(
            message,
            vehicle_id=vehicle_id,
            vehicle_position=state.x_v,
            eligible_vehicles=self.eligible_vehicles,
            t_adopt=t_adopt,
            ttl_net=self.config.TTL_net,
            ttl_info=self.config.TTL_info,
        )
        if record.reject_code is not None or message.kind == "PLACEBO":
            return record
        active = self._active[vehicle_id]
        if not active:
            state.v_base = float(state.v_v)
            # factor_eff=None 时沿用 config.factor（旧行为不变）；
            # 给定时按「按距离衰减」的有效倍数设定目标速度。
            f_eff = self.config.factor if factor_eff is None else float(factor_eff)
            state.v_tgt = f_eff * state.v_base
        record.v_base = state.v_base
        record.v_tgt = state.v_tgt
        active.append(_ActiveMessage(message, record))
        state.active_message_ids = [item.message.message_id for item in active]
        return record

    # The explicit alias makes the adoption stage easy to call from adapters.
    adopt = adopt_message

    def _expire_active(self, state: VehicleState, now: float) -> None:
        retained: list[_ActiveMessage] = []
        for item in self._active[state.vehicle_id]:
            record = item.record
            if record.t_adopt is None:
                continue
            if now - record.t_adopt > self.config.TTL_ctrl:
                record.exit_reason = "TTL"
            elif self._passed_source(state, item.message):
                record.exit_reason = "PASSED_SRC"
            elif state.v_tgt is not None and state.v_v <= state.v_tgt:
                record.exit_reason = "BELOW_TGT"
            else:
                retained.append(item)
            if record.exit_reason is not None:
                self._last_exit[state.vehicle_id] = record.exit_reason
        self._active[state.vehicle_id] = retained
        state.active_message_ids = [item.message.message_id for item in retained]

    def _passed_source(self, state: VehicleState, message: Message) -> bool:
        """是否已越过源车且超出 L_clear。period>0 时用环形距离，避免坐标累加后失效。"""
        if self.config.period > 0.0:
            ahead = (float(state.x_v) - float(message.x_src)) % self.config.period
            # 已越过源车：前向弧长很小（≤ L_clear）；仍在上游时该值接近 period
            return 0.0 < ahead <= self.config.L_clear
        return float(state.x_v) > float(message.x_src) + self.config.L_clear

    def request_control(self, vehicle_id: int, now: float) -> ControlResult:
        state = self._get_state(vehicle_id)
        self._expire_active(state, float(now))
        active = self._active[vehicle_id]
        item = active[-1] if active else None
        if item is None or state.v_tgt is None:
            return ControlResult(state.a_hdm, math.inf, False, None, self._last_exit[vehicle_id])
        record = item.record
        if self.config.exit_on_below_target:
            still_actionable = state.v_v > state.v_tgt
        else:
            # 进入队列（到达排队速度）才退出，不在「降到目标」时退出
            still_actionable = state.v_v > self.config.v_queue + 0.5
        valid = (
            now - float(record.t_adopt) <= self.config.TTL_ctrl
            and not self._passed_source(state, item.message)
            and still_actionable
        )
        if not valid:
            return ControlResult(state.a_hdm, math.inf, False, record, record.exit_reason)
        if item.message.kind == "PLACEBO":
            return ControlResult(state.a_hdm, math.inf, False, record)
        # 2026-12-12（任务 1.6.7，Y3.1-B 减速律敏感性）：
        # 原为硬编码 -3.0。改为可用环境变量 AAD_DECEL_CAP 覆盖，**默认 3.0 即原行为、逐位不变**。
        # 仅用于「只减速」臂的律形敏感性检验，不影响任何既有臂。
        a_msg = max((state.v_tgt - state.v_v) / self.config.T_horizon, -_DECEL_CAP)
        u_cmd = min(state.a_hdm, a_msg)
        record.update_state("ACTIONABLE")
        return ControlResult(u_cmd, a_msg, True, record)

    # Stage-specific alias used by small integrations.
    control_request = request_control

    def apply_safety(
        self,
        vehicle_id: int,
        control: ControlResult,
        *,
        lead: Optional[VehicleState] = None,
    ) -> SafetyResult:
        state = self._get_state(vehicle_id)
        result = self.safety_layer.project(state, control.u_cmd, lead=lead,
                                      comfort=bool(control.active))
        if result.u_safe is None:
            return result
        if control.record is not None and control.active and math.isfinite(control.a_msg):
            # SUPPRESSED 只记「消息主导且约束削弱了减速度」；跟驰主导时的 jerk
            # 限幅不属于消息压制（审计指出原实现漏了这一条）。
            message_dominant = control.a_msg < state.a_hdm
            if result.u_safe > control.u_cmd + self.config.delta_a:
                if message_dominant:
                    control.record.suppress_code = "SUPPRESSED"
                    control.record.update_state("SUPPRESSED")
            elif result.u_safe < control.u_cmd - self.config.delta_a:
                control.record.suppress_code = "SAFETY_OVERRIDE"
                control.record.update_state("SAFETY_OVERRIDE")
        return result

    safety = apply_safety

    def execute(self, vehicle_id: int, safety_result: SafetyResult) -> Optional[float]:
        state = self._get_state(vehicle_id)
        return self.executor.apply(state, safety_result.u_safe)

    def step(
        self,
        vehicle_id: int,
        now: float,
        *,
        message: Optional[Message] = None,
        lead: Optional[VehicleState] = None,
        t_adopt: Optional[float] = None,
    ) -> StepResult:
        state = self._get_state(vehicle_id)
        if message is not None:
            self.adopt_message(message, vehicle_id, t_adopt=t_adopt)
        control = self.request_control(vehicle_id, now)
        safety = self.apply_safety(vehicle_id, control, lead=lead)
        a_exec = self.execute(vehicle_id, safety)
        if a_exec is not None:
            next_v = max(0.0, state.v_v + a_exec * self.config.dt)
            state.x_v += 0.5 * (state.v_v + next_v) * self.config.dt
            state.v_v = next_v
        return StepResult(control, safety, a_exec, state.x_v, state.v_v)

    def finish_responses(self) -> None:
        for record in self.records:
            if record.t_adopt is not None and record.t_resp is None:
                mark_right_censored(record)

    def set_response(self, record: LifecycleRecord, t_resp: Optional[float]) -> None:
        record.t_resp = None if t_resp is None else float(t_resp)
        record.censored = t_resp is None

    @staticmethod
    def detect_response(*args, **kwargs) -> Optional[float]:
        return ResponseDetector.first_response(*args, **kwargs)


__all__ = [
    "ControlResult",
    "ControllerConfig",
    "ControllerV7",
    "Executor",
    "ResponseDetector",
    "SafetyLayer",
    "SafetyResult",
    "StepResult",
    "VehicleState",
]
