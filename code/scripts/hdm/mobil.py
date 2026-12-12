"""MOBIL 换道决策模块（0.7 阶段，依据 Treiber & Kesting 2007 与协议锁 v1）

协议锁冻结参数（不得修改主值）：
- a_th     = 0.2 m/s²  换道激励阈值
- b_safe   = 3.0 m/s²  新后车最大允许减速度
- p        = 0.2       礼貌系数
- T_lc     = 3.0 s     横向过渡时长
- cooldown = 5.0 s     换道冷却时长

设计原则：
- 纯决策模块：仅评估激励与安全条件并返回决策结果，不直接修改车辆运动状态。
- 支持干跑模式（Step 2：只输出“想换但未执行”的决策日志，验证激励/安全/冷却逻辑）。
- 同一仿真步内通过 planned_extra 跟踪已批准的目标车道占位，避免多车同时切入同一空当。
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple
import numpy as np

from hdm_core_v2 import P
from aad_fast import FAST as _FAST


@dataclass(frozen=True)
class MobilParams:
    """MOBIL 协议锁参数集合。"""
    a_th: float = 0.2           # m/s²，换道激励阈值
    b_safe: float = 3.0         # m/s²，新后车最大允许减速度
    p: float = 0.2              # 礼貌系数
    T_lc: float = 3.0           # s，横向过渡时长
    cooldown: float = 5.0       # s，换道冷却期
    min_gap_safe: float = 2.0   # m，物理净距下限（防负净距/贴脸切入）
    ttc_min_lc: float = 4.0     # s，换道后车 TTC 下限（相对速度门控，替代纯距离）
    ping_pong_window: float = 10.0  # s，防 10 s 内原路来回切（M8）


@dataclass
class MobilDecision:
    """单次候选车道评估结果。"""
    veh_id: int
    from_lane: int
    to_lane: int
    approved: bool
    reason: str                 # "approved" / "in_transition" / "cooldown" / "ping_pong" / "gap_leader" / "gap_follower" / "safety_veto" / "incentive"
    gain_self: float = 0.0
    gain_other: float = 0.0
    incentive: float = 0.0
    a_old_self: float = 0.0
    a_new_self: float = 0.0
    a_new_follower: float = 0.0
    old_leader: Optional[int] = None
    new_leader: Optional[int] = None
    old_follower: Optional[int] = None
    new_follower: Optional[int] = None


def idm_accel_deterministic(
    v: float,
    self_x: float,
    leader_x: Optional[float],
    leader_v: Optional[float],
    v0: float = P.v0,
    T: float = P.T,
    a: float = P.a,
    b: float = P.b,
    s0: float = P.s0,
    L: float = P.L,
) -> float:
    """确定性 IDM 单对加速度（用于 MOBIL 激励与安全评估）。

    leader_x 为 None 时表示无前车，返回自由流加速度。
    净距 s <= 0 时返回极大负值以触发安全否决。
    """
    v_clamped = max(float(v), 0.0)
    afree = a * (1.0 - (v_clamped / v0) ** 4)
    if leader_x is None:
        return float(afree)
    s = float(leader_x) - float(self_x) - L
    if s <= 0.0:
        return -1e6
    dv = float(v) - float(leader_v)
    ss = max(s0 + v_clamped * T + v_clamped * dv / (2.0 * np.sqrt(a * b)), 0.0)
    aint = -a * (ss / max(s, 1e-6)) ** 2
    return float(afree + aint)


def evaluate_candidate_lane(
    veh_id: int,
    from_lane: int,
    to_lane: int,
    x: np.ndarray,
    v: np.ndarray,
    lane_index,
    params: MobilParams = MobilParams(),
    v0_arr: Optional[np.ndarray] = None,
    use_effective: bool = False,
    period: Optional[float] = None,
) -> MobilDecision:
    """对单辆车 veh_id 从 from_lane 换入相邻车道 to_lane 进行 MOBIL 评估。"""
    def _v0(idx: int) -> float:
        return float(P.v0) if v0_arr is None else float(v0_arr[idx])

    old_leader = lane_index.get_leader(veh_id, lane_id=from_lane, use_effective=use_effective)
    old_follower = lane_index.get_follower(veh_id, lane_id=from_lane, use_effective=use_effective)
    new_leader = lane_index.get_leader(veh_id, lane_id=to_lane, use_effective=use_effective)
    new_follower = lane_index.get_follower(veh_id, lane_id=to_lane, use_effective=use_effective)

    # 1) 物理重叠与最小净距安全检查
    if new_leader is not None:
        gap_nl = _gap(x[new_leader] - x[veh_id], period)
        if gap_nl < params.min_gap_safe:
            return MobilDecision(
                veh_id=veh_id, from_lane=from_lane, to_lane=to_lane,
                approved=False, reason="gap_leader",
                old_leader=old_leader, new_leader=new_leader,
                old_follower=old_follower, new_follower=new_follower,
            )
    if new_follower is not None:
        gap_nf = _gap(x[veh_id] - x[new_follower], period)
        # 安全门控（标准 MOBIL）：换道后新后车为跟住本车所需的减速度不得超过 b_safe。
        # 纯几何距离/TTC 不够——换道后本车要跟新车道的车、会被迫减速，而后车无法预判，
        # 实测固定 30 m 间隙在旁车道 80 m 时仍撞 73 帧、净距 −4.97 m。
        closing = float(v[new_follower]) - float(v[veh_id])
        if closing > 0.0 and gap_nf > 1e-6:
            a_nf = -(closing * closing) / (2.0 * gap_nf)   # 新后车所需减速度（负值）
        else:
            a_nf = 0.0
        ttc_ok = (closing <= 0.0) or (gap_nf / max(closing, 1e-6) >= params.ttc_min_lc)
        if gap_nf < params.min_gap_safe or not ttc_ok or (-a_nf) > params.b_safe:
            return MobilDecision(
                veh_id=veh_id, from_lane=from_lane, to_lane=to_lane,
                approved=False, reason="gap_follower",
                old_leader=old_leader, new_leader=new_leader,
                old_follower=old_follower, new_follower=new_follower,
            )

    # 2) 本车加速度变化
    a_old_self = idm_accel_deterministic(
        v[veh_id], x[veh_id],
        None if old_leader is None else x[old_leader],
        None if old_leader is None else v[old_leader],
        v0=_v0(veh_id),
    )
    a_new_self = idm_accel_deterministic(
        v[veh_id], x[veh_id],
        None if new_leader is None else x[new_leader],
        None if new_leader is None else v[new_leader],
        v0=_v0(veh_id),
    )
    gain_self = a_new_self - a_old_self

    # 3) 新后车加速度变化与安全准则（核心安全检查）
    if new_follower is not None:
        a_old_nf = idm_accel_deterministic(
            v[new_follower], x[new_follower],
            None if new_leader is None else x[new_leader],
            None if new_leader is None else v[new_leader],
            v0=_v0(new_follower),
        )
        a_new_nf = idm_accel_deterministic(
            v[new_follower], x[new_follower],
            x[veh_id], v[veh_id],
            v0=_v0(new_follower),
        )
        gain_nf = a_new_nf - a_old_nf
    else:
        a_new_nf = 0.0
        gain_nf = 0.0

    # 4) 旧后车加速度变化
    if old_follower is not None:
        a_old_of = idm_accel_deterministic(
            v[old_follower], x[old_follower],
            x[veh_id], v[veh_id],
            v0=_v0(old_follower),
        )
        a_new_of = idm_accel_deterministic(
            v[old_follower], x[old_follower],
            None if old_leader is None else x[old_leader],
            None if old_leader is None else v[old_leader],
            v0=_v0(old_follower),
        )
        gain_of = a_new_of - a_old_of
    else:
        gain_of = 0.0

    gain_other = gain_nf + gain_of
    incentive = gain_self + params.p * gain_other

    # 安全准则：a_new_follower < -b_safe -> 拒绝
    if new_follower is not None and a_new_nf < -params.b_safe:
        return MobilDecision(
            veh_id=veh_id, from_lane=from_lane, to_lane=to_lane,
            approved=False, reason="safety_veto",
            gain_self=gain_self, gain_other=gain_other, incentive=incentive,
            a_old_self=a_old_self, a_new_self=a_new_self, a_new_follower=a_new_nf,
            old_leader=old_leader, new_leader=new_leader,
            old_follower=old_follower, new_follower=new_follower,
        )

    # 激励准则：gain_self + p * gain_other < a_th -> 拒绝
    if incentive < params.a_th:
        return MobilDecision(
            veh_id=veh_id, from_lane=from_lane, to_lane=to_lane,
            approved=False, reason="incentive",
            gain_self=gain_self, gain_other=gain_other, incentive=incentive,
            a_old_self=a_old_self, a_new_self=a_new_self, a_new_follower=a_new_nf,
            old_leader=old_leader, new_leader=new_leader,
            old_follower=old_follower, new_follower=new_follower,
        )

    return MobilDecision(
        veh_id=veh_id, from_lane=from_lane, to_lane=to_lane,
        approved=True, reason="approved",
        gain_self=gain_self, gain_other=gain_other, incentive=incentive,
        a_old_self=a_old_self, a_new_self=a_new_self, a_new_follower=a_new_nf,
        old_leader=old_leader, new_leader=new_leader,
        old_follower=old_follower, new_follower=new_follower,
    )


def _gap(dx, period):
    """净间距（中心距减车长）。环形时中心距取模长；period=None 时与旧版逐位相同。"""
    if period is None:
        return float(dx - P.L)
    return float((dx % period) - P.L)


def decide_vehicle_lane_change(
    veh_id: int,
    t: float,
    x: np.ndarray,
    v: np.ndarray,
    lane: np.ndarray,
    n_lanes: int,
    lane_index,
    lc_active: np.ndarray,
    cooldown_until: np.ndarray,
    params: MobilParams = MobilParams(),
    v0_arr: Optional[np.ndarray] = None,
    last_from_lane: Optional[np.ndarray] = None,
    last_lc_start: Optional[np.ndarray] = None,
    period: Optional[float] = None,
) -> Optional[MobilDecision]:
    """为单辆车评估所有相邻车道，返回最优获批决策（无获批时返回 None）。"""
    if bool(lc_active[veh_id]):
        return None
    if t < float(cooldown_until[veh_id]) - 1e-12:
        return None

    cur_lane = int(lane[veh_id])
    # 对称确定性遍历邻道，避免对称空车道下所有车总是偏向同一侧
    if veh_id % 2 == 0:
        candidates = [cur_lane - 1, cur_lane + 1]
    else:
        candidates = [cur_lane + 1, cur_lane - 1]
    candidates = [c for c in candidates if 0 <= c < n_lanes]

    best: Optional[MobilDecision] = None
    for cand in candidates:
        # 防 10 s 内原路来回切（乒乓换道，M8）
        if (
            params.ping_pong_window > 0.0
            and last_from_lane is not None
            and last_lc_start is not None
            and int(last_from_lane[veh_id]) == cand
            and (t - float(last_lc_start[veh_id])) < params.ping_pong_window - 1e-12
        ):
            continue
        dec = evaluate_candidate_lane(
            veh_id=veh_id,
            from_lane=cur_lane,
            to_lane=cand,
            x=x,
            v=v,
            lane_index=lane_index,
            params=params,
            v0_arr=v0_arr,
            # 物理安全检查必须用真实坐标：effective 坐标会把换道过渡期的车
            # 挪到偏移位置，导致准入看不到真实后车（实测放到净距 −4.1 m、
            # TTC −1.5 s 的车通过检查）。
            use_effective=False,
            period=period,
        )
        if dec.approved:
            if best is None or dec.incentive > best.incentive + 1e-12:
                best = dec
    return best


def _can_reuse_index(idx, planned_extra, x, lane, n_lanes, period) -> bool:
    """步初索引可替代规划视图的充要检查（全部满足才复用）。"""
    if any(planned_extra.values()):
        return False                       # 有过渡车：规划视图含附加车，必须重建
    if int(getattr(idx, "n_lanes", -1)) != int(n_lanes):
        return False
    _p = None if period is None else float(period)
    if getattr(idx, "period", "missing") != _p:
        return False
    if not (idx.x is x or np.array_equal(idx.x, np.asarray(x, dtype=float))):
        return False
    if not np.array_equal(idx.lane, np.asarray(lane, dtype=int)):
        return False
    # 步初索引自身也不得带附加车（effective 必须就是 primary 本身）
    for l_id in range(int(n_lanes)):
        if idx.effective[l_id] is not idx.primary[l_id]:
            return False
    return True


def decide_step_lane_changes(
    t: float,
    x: np.ndarray,
    v: np.ndarray,
    lane: np.ndarray,
    n_lanes: int,
    lc_active: np.ndarray,
    lc_to: np.ndarray,
    cooldown_until: np.ndarray,
    build_index_fn,
    params: MobilParams = MobilParams(),
    fixed_vehicles: Sequence[int] = (0,),
    v0_arr: Optional[np.ndarray] = None,
    last_from_lane: Optional[np.ndarray] = None,
    last_lc_start: Optional[np.ndarray] = None,
    dry_run: bool = False,
    period: Optional[float] = None,
    base_index=None,
    _no_fast: bool = False,
) -> List[MobilDecision]:
    """整步 MOBIL 决策调度。

    - 按车辆纵向位置从下游到上游依次评估（先头车后尾车）。
    - 非 dry_run 模式下，每批准一辆车换道，立即将其加入目标车道的 planned_extra
      并局部更新索引，防止两车在同一帧切入同一目标空当。
    - dry_run=True（实施顺序第 2 步）：只记录“想换但未执行”的决策，不更新占位。
    """
    if _FAST and not _no_fast:
        # perf（AAD_FAST）：逐位等价的整步加速版本，见 hdm_fast.decide_step_lane_changes_fast
        # （评估只读 primary 视图、先数组精确预筛净距门、获批后按原顺序做占位校验并即时更新）
        import hdm_fast as _hf
        return _hf.decide_step_lane_changes_fast(
            t, x, v, lane, n_lanes, lc_active, lc_to, cooldown_until, build_index_fn, params,
            fixed_vehicles=fixed_vehicles, v0_arr=v0_arr, last_from_lane=last_from_lane,
            last_lc_start=last_lc_start, dry_run=dry_run, period=period, base_index=base_index,
            _orig=_decide_step_orig)
    N = len(x)
    fixed_set = set(fixed_vehicles) if fixed_vehicles else set()

    # 规划视图：将所有正在换道中的车辆加入其目标车道，防止新换道车切入同一位置
    planned_extra: Dict[int, List[int]] = {l_id: [] for l_id in range(n_lanes)}
    for i in range(N):
        if bool(lc_active[i]):
            planned_extra[int(lc_to[i])].append(i)

    # perf（AAD_FAST）：无换道过渡车时 planned_extra 全空，规划视图与步初索引
    # （hdm_core_v3 步骤 1，同一 x/lane/period、effective 无附加车）完全等价，直接复用。
    # 复用条件逐项校验，任一不满足即回退为原样重建。
    if base_index is not None and _can_reuse_index(base_index, planned_extra, x, lane, n_lanes, period):
        planned_index = base_index
    else:
        planned_index = build_index_fn(x, lane, n_lanes=n_lanes, effective_extra=planned_extra, period=period)

    # 按纵向位置降序评估（下游优先）
    eval_order = sorted(range(N), key=lambda idx: (-float(x[idx]), idx))
    decisions: List[MobilDecision] = []

    for veh_id in eval_order:
        if veh_id in fixed_set:
            continue
        dec = decide_vehicle_lane_change(
            veh_id=veh_id,
            t=t,
            x=x,
            v=v,
            lane=lane,
            n_lanes=n_lanes,
            lane_index=planned_index,
            lc_active=lc_active,
            cooldown_until=cooldown_until,
            params=params,
            v0_arr=v0_arr,
            last_from_lane=last_from_lane,
            last_lc_start=last_lc_start,
            period=period,
        )
        if dec is not None and dec.approved:
            # AAD 1.6.0：并发占位硬冲突校验（Gemini r41 方案）。
            # evaluate_candidate_lane 用 use_effective=False 只查 primary 列表，
            # 看不到本帧已由 lc_trigger 批准的车（它们仍在原车道位置）、也看不到
            # 本帧 MOBIL 先前批准的车（planned_extra 只进了 effective 视图）。
            # s202 即 0 道与 2 道两车同帧分别经两条路径并入 1 道、侧碰 4 帧。
            # 这里不改任何查询语义、不动激励与 b_safe，只对目标车道的占位车
            # 做环形距离与 TTC 硬校验；占位集合为空时循环零次执行，逐位等价。
            if not dry_run:
                _blocked = False
                for _j in planned_extra[dec.to_lane]:
                    _rel = float(x[_j]) - float(x[veh_id])
                    if period:
                        _rel = (_rel + period / 2.0) % period - period / 2.0
                    if abs(_rel) < params.min_gap_safe:
                        _blocked = True
                        break
                    if _rel < 0:
                        _closing = float(v[_j]) - float(v[veh_id])
                        if _closing > 0 and (-_rel) / _closing < params.ttc_min_lc:
                            _blocked = True
                            break
                    elif _rel > 0:
                        # 前向分支（GPT r43 指出的漏检）：占位车在前方、本车更快时，
                        # 上面只查「占位车追我」会漏掉「我追占位车」这一类同帧冲突。
                        _closing = float(v[veh_id]) - float(v[_j])
                        if _closing > 0 and _rel / _closing < params.ttc_min_lc:
                            _blocked = True
                            break
                if _blocked:
                    continue
            decisions.append(dec)
            if not dry_run:
                planned_extra[dec.to_lane].append(veh_id)
                planned_index = build_index_fn(x, lane, n_lanes=n_lanes, effective_extra=planned_extra, period=period)
    return decisions


def _decide_step_orig(**kw):
    """原逐车实现（AAD_FAST 回退用）。"""
    return decide_step_lane_changes(_no_fast=True, **kw)


def incentive_only(
    veh_id: int,
    x: np.ndarray,
    v: np.ndarray,
    lane_index,
    from_lane: int,
    to_lane: int,
    p: float = 0.2,
    v0: float = 32.0,
) -> float:
    """只算 MOBIL 激励 `gain_self + p * gain_other`，**不做任何安全判定**。

    2026-12-12 任务 1.6.9（Y3.1-C 方案一）：原 `decide_vehicle_lane_change`
    在算激励之前会因安全判据提前 return，拿不到 incentive 数值。
    本函数供「消息给激励加偏置」的控制器使用；安全闸仍由内核 lc_trigger 执行。
    """
    old_leader = lane_index.get_leader(veh_id, lane_id=from_lane)
    old_follower = lane_index.get_follower(veh_id, lane_id=from_lane)
    new_leader = lane_index.get_leader(veh_id, lane_id=to_lane)
    new_follower = lane_index.get_follower(veh_id, lane_id=to_lane)

    a_old_self = idm_accel_deterministic(
        v[veh_id], x[veh_id],
        None if old_leader is None else x[old_leader],
        None if old_leader is None else v[old_leader], v0=v0)
    a_new_self = idm_accel_deterministic(
        v[veh_id], x[veh_id],
        None if new_leader is None else x[new_leader],
        None if new_leader is None else v[new_leader], v0=v0)
    gain_self = a_new_self - a_old_self

    if new_follower is not None:
        a_old_nf = idm_accel_deterministic(
            v[new_follower], x[new_follower],
            None if new_leader is None else x[new_leader],
            None if new_leader is None else v[new_leader], v0=v0)
        a_new_nf = idm_accel_deterministic(
            v[new_follower], x[new_follower], x[veh_id], v[veh_id], v0=v0)
        gain_nf = a_new_nf - a_old_nf
    else:
        gain_nf = 0.0

    if old_follower is not None:
        a_old_of = idm_accel_deterministic(
            v[old_follower], x[old_follower], x[veh_id], v[veh_id], v0=v0)
        a_new_of = idm_accel_deterministic(
            v[old_follower], x[old_follower],
            None if old_leader is None else x[old_leader],
            None if old_leader is None else v[old_leader], v0=v0)
        gain_of = a_new_of - a_old_of
    else:
        gain_of = 0.0

    return float(gain_self + p * (gain_nf + gain_of))
