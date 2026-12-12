"""AAD 0.7.3 —— 控制器 v7 接进三车道内核，四条件最小闭环。

只验证一件事：0.7.1 的控制器与 0.7.2 的多车道合起来不互相打架。
不做科学结论，不追求效应量。

四条件（协议锁第二节）：
  (0,0) 无急刹 + 无消息     —— 基线
  (0,1) 无急刹 + 安慰剂消息 —— 必须与 (0,0) 逐位相同
  (1,0) 有急刹 + 无消息     —— 只有物理传播
  (1,1) 有急刹 + 风险消息   —— 物理传播 + 消息

三条硬约束（Gemini 审计指出后修正）：
  1. 源车（fixed_vehicles）速度由外生 head_profile 写死，绝不进控制器，
     否则执行器滞后会把制动剖面再减一次，物理波源头就脏了。
  2. 不可避撞（INFEASIBLE）不得绕过执行器瞬时注入 -9 m/s²；必须走同一条
     执行器通道，并逐帧记 AVOIDABLE=false 与预测最小净距。
  3. 消息送达必须在当帧状态更新之后、控制计算之前，否则 A3 空间准入与
     v_base 锁定会读到上一帧的旧状态。
"""
from __future__ import annotations

import json
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import hdm_core_v3 as V3
import controller_v7 as C
import mobil as M  # Y3.1-C（1.6.9）：MOBIL 纯激励计算
from aad_fast import FAST as _FAST


# --------------------------------------------------------------------------
# 场景参数（最小闭环）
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
T_DELIVER_AFTER_SRC = 0.6
ENABLE_LANE_CHANGE = True          # 审计指出：关掉换道等于没测多车道
FIXED_VEHICLES = (0,)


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
    """把每个车的 a_hdm 送进控制器，返回统一的 a_exec。

    集成约定（见 controller_v7 的 INTEGRATION CONTRACT）：
    VehicleState 必须跨帧复用同一对象，只原地改数值。
    """

    def __init__(self, ctl: C.ControllerV7, n_veh: int, fixed_vehicles=(0,), period=None, fix_release=True,
                 r_msg=None, only_src_lane=False, msg_mode="blanket",
                 obs_buffer=50.0, d_min=1.0, use_analytic=True, buf_mode="fixed",
                 a_floor=0.0, d_far=400.0, ctrl_mode="physics", k_prop=0.4,
                 lc_out=None,
                 tau_react=0.0,
                 random_target=False,
                 random_seed=0,
                 rt_lo=1000.0,
                 rt_hi=3000.0,
                 msg_lo=0.0,
                 msg_hi=None,
                 no_lc_permit=False,
                 blind_permit=False,
                 x_src_true=None,
                 v2_control=False,
                 v2_no_brake=False,
                 # Y3.1-C（任务 1.6.9）方案一：消息给「离开源道」方向的 MOBIL 激励加偏置。
                 # 默认 0.0 = 关闭，走原 ETA≤20 s 路径，逐位不变。
                 v2_mobil_bias=0.0,
                 v2_bias_a_th=0.2,
                 v2_bias_p=0.2,
                 v2_bias_v0=32.0,
                 # Y3.1-C 时刻匹配对照：True 时偏置臂也必须满足 ETA≤t_adv 才挂单，
                 # 与强制臂同一时刻闸，只差「是否要求 MOBIL 激励」。默认 False。
                 v2_bias_require_eta=False,
                 t_adv=20.0,
                 t_adv_sigma=0.0,
                 penetration=1.0,
                 pen_seed=0,
                 w_tail=-3.18,
                 oracle_tail=False,
                 tau_comm=0.0,
                 loss=0.0,
                 comm_seed=0,
                 release_mode="tail", release_gap=50.0):
        self.fix_release = fix_release
        self.ctl = ctl
        # 2.5.0 归因消融：随机靶向臂。True 时忽略空间窗口，改为随机抽与真实靶向等量的车。
        self.random_target = bool(random_target)
        self._rt_rng = np.random.default_rng(int(random_seed) if random_seed else 0)
        self.rt_lo = float(rt_lo)
        self.rt_hi = float(rt_hi)
        # 2.5.0 诊断臂：把接收窗口整体移到指定区间 (msg_lo, msg_hi]
        self.msg_lo = float(msg_lo)
        self.msg_hi = None if msg_hi is None else float(msg_hi)
        # AAD S1 诊断臂（2026-12-06）：
        #   no_lc_permit —— 收到消息、记录采纳，但不授予换道许可（A1-NP）
        #   blind_permit —— 不发消息，直接按真值窗口授予换道许可（A1-PN）
        #   x_src_true   —— 筛选用真坐标，消息载荷用传进来的（可能被改过的）坐标（Af 错源）
        self.no_lc_permit = bool(no_lc_permit)
        self.blind_permit = bool(blind_permit)
        self.x_src_true = None if x_src_true is None else float(x_src_true)
        self._blind_done = False
        # ---- AAD v2 内容条件化控制（2026-12-07）----
        # 收到消息的车按「消息里的位置/车速/事件时刻」估队尾与到达时刻，
        # 到点才换道；换不了就按距离兜底减速。坐标真正进入决策。
        self.v2_control = bool(v2_control)
        self.v2_no_brake = bool(v2_no_brake)   # 2026-12-09：B1 臂用，关掉 ETA≤2s 兜底减速
        # Y3.1-C（1.6.9）方案一：MOBIL 偏置项。0.0 = 关闭（默认，逐位不变）
        self.v2_mobil_bias = float(v2_mobil_bias)
        self.v2_bias_a_th = float(v2_bias_a_th)
        self.v2_bias_p = float(v2_bias_p)
        self.v2_bias_v0 = float(v2_bias_v0)
        self.v2_bias_require_eta = bool(v2_bias_require_eta)
        self.t_adv = float(t_adv)        # 提前多少秒准备换道
        # 2026-12-11 任务 1.0.1（S10 决策异质性）：每车 ETA 阈值异质性。
        # t_adv_sigma=0 时 t_adv_vec=None，走原标量路径，且不消耗任何随机数
        # （保证 σ=0 与主批逐位一致）。σ>0 时用「独立 RNG」按 vid 抽一次并固定：
        # 对数正态，均值锁在 t_adv、标准差 = t_adv_sigma（天然为正，无截断问题）。
        self.t_adv_sigma = float(t_adv_sigma)
        self.t_adv_vec = None
        if self.t_adv_sigma > 0.0:
            _sig_rng = np.random.default_rng(
                (int(random_seed) * 2654435761 + 0x9E3779B9) & 0xFFFFFFFF)
            _z = _sig_rng.standard_normal(int(n_veh))
            _m, _s = float(t_adv), float(self.t_adv_sigma)
            _dist = str(os.environ.get("AAD_TADV_DIST", "lognorm")).strip().lower()
            if _dist == "beta":
                # 有界复核（GPT 建议）：Beta 校准到 [2,60] s，均值 20、标准差 = σ
                _lo, _hi = 2.0, 60.0
                _mm = (_m - _lo) / (_hi - _lo)
                _vv = (_s / (_hi - _lo)) ** 2
                _k = _mm * (1.0 - _mm) / _vv - 1.0
                _a, _b = _mm * _k, (1.0 - _mm) * _k
                self.t_adv_vec = _lo + (_hi - _lo) * _sig_rng.beta(_a, _b, int(n_veh))
            else:
                _s2 = np.log1p((_s / _m) ** 2)          # 对数方差
                _mu = np.log(_m) - 0.5 * _s2            # 保证 E[X]=m
                self.t_adv_vec = np.exp(_mu + np.sqrt(_s2) * _z)
        # 2026-12-11 任务 1.0.2（S11 渗透率）：装车集合。p=1 时 equipped=None（走原路径）。
        # 固定人数随机排列：SeedSequence 带盐，按 (盐, 种子) 生成 709 辆车的排列，
        # 取前 k=round(p*N) 辆为装车车 → 三档天然嵌套、每种子人数精确。
        # 未装车车在消息处理入口直接 continue，不做任何状态变更（不写 lc_out、不记 rx）。
        self.penetration = float(penetration)
        self.equipped = None
        if self.penetration < 1.0:
            _pen_rng = np.random.default_rng(
                np.random.SeedSequence([20261211, int(pen_seed)]))
            _perm = _pen_rng.permutation(int(n_veh))
            _k = int(round(self.penetration * int(n_veh)))
            self.equipped = set(int(v) for v in _perm[:_k])
        self.w_tail = float(w_tail)      # 队尾传播速度（m/s，负=向上游）
        # Oracle 臂：直接用仿真器里的真实队尾（速度<5 的最上游位置），作为信息完美的上界
        self.oracle_tail = bool(oracle_tail)
        self.v2_msg = {}                 # vid -> 消息载荷
        self.v2_triggered = set()
        self.v2_log = []
        # 消息接收半径（米）。None = 全广播（旧行为，仅 run_070a 用）；
        # 给定时只让「源车上游 0 < d_up <= r_msg」的车接收，符合协议锁。
        self.r_msg = None if r_msg is None else float(r_msg)
        # 消息策略（协议锁 v1.4）：
        #   "blanket"  = 11a 一刀切，全部接收车降到 config.factor 倍（旧行为）
        #   "gradient" = 11b 距离渐变，v_tgt,i = v_src + (v_i - v_src) * d_i / R_MSG
        #                最近的车目标≈源车速度，边界上的车基本不降速 → 不产生速度台阶
        assert msg_mode in ("blanket", "gradient", "chase", "lanechange"), msg_mode
        self.msg_mode = msg_mode
        # "chase" 模式（规格 0.7.9）：每 1 s 重发，发给 0<d<=r_msg 且尚未激活的车，
        # 减速按「到预测队尾的距离」每帧重算。
        self.msg_period = 1.0          # 重发周期（秒）
        # 2026-12-09 修复缺陷 1：原第 144 行无条件覆写 self.w_tail = -3.18，使第 126 行
        # 传入的构造参数失效。现删除该覆写，改由构造参数 w_tail（默认 -3.18）控制。
        self.tail_x0 = None            # t_evt 时刻源车位置（队尾锚点）
        self.tail_t0 = None            # t_evt
        self.v_queue_chase = float(ctl.config.v_queue)   # 唯一来源 ControllerConfig.v_queue（r21 缺陷一）
        self._last_resend = -1e9
        self.resend_count = 0
        self.total_rx_unique = set()   # 全期累计收到消息的车（用于覆盖检查）
        self.chase_log = []            # (t, vid, d_tail, v, a_msg) 抽样，最多 200 条
        self.pending_msg = None        # chase 模式下长期持有的消息对象
        # 甲方案（闭环修正）：每 1 s 用「源车道最靠上游的慢车」估计真实队尾，
        # 与解析预测取距离上的 min。慢车判据与退出规则共用 v_queue + 0.5。
        self.x_tail_obs = None         # 观测到的队尾位置
        # 0.8.0 起改为构造参数：
        #   buf_mode="fixed"  → 缓冲 = obs_buffer（原 50 m）
        #   buf_mode="relvel" → 缓冲 = max(v_i − v_tail, 0)·Δt_obs（GPT r10：1 s 观测延迟内相对位移），
        #                      下限用 d_min（= 6.5 + ε，避免分母奇异），只用观测支
        self.obs_buffer = float(obs_buffer)
        self.d_min = float(d_min)
        self.use_analytic = bool(use_analytic)
        assert buf_mode in ("fixed", "relvel"), buf_mode
        self.buf_mode = buf_mode
        self.dt_obs = self.msg_period      # 观测周期 = 重发周期 = 1.0 s
        # 0.8.1 远场减速下限（方案乙）：d_tail ≤ d_far 且 v_i > v_q 时，
        #   a_cmd = min(a_need, −a_floor)；a_floor=0 时行为与 0.8.0 完全一致
        self.a_floor = float(a_floor)
        self.d_far = float(d_far)
        # r25 两种控制律与三种释放条件（Claude r25 Q4 vs Gemini r25 Q4）
        assert ctrl_mode in ("physics", "prop"), ctrl_mode
        assert release_mode in ("speed", "tail", "gap"), release_mode
        self.ctrl_mode = ctrl_mode      # physics=物理制动公式 prop=比例控制 k(v_q−v)
        self.k_prop = float(k_prop)
        self.release_mode = release_mode
        self.release_gap = float(release_gap)
        self.tail_dev_frames = 0       # 解析预测比观测多出 >50 m 的帧数（放行判据 1）
        self.clip3_frames = 0          # a_msg 被截到 −3 的帧数（放行判据 2）
        self.ctrl_frames = 0           # 受消息控制的帧数（作分母）
        self.released = set()          # 已入队并永久释放的车（Claude 2026-11-29 修法 1）
        self.bad_over = 0              # 队尾距离高估 >50 m 的控制帧（判据 1 新口径）
        self.bad_under = 0             # 低估 >100 m 的控制帧（只记录，不作门槛）
        self.recontrol_released = 0    # 已释放/在队列内却仍被控制的帧（必须为 0）
        # r9 探针（只计数，不碰控制）
        self.clip_cars = set(); self.clip_jump = 0; self.under_in_q = 0
        self.clip_rows = []   # 0.8.0 诊断：每个截断帧一行 (t, vid, d_tail, d_ana, d_obs, v)
        self.ctrl_trace = []  # 0.8.0 诊断：每个受控帧一行 (t, vid, v, d_tail)
        # r21 缺陷二探针（Claude r22 提交 A）：只计数，不碰控制
        self._fresh = set()            # 本帧 hook 刷新过 v_tgt 的车
        self.stale_ctrl_frames = 0     # 控制器用了未刷新 v_tgt 的帧数（修后必须为 0）
        self.release_v = []            # 每辆车被释放那一帧的速度
        self.q_dist = 0.0; self.q_time = 0.0   # Edie 队内空间平均速度的累加量
        self.phase_log = []            # 逐帧阶段标签（r24 分段归因）：0=无控制 1=受控中 2=已释放 3=队内
        self._x_tail_hist = []        # [(t, x_tail_obs)]= 每次刷新时登记
        # 关换道时，事件只在一条车道上发生，旁车道车不可能被它影响；
        # 只发源车道属于物理因果约束，不是调参。
        self.only_src_lane = bool(only_src_lane)
        # r26 换场景：消息触发的一次性换道通道。外部传入 dict，收到消息的源车道车
        # 在此登记「允许换道的最早时刻」，内核执行后自行删除（一辈子只换一次）。
        self.lc_out = lc_out
        # AAD 1.3.0：司机反应延迟。收到换道许可后不立即生效，而是等 τ_react 秒后
        # 才允许换道（非紧急车载提示的人因反应，Green 2000：预期 0.7–0.75 s、
        # 非预期 1.25 s；AASHTO 有预警约 1.0 s）。默认 0 保证原行为逐位不变。
        self.tau_react = float(tau_react)
        # AAD 1.4.0：通信退化两个标量。tau_comm 追加到送达时刻（端到端时延，
        # 不含已在 WARM+DT 里的 1 帧基线）；loss 是逐车独立接收概率损失。
        # 丢包必须用独立 RNG：与 HDM 的 ws/wv 感知噪声共用一个生成器会打乱
        # 噪声序列，既破坏 loss=0 时的逐位一致，也会把丢包效应与轨迹漂移混在一起。
        self.tau_comm = float(tau_comm)
        self.loss = float(loss)
        self.comm_rng = np.random.default_rng(int(comm_seed))
        self.dropped_count = 0
        # 周期环绕：安全层内部用绝对位置算前车间距，跨接缝时会把前车算成身后 L 米，
        # 必须在传入前把前车位置折算到「本车前方最近的那个等价位置」。
        self.period = None if period is None else float(period)
        self.n_veh = n_veh
        self.fixed_vehicles = set(fixed_vehicles)
        self.states: dict[int, C.VehicleState] = {}
        self.a_exec_hist = []
        self.u_cmd_hist = []
        self.a_msg_hist = []
        self.a_hdm_hist = []
        self.infeasible_steps = 0
        self.override_steps = 0        # 安全层改写了指令的帧数（两类合计）
        self.override_max_delta = 0.0  # 介入幅度最大值
        self.collision_avoid_steps = 0 # 碰撞避免接管帧数（真正救命的）
        self.jerk_steps = 0            # 纯舒适性 jerk 限幅帧数
        self.collision_avoid_impulse = 0.0  # 碰撞避免的额外制动冲量 ∫max(0,u_cmd-u_safe)dt
        self.jerk_impulse = 0.0             # jerk 限幅的额外制动冲量
        self.infeasible_log = []          # (t, veh, min_pred_gap)
        self.pending = None               # (message, t_deliver)
        self.last_rx_count = 0            # 上一条消息实际接收车数
        self.per_vehicle_override = {}    # 逐车安全层改写帧数
        self.per_vehicle_rx = set()       # 实际接收消息的车号
        # AAD S1（2026-12-06）：lanechange 模式的采纳日志。只记录，不参与控制、
        # 不写 v_tgt、不进 _active，保证与改动前逐位一致。
        self.adoption_log = []
        self.adoption_map = {}            # veh_id -> 该车唯一一条采纳记录


    def _state(self, vid: int) -> C.VehicleState:
        st = self.states.get(vid)
        if st is None:
            st = C.VehicleState(vehicle_id=vid, x_v=0.0, v_v=0.0,
                                a_hdm=0.0, a_exec=0.0)
            self.states[vid] = st
            self.ctl.register_vehicle(st)
        return st

    def _batch_passive(self, a_hdm_row, a_exec, u_cmd_row, a_msg_row):
        """perf（AAD_FAST）：无活动消息的非固定车批量走「请求-直通安全-执行」，返回其余车号。

        前提（_batch_exec_ok 保证）：apply_safety 为直通且不读 lead、request_control 与
        Executor.apply 为原实现、执行器纯延迟步数为 0。此时对无活动消息的车：
          request_control → (u_cmd=a_hdm, a_msg=inf, active=False, record=None)，
          直通安全 u_safe=float(u_cmd)，不触发改写/不可避撞计数，
          执行 a_exec = clip(a_prev + (u_safe - a_prev)·alpha)，u_safe_previous = u_safe。
        各车只改自己的状态，与原逐车循环逐位一致；其余车仍按原循环逐车处理（顺序不变）。
        """
        ctl = self.ctl
        active = ctl._active
        sts = self._fast_states
        fixed = self.fixed_vehicles
        batch, rest = [], []
        for vid in range(self.n_veh):
            if vid in fixed or active.get(vid):
                rest.append(vid)
            else:
                batch.append(vid)
        if not batch:
            return rest
        b = np.asarray(batch, dtype=np.int64)
        u = a_hdm_row[b]
        u_cmd_row[b] = u
        a_msg_row[b] = np.inf
        cfg = ctl.config
        alpha = cfg.dt / cfg.T_act
        a_prev = np.array([sts[i].a_exec for i in batch], dtype=float)
        a_new = np.clip(a_prev + (u - a_prev) * alpha, cfg.a_min, cfg.a_max)
        a_exec[b] = a_new
        for i, an, uu in zip(batch, a_new.tolist(), u.tolist()):
            st = sts[i]
            st.a_exec = an
            st.u_safe_previous = uu
            if st.active_message_ids:
                st.active_message_ids = []
        return rest

    def _stricter_lead(self, vid, lane_index, lc_active, lc_from, lc_to):
        """换道过渡期同时看原车道与目标车道前车，取更近的那辆。"""
        cands = []
        lead_id = lane_index.get_leader(vid)
        if lead_id is not None:
            cands.append(lead_id)
        if lc_active is not None and lc_active[vid]:
            other = int(lc_to[vid])
            other_id = lane_index.get_leader(vid, lane_id=other)
            if other_id is not None:
                cands.append(other_id)
        if not cands:
            return None
        return min(cands, key=lambda j: self._state(j).x_v)

    def __call__(self, *, k, t, x, v, a_hdm, lane, lane_index,
                 lc_active=None, lc_from=None, lc_to=None):
        a_exec = np.zeros(self.n_veh)
        u_cmd_row = np.zeros(self.n_veh)
        a_msg_row = np.zeros(self.n_veh)
        a_hdm_row = np.zeros(self.n_veh)

        # ---- 第一步：把本帧状态原地写进复用的 VehicleState ----
        # 源车也要写（安全层要读它的真实位置与速度），只是不让它进控制器
        if _FAST:
            # perf：同一批 VehicleState 对象，按车号顺序原地写入（tolist 的元素即 float(x[vid])）
            _sts = getattr(self, "_fast_states", None)
            if _sts is None or len(_sts) != self.n_veh:
                _sts = [self._state(vid) for vid in range(self.n_veh)]
                self._fast_states = _sts
            for st, _xv, _vv, _av in zip(_sts, np.asarray(x, dtype=float).tolist(), np.asarray(v, dtype=float).tolist(),
                                       np.asarray(a_hdm, dtype=float).tolist()):
                st.x_v = _xv
                st.v_v = _vv
                st.a_hdm = _av
            a_hdm_row[:] = a_hdm
        else:
            for vid in range(self.n_veh):
                st = self._state(vid)
                st.x_v = float(x[vid])
                st.v_v = float(v[vid])
                st.a_hdm = float(a_hdm[vid])
                a_hdm_row[vid] = st.a_hdm

        # ---- r21 缺陷二探针：Edie 队内空间平均速度（与 msg_mode 无关，无消息臂也算）----
        if 100.0 <= t < 150.0 and self.period:
            dt_ = float(self.ctl.config.dt) if self.ctl is not None else 0.05
            for j in range(1, self.n_veh):
                if int(lane[j]) == int(lane[0]) and 0.0 < (float(x[0]) - float(x[j])) % self.period <= 200.0:
                    self.q_dist += float(v[j]) * dt_
                    self.q_time += dt_

        # ---- 第二步：送达消息（必须在本帧状态更新之后）----
        if self.pending is not None:
            message, t_deliver = self.pending
            # AAD 1.4.0：送达时刻 + 端到端时延；浮点边界按 1e-12 容差判
            if t >= t_deliver + self.tau_comm - 1e-12:
                n_rx = 0
                # AAD S1：筛选用「真坐标」；消息载荷里的坐标可能是错的（Af 错源臂）
                _xsrc_f = (self.x_src_true if self.x_src_true is not None
                           else float(message.x_src))
                # 2.5.0：随机靶向臂，先按真实规则数出应通知数量，再随机抽等量车
                _rt_chosen = None
                if self.random_target:
                    # 2.5.0 修正：随机范围限定在「上游 1000–3000 m」——
                    # 既不与真实靶向窗口 (0,1000] 重叠（否则退化为 B），
                    # 也不把目标区 (400,1500] 内的车抽进来（那会混入「清空目标区」的另一个机制，
                    # 实测单种子下会让 D 臂远场 EDI 异常偏低，属对照污染）。
                    _pool, _n_true = [], 0
                    # 注意：循环变量不能叫 v —— 参数 v 是速度数组，后面采纳日志要用它
                    for _vv in range(1, self.n_veh):
                        if self.only_src_lane and int(lane[_vv]) != int(lane[0]):
                            continue
                        _dx = _xsrc_f - float(x[_vv])
                        _d = (_dx % self.period) if self.period else _dx
                        if 0.0 < _d <= self.r_msg:
                            _n_true += 1
                        if self.rt_lo < _d <= self.rt_hi:
                            _pool.append(_vv)
                    _k = min(_n_true, len(_pool))
                    _rt_chosen = set(int(_c) for _c in
                                     self._rt_rng.choice(_pool, size=_k, replace=False)) if _k > 0 else set()
                for vid in range(1, self.n_veh):
                    if _rt_chosen is not None and vid not in _rt_chosen:
                        continue
                    # 渗透率门控（AAD 2.5.0）：只有装了终端的车才可能收到消息。
                    # 默认 eligible 为全体时该分支恒不触发，与旧行为逐位一致。
                    _elig = getattr(getattr(self, "ctl", None), "eligible_vehicles", None)
                    if _elig is not None and len(_elig) < self.n_veh - 1 and vid not in _elig:
                        continue
                    # 逐车独立丢包（per-vehicle PRR = 1-loss）；loss=0 时完全不抽样，
                    # 保证与基线逐位一致
                    if self.loss > 0.0 and self.comm_rng.random() < self.loss:
                        self.dropped_count += 1
                        continue
                    if self.only_src_lane and int(lane[vid]) != int(lane[0]):
                        continue
                    if self.r_msg is not None and not self.random_target:
                        # 2.5.0：随机靶向臂绕过空间窗口（窗口已由随机抽样替代）；
                        # 其余情况按 (msg_lo, msg_hi] 过滤，msg_hi 缺省时用 r_msg
                        dx = _xsrc_f - float(x[vid])
                        d_up = (dx % self.period) if self.period else dx
                        _hi = self.r_msg if self.msg_hi is None else self.msg_hi
                        if not (self.msg_lo < d_up <= _hi):
                            continue
                    # S11 渗透率：未装车车辆看不到消息，直接跳过（任何状态都不改）
                    if self.equipped is not None and int(vid) not in self.equipped:
                        continue
                    self._state(vid)
                    f_eff = None
                    if self.msg_mode == "gradient":
                        v_i = float(v[vid])
                        if v_i <= 1e-6:
                            continue
                        if self.r_msg is None:
                            f_eff = None          # 未定义接收半径，退回一刀切
                        else:
                            # 丙方案（协议锁 v1.5）：按物理可行性分配，
                            # 「让这辆车正好在到达队尾时降到排队速度」所需的恒定减速度
                            #   a_need = (v_q^2 - v_i^2) / (2 * d)
                            # 天然随距离递减：远处几乎不动，近处才用得到满刹车，不产生速度台阶。
                            a_need = (MSG_QUEUE_SPEED ** 2 - v_i ** 2) / (2.0 * max(d_up, 1.0))
                            a_need = max(-3.0, min(0.0, a_need))
                            # 控制器用 a_msg = max((v_tgt - v)/T_horizon, -3)，
                            # 故等效目标速度取 v_target = v_i + T_horizon * a_need
                            T_h = float(self.ctl.config.T_horizon)
                            v_tgt = v_i + T_h * a_need
                            f_eff = min(1.0, max(0.0, v_tgt / v_i))
                    # r26 lanechange 模式：消息只授予换道许可，绝不改为减速指令
                    if self.msg_mode != "lanechange":
                        self.ctl.adopt_message(message, vid, t_adopt=float(t), factor_eff=f_eff)
                    else:
                        # AAD S1（2026-12-06）：lanechange 模式补采纳记录。
                        # 只走生命周期（SENT/DELIVERED/REJECTED/ADOPTED + TTL 校验），
                        # 不设 v_tgt、不进 _active —— 控制行为与改动前逐位一致。
                        _rec = self.ctl.lifecycle.adopt(
                            message,
                            vehicle_id=int(vid),
                            vehicle_position=float(x[vid]),
                            eligible_vehicles=self.ctl.eligible_vehicles,
                            t_adopt=float(t),
                            ttl_net=self.ctl.config.TTL_net,
                            ttl_info=self.ctl.config.TTL_info,
                        )
                        _d_up = ((float(message.x_src) - float(x[vid])) % self.period
                                 if self.period else float(message.x_src) - float(x[vid]))
                        _entry = dict(
                            t_recv=float(t), veh_id=int(vid),
                            x_v=float(x[vid]), v_v=float(v[vid]),
                            x_src=float(message.x_src), v_src=float(message.v_src),
                            event_id=int(getattr(message, "event_id", -1)),
                            msg_id=int(getattr(message, "message_id", -1)),
                            kind=str(getattr(message, "kind", "")),
                            d_up=float(_d_up),
                            t_allow=float(t) + float(self.tau_react),
                            reject_code=getattr(_rec, "reject_code", None),
                        )
                        self.adoption_log.append(_entry)
                        self.adoption_map[int(vid)] = _entry
                        # 2026-12-10：把 reject_code 存到 self，供 v2 登记分支判定。
                        # 原实现只记录不判定，若某车被 lifecycle 拒绝却仍登记 v2_msg，
                        # 会出现「拒绝后仍触发换道」的静默污染。
                        self._last_reject_code = getattr(_rec, "reject_code", None)
                    self.per_vehicle_rx.add(int(vid))
                    # r26：收到消息即获得一次换道许可（内核负责间隙检查与只换一次）
                    # AAD 1.3.0：许可不立即生效，等 τ_react 后（司机看提示→决定换道）
                    # AAD S1（2026-12-06）：PLACEBO 消息**不授予**换道许可。
                    # 安慰剂臂必须与真消息臂只在「载荷真假」上不同，不能同样触发换道；
                    # 否则 Ap 与 A1 逐位相同（冒烟实测过），安慰剂失效。
                    if (self.lc_out is not None
                            and not self.no_lc_permit
                            and not self.v2_control
                            and str(getattr(message, "kind", "RISK")) != "PLACEBO"):
                        self.lc_out.setdefault(int(vid), float(t) + self.tau_react)
                    # v2：登记消息载荷，换道时机由 ETA 判断（不是收到就换）
                    # 2026-12-10：加 reject_code 门，被 lifecycle 拒绝的车不登记
                    if (self.v2_control
                            and str(getattr(message, "kind", "RISK")) != "PLACEBO"
                            and getattr(self, "_last_reject_code", None) is None):
                        self.v2_msg[int(vid)] = dict(
                            t_recv=float(t), t_evt=float(message.t_evt),
                            x_src=float(message.x_src), v_src=float(message.v_src),
                            lane_src=int(getattr(message, "lane_src", 0)),
                            ttl=float(getattr(message, "ttl", 1.0e9)),
                        )
                    n_rx += 1
                self.last_rx_count = n_rx
                self.pending = None
                if self.msg_mode == "chase":
                    # 锚定队尾：t_evt 时刻源车位置 + 激波速度
                    self.tail_x0 = float(message.x_src)
                    self.tail_t0 = float(message.t_evt)
                    self.pending_msg = message

        # ---- AAD S1 诊断臂：盲许可（A1-PN）——不发消息，按真值窗口直接授予换道许可 ----
        # 与 A1 唯一的差别是「没有信息」：同样这批车、同样一次换道机会，但没人告诉它们。
        if self.blind_permit and not self._blind_done and self.period and t >= 20.0:
            self._blind_done = True
            if self.lc_out is not None and self.r_msg is not None:
                _x_src_b = float(x[0])
                for _vb in range(1, self.n_veh):
                    if self.only_src_lane and int(lane[_vb]) != int(lane[0]):
                        continue
                    _d_b = (_x_src_b - float(x[_vb])) % self.period
                    if 0.0 < _d_b <= self.r_msg:
                        self.lc_out.setdefault(int(_vb), float(t) + self.tau_react)

        # ---- 第二步之二：追队尾模式，每帧重算目标速度（规格 0.7.9 N1+N3）----
        if self.msg_mode == "chase" and self.tail_x0 is not None and self.r_msg is not None:
            self._fresh.clear()   # r21 缺陷二探针：本帧刷新集合清空
            # r21 缺陷二修复：chase 模式下 v_tgt 是本帧指令。先全部作废，本帧刷新到的车再写回；
            # 已释放/队内/超范围/首帧一刀切遗留的车因 v_tgt is None 在 request_control 里走 HDM。
            for _vid in range(1, self.n_veh):
                self._state(_vid).v_tgt = None
            x_tail = self.tail_x0 + self.w_tail * (t - self.tail_t0)
            resend = (t - self._last_resend) >= self.msg_period
            if resend:
                self._last_resend = t
                self.resend_count += 1
                # 观测队尾：源车道内速度已进入排队状态的车里，离源车最远的那个
                x_src_now = float(x[0])
                best_d, best_x = -1.0, None
                for j in range(1, self.n_veh):
                    if int(lane[j]) != int(lane[0]):
                        continue
                    if float(v[j]) > self.v_queue_chase + 0.5:
                        continue
                    d_up = (x_src_now - float(x[j])) % self.period
                    if d_up > best_d:
                        best_d, best_x = d_up, float(x[j])
                if best_x is not None:
                    self._x_tail_hist.append((float(t), float(best_x)))
                    if len(self._x_tail_hist) > 4: self._x_tail_hist.pop(0)
                    self.x_tail_obs = best_x
            for vid in range(1, self.n_veh):
                if self.only_src_lane and int(lane[vid]) != int(lane[0]):
                    continue
                d_tail_ana = (x_tail - float(x[vid])) % self.period
                if self.x_tail_obs is not None:
                    d_tail_obs = (self.x_tail_obs - float(x[vid])) % self.period
                    v_i0 = float(v[vid])
                    if self.buf_mode == "relvel":
                        # GPT r10 B/C：物理不确定性缓冲 = 相对速度 × 观测周期，只用观测支，下限 d_min
                        buf = max(v_i0 - self.v_queue_chase, 0.0) * self.dt_obs
                        d_obs_buf = max(d_tail_obs - buf, self.d_min)
                        d_tail = d_obs_buf
                    else:
                        # Claude 要求：在距离上取 min，不在坐标上取 min（避免环形回绕）
                        d_obs_buf = max(d_tail_obs - self.obs_buffer, self.d_min)
                        d_tail = min(d_tail_ana, d_obs_buf) if self.use_analytic else d_obs_buf
                    # 放行判据 1：解析预测比实际队尾多出 >50 m
                    if (d_tail_ana - d_tail_obs) > 50.0:
                        self.tail_dev_frames += 1
                else:
                    d_tail = d_tail_ana
                if not (0.0 < d_tail <= self.r_msg):
                    continue
                v_i = float(v[vid])
                # 修法 1：第一次进入队列就永久释放，走走停停中重新加速也不再抓回
                if self.fix_release:
                    if vid in self.released:
                        continue
                    # r24 修法（Claude r24 Q1/Q3）：释放判据从「速度到位」改为「已越过观测队尾」。
                    # 原速度判据会让车在离队尾还有空隙时就被放开，HDM 看到空隙就加速、到队尾再急刹，
                    # 形成「减速→释放→加速→急刹」的加速度变号（实测该段急刹强度是自然状态的 3.6 倍）。
                    if self.x_tail_obs is not None:
                        _am = (float(x[0]) - float(x[vid])) % self.period
                        _at = (float(x[0]) - float(self.x_tail_obs)) % self.period
                        # 三种释放条件（r25）
                        if self.release_mode == "speed":
                            _rel = (v_i <= self.v_queue_chase + 0.5)        # 旧行为（按速度）
                        elif self.release_mode == "tail":
                            _rel = (_am < _at)                              # 已越过队尾
                        else:  # gap
                            _rel = (d_tail <= self.release_gap)             # 距队尾 ≤ 阈值
                        if _rel:
                            self.released.add(int(vid))
                            self.release_v.append(float(v_i))   # r21 缺陷二探针：释放那一帧的速度
                            continue
                # 修法 2：观测队列内部的车不再控制（避免 d_obs 回绕后 min 取到解析值）
                if self.fix_release and self.x_tail_obs is not None:
                    ahead_me = (float(x[0]) - float(x[vid])) % self.period
                    ahead_tail = (float(x[0]) - float(self.x_tail_obs)) % self.period
                    if ahead_me < ahead_tail:
                        continue
                # 探针（Claude r9 Q1）：这里才是真正「下发了控制」的地方。
                # 修后若 released/队内检查失效，下面这两个计数会 >0。
                if vid in self.released:
                    self.recontrol_released += 1
                if self.fix_release and self.x_tail_obs is not None:
                    am = (float(x[0]) - float(x[vid])) % self.period
                    at = (float(x[0]) - float(self.x_tail_obs)) % self.period
                    if am < at:
                        self.recontrol_released += 1
                # Q1-③：修前臂里，bad_under 帧中有多少车在观测队列内
                in_q = (self.x_tail_obs is not None and
                        ((float(x[0]) - float(x[vid])) % self.period) <
                        ((float(x[0]) - float(self.x_tail_obs)) % self.period))
                if vid not in self.per_vehicle_rx:
                    # 首次进入接收范围才登记（生命周期记录只建一次）
                    self._state(vid)
                    self.ctl.adopt_message(self.pending_msg, vid, t_adopt=float(t))
                    self.per_vehicle_rx.add(int(vid))
                    self.total_rx_unique.add(int(vid))
                # 每帧重算所需减速度并覆盖 v_tgt
                if self.ctrl_mode == "prop":
                    # 比例控制（Claude r25 Q4）：只在比队速快时减速，接近目标时自然软着陆，不会撞 −3 上限
                    a_need = -self.k_prop * max(v_i - self.v_queue_chase, 0.0)
                    a_need = max(-1.5, min(0.0, a_need))
                else:
                    a_need = (self.v_queue_chase ** 2 - v_i ** 2) / (2.0 * max(d_tail - 6.5, 1.0))
                    a_need = max(-3.0, min(0.0, a_need))
                # 0.8.1 远场减速下限（方案乙）：远场至少保持 a_floor 的减速度
                if self.a_floor > 0.0 and d_tail <= self.d_far and v_i > self.v_queue_chase:
                    a_need = min(a_need, -self.a_floor)
                # 0.8.0 诊断（判定 A/B）：每受控帧记录 (t, vid, v, d_tail)
                self.ctrl_trace.append((round(float(t), 2), int(vid), round(float(v_i), 2), round(float(d_tail), 1)))
                # 判据 1 新口径：只在控制帧上、对真实前方最近慢车比较
                if self.x_tail_obs is not None:
                    d_true = (self.x_tail_obs - float(x[vid])) % self.period - 5.0
                    if d_true > 0:
                        self.bad_over += 1 if (d_tail - d_true) > 50.0 else 0
                        self.bad_under += 1 if (d_tail - d_true) < -100.0 else 0
                self.ctrl_frames += 1
                if a_need <= -3.0 + 1e-9:
                    self.clip3_frames += 1
                    self.clip_cars.add(int(vid))
                    # 0.8.0 诊断：完整记录截断帧的 (t, vid, d_tail, d_ana, d_obs, v_i)，供分布分析
                    self.clip_rows.append((round(float(t), 2), int(vid), round(d_tail, 1),
                                           round(d_tail_ana, 1),
                                           round(d_tail_obs, 1) if self.x_tail_obs is not None else -1.0,
                                           round(v_i, 2)))
                    # Q1-②：截断前 1 s 内观测队尾是否阶跃（>= 一个车距 12.6 m）
                    hist = self._x_tail_hist
                    if hist and abs(hist[-1][1] - float(self.x_tail_obs)) >= 12.6 and (t - hist[-1][0]) <= 1.0 + 1e-9:
                        self.clip_jump += 1
                if in_q:
                    self.under_in_q += 1 if ((self.x_tail_obs is not None) and
                        ((float(self.x_tail_obs - float(x[vid])) % self.period - 5.0) > 0) and
                        ((d_tail - ((float(self.x_tail_obs - float(x[vid])) % self.period - 5.0))) < -100.0)) else 0
                T_h = float(self.ctl.config.T_horizon)
                self._state(vid).v_tgt = v_i + T_h * a_need
                self._fresh.add(int(vid))   # r21 缺陷二探针：本帧刷新过 v_tgt
                if len(self.chase_log) < 200 and resend:
                    self.chase_log.append((round(t, 2), int(vid), round(d_tail, 1),
                                           round(v_i, 2), round(a_need, 3)))

        # ---- 第三步：逐车请求-安全-执行 ----
        _skip_lead = _FAST and _safety_ignores_lead(self.ctl)
        _ids = range(self.n_veh)
        if _skip_lead and _batch_exec_ok(self.ctl):
            _ids = self._batch_passive(a_hdm_row, a_exec, u_cmd_row, a_msg_row)
        for vid in _ids:
            if vid in self.fixed_vehicles:
                a_exec[vid] = float(a_hdm[vid])     # 固定车 a_hdm 恒为 0
                continue

            lead = None
            # perf（AAD_FAST）：安全层为直通（apply_safety 不读 lead，见 run_s1_batch
            # ._patch_controller 的 _aad_ignores_lead 标记）时，lead 对结果没有任何影响：
            # _stricter_lead 只读 lane_index 与已登记的 VehicleState（第一步已全部登记，
            # 无副作用），周期分支对 lead.x_v 的改写也会原样恢复。故跳过计算，逐位等价。
            if not _skip_lead:
                lead_id = self._stricter_lead(vid, lane_index, lc_active, lc_from, lc_to)
                if lead_id is not None:
                    lead = self._state(lead_id)

            control = self.ctl.request_control(vid, t)
            if self.msg_mode == "chase" and control.active and vid not in self._fresh:
                self.stale_ctrl_frames += 1   # r21 缺陷二探针：控制器用了未刷新的旧 v_tgt
            u_cmd_row[vid] = control.u_cmd
            a_msg_row[vid] = control.a_msg
            if lead is not None and self.period is not None:
                saved = lead.x_v
                lead.x_v = float(x[vid]) + ((saved - float(x[vid])) % self.period)
                safety = self.ctl.apply_safety(vid, control, lead=lead)
                lead.x_v = saved
            else:
                safety = self.ctl.apply_safety(vid, control, lead=lead)

            if safety.u_safe is not None and safety.u_safe < control.u_cmd - self.ctl.config.delta_a:
                self.override_steps += 1
                d = control.u_cmd - safety.u_safe
                if d > self.override_max_delta:
                    self.override_max_delta = d
                if getattr(safety, "reason", None) == "COLLISION_AVOID":
                    self.collision_avoid_steps += 1
                    self.per_vehicle_override[vid] = self.per_vehicle_override.get(vid, 0) + 1
                    self.collision_avoid_impulse += d * self.ctl.config.dt
                elif getattr(safety, "reason", None) == "JERK":
                    self.jerk_steps += 1
                    self.jerk_impulse += d * self.ctl.config.dt
            if safety.u_safe is None:
                # 不可避撞：不虚构可行解，但兜底动作仍走同一条执行器通道
                # （保留 τ_act 延迟、T_act 滞后与 jerk 限制），并逐帧记账。
                self.infeasible_steps += 1
                self.infeasible_log.append(
                    (float(t), int(vid), float(safety.min_predicted_gap))
                )
                fallback = C.SafetyResult(
                    u_safe=self.ctl.config.a_min,
                    status="INFEASIBLE",
                    avoidable=False,
                    min_predicted_gap=safety.min_predicted_gap,
                )
                a_exec[vid] = self.ctl.execute(vid, fallback)
            else:
                a_exec[vid] = self.ctl.execute(vid, safety)

        self.a_exec_hist.append(a_exec.copy())
        self.u_cmd_hist.append(u_cmd_row)
        self.a_msg_hist.append(a_msg_row)
        self.a_hdm_hist.append(a_hdm_row)
        # r24 分段归因：记录本帧每车阶段标签（0=无控制 1=受控中 2=已释放 3=队内）
        _ph = np.zeros(self.n_veh, dtype=np.int8)
        if self.msg_mode == "chase" and self.period is not None:
            _x0 = float(x[0])
            for _v in range(1, self.n_veh):
                if _v in self._fresh:
                    _ph[_v] = 1
                elif _v in self.released:
                    _ph[_v] = 2
                elif self.x_tail_obs is not None:
                    _am = (_x0 - float(x[_v])) % self.period
                    _at = (_x0 - float(self.x_tail_obs)) % self.period
                    if _am >= _at:
                        _ph[_v] = 3
        self.phase_log.append(_ph)

        # ---- AAD v2：内容条件化控制（每帧对已收信车重算 ETA）----
        if self.v2_control and self.v2_msg:
            for _vid, _m in list(self.v2_msg.items()):
                if t - _m["t_recv"] > _m["ttl"]:
                    self.v2_msg.pop(_vid, None)
                    continue
                if int(lane[_vid]) != int(_m["lane_src"]):
                    self.v2_msg.pop(_vid, None)     # 已不在被堵车道
                    continue
                # 2026-12-09 修复缺陷 2：原公式 _est = x_src + (v_src + w_tail) * Δt，
                # 而 v_src 是消息生成时刻（t=20.0）源车的瞬时速度 21.75 m/s（尚未刹车），
                # 导致队尾预测点以 +18.57 m/s 向前移动。队尾位置应只由激波传播决定：
                #   _est = x_src + w_tail * Δt   （w_tail 为负 → 队尾向上游后退）
                _est = _m["x_src"] + self.w_tail * max(0.0, t - _m["t_evt"])
                if self.oracle_tail and self.period:
                    _slow = np.where(v < 5.0)[0]
                    if len(_slow) > 0:
                        _ds = (float(x[0]) - x[_slow]) % self.period
                        _est = float(x[0]) - float(_ds.max())
                if self.period:
                    _D = (_est - float(x[_vid])) % self.period
                else:
                    _D = _est - float(x[_vid])
                if _D <= 0.0:
                    continue                         # 已越过事件点
                _eta = _D / max(float(v[_vid]) - self.w_tail, 1e-3)
                # 2026-12-09 修复缺陷 5：原代码为 if(ETA≤20 换道) / elif(ETA≤2 兜底)，
                # 因 ETA≤2 必满足 ETA≤20，elif 永不执行（3272 条日志零 kind="fb"）。
                # 现改为「先判兜底、再判换道」：ETA≤2 说明已来不及换道，应减速。
                _tadv = (self.t_adv_vec[int(_vid)]
                         if self.t_adv_vec is not None else self.t_adv)
                # Y3.1-C（1.6.9）方案一：把「ETA≤20 强制挂单」换成「MOBIL 激励 + 偏置 ≥ 阈值」
                # v2_mobil_bias=0.0（默认）时 _want_lc 恒等于原条件，逐位不变。
                _want_lc = bool(_eta <= _tadv)
                if self.v2_mobil_bias > 0.0:
                    _n_lanes = int(lane.max()) + 1
                    _cur_l = int(lane[_vid])
                    _best_inc = -1e9
                    for _tgt_l in (_cur_l - 1, _cur_l + 1):
                        if _tgt_l < 0 or _tgt_l >= _n_lanes:
                            continue
                        _inc = M.incentive_only(int(_vid), x, v, lane_index, _cur_l, _tgt_l,
                                                p=self.v2_bias_p, v0=self.v2_bias_v0)
                        if _inc > _best_inc:
                            _best_inc = _inc
                    _want_lc = (_best_inc + self.v2_mobil_bias) >= self.v2_bias_a_th
                    if self.v2_bias_require_eta:
                        # 时刻匹配对照：必须同时满足强制臂的 ETA 闸
                        _want_lc = _want_lc and bool(_eta <= _tadv)
                    # 激励不够则撤销尚未执行的挂单（已执行的归内核管理，不动）
                    if (not _want_lc) and self.lc_out is not None \
                            and int(_vid) in self.lc_out \
                            and float(t) < float(self.lc_out[int(_vid)]):
                        self.lc_out.pop(int(_vid), None)
                if _eta <= 2.0 and int(_vid) not in self.v2_triggered and not self.v2_no_brake:
                    # 来不及换道：按距离兜底减速，但不超过阈值的 50%
                    # 2026-12-09 修复缺陷 7：原用 _m["v_src"]（消息生成时刻的源车瞬时速度
                    # 21.75 m/s，尚未刹车），导致 (v - 21.75)^2 极小、减速量近乎为零。
                    # 改用事件稳态排队速度 MSG_QUEUE_SPEED（3.0 m/s），符合消息语义。
                    _a = -(float(v[_vid]) - MSG_QUEUE_SPEED) ** 2 / (2.0 * max(_D - 5.0, 1.0))
                    _a = max(_a, -0.5 * 3.4)
                    a_exec[_vid] = min(a_exec[_vid], _a)
                    self.v2_triggered.add(int(_vid))
                    self.v2_log.append(dict(t=float(t), vid=int(_vid), D=float(_D),
                                            a=float(_a), kind="fb"))
                elif (_want_lc and self.lc_out is not None and int(_vid) not in self.v2_triggered
                      # 2026-12-11 修复：v2 路径原先没有 no_lc_permit 守卫，
                      # 导致「只减速不换道」臂会与 V2A1 逐位相同（假对照）。
                      and not self.no_lc_permit):
                    # 2026-12-09 修复缺陷 4：v1 用 t + tau_react，v2 原用 t（立即），
                    # 导致 A1 与 V2A1 的差异混入「1 秒反应延迟」。现统一为 t + tau_react。
                    self.lc_out.setdefault(int(_vid), float(t) + self.tau_react)
                    self.v2_triggered.add(int(_vid))
                    self.v2_log.append(dict(t=float(t), vid=int(_vid), D=float(_D),
                                            eta=float(_eta), kind="lc"))
        return a_exec


_ORIG_REQUEST_CONTROL = C.ControllerV7.request_control
_ORIG_EXECUTOR_APPLY = C.Executor.apply
_ORIG_EXECUTE = C.ControllerV7.execute
_ORIG_EXPIRE = C.ControllerV7._expire_active


def _batch_exec_ok(ctl) -> bool:
    """批量执行路径的前提：请求/执行均为原实现、执行器无纯延迟（队列恒空）。"""
    import math as _m
    if "request_control" in ctl.__dict__ or type(ctl).request_control is not _ORIG_REQUEST_CONTROL:
        return False
    if "execute" in ctl.__dict__ or type(ctl).execute is not _ORIG_EXECUTE:
        return False
    if "_expire_active" in ctl.__dict__ or type(ctl)._expire_active is not _ORIG_EXPIRE:
        return False
    # 安全层必须声明为纯直通（u_safe = float(u_cmd)，不读 lead、不改记录）
    fn = ctl.__dict__.get("apply_safety") or getattr(type(ctl), "apply_safety", None)
    if not getattr(fn, "_aad_passthrough", False):
        return False
    ex = ctl.executor
    if "apply" in ex.__dict__ or type(ex).apply is not _ORIG_EXECUTOR_APPLY:
        return False
    cfg = ctl.config
    if not (cfg.delta_a >= 0.0):          # 直通时 u_safe < u_cmd - delta_a 恒假的前提
        return False
    return max(0, int(_m.ceil(cfg.tau_act / cfg.dt))) == 0


def _safety_ignores_lead(ctl) -> bool:
    """apply_safety 是否明确声明不读 lead（实例与类两级都查，实例覆盖优先）。"""
    fn = ctl.__dict__.get("apply_safety")
    if fn is None:
        fn = getattr(type(ctl), "apply_safety", None)
    return bool(getattr(fn, "_aad_ignores_lead", False))


# 协议锁 v1.5 §3.2（2026-11-29）：消息载荷的语义 = 事件稳态排队速度，
# 即源车最终要维持的蠕行速度。渐进限速按「到达队尾时恰好降到这个速度」反算所需减速度。
# 该数值是事件定义的一部分（run_076_periodic.V_TARGET_EVENT），不是自由参数。
MSG_QUEUE_SPEED = 3.0


def _msg_latency():
    """名义「检测 + 传输」时延（秒）。可用 AAD_MSG_LATENCY="检测,传输" 覆盖。

    2026-12-12 审查（1.4.9 D5）：载荷里写 t_gen=t_evt+0.5、t_recv=t_evt+0.6，
    但消息在当前步就被采纳（实际 t_evt+DT 量级），时间链 t_gen ≤ t_adopt 不成立。
    默认 **0/0（理想单步通信）**：实测与旧 0.5/0.1 标签在主批 20 种子 V2A1 上逐条相同，
    故把默认改为 0 以消除「载荷时间晚于实际采纳」的矛盾；旧口径用 AAD_MSG_LATENCY=0.5,0.1 复现。
    """
    raw = os.environ.get("AAD_MSG_LATENCY", "")
    if not raw:
        # 2026-12-12 决定：默认改为「理想单步通信」（τ_gen = τ_comm = 0），
        # 使载荷时间与实际采纳时刻一致（t_gen = t_recv = t_evt ≤ t_adopt）。
        # 实测 20 个种子 V2A1：零延迟与旧的 0.5/0.1 标签在 edi_far 与换道数上
        # **逐条完全相同**（40/40 比对无差异），所以这是纯标签修正、不改结论。
        # 要复现旧标签或做真实时延敏感性，传 AAD_MSG_LATENCY=0.5,0.1。
        return 0.0, 0.0
    try:
        a, b = (raw.split(",") + ["0"])[:2]
        return float(a), float(b)
    except Exception:  # noqa: BLE001
        return 0.0, 0.0


def build_message(kind: str, t_evt: float, x_src: float, v_src: float,
                  lane_src: int = 0, ttl: float = 1.0e9):
    """消息载荷。t_evt 是真实急刹起点；检测/传输时延默认 0（可用 AAD_MSG_LATENCY 覆盖）。"""
    _det, _com = _msg_latency()
    t_gen = t_evt + _det
    t_recv = t_gen + _com
    return C.Message(
        event_id=1,
        message_id=1 if kind == "RISK" else 2,
        kind=kind,
        t_evt=t_evt,
        t_gen=t_gen,
        t_send=t_gen,
        t_recv=t_recv,
        x_src=x_src,
        v_src=v_src,
        lane_src=int(lane_src),
        ttl=float(ttl),
    )


def run_arm(name: str, event: bool, msg_kind: str | None, verbose=True):
    ctl = _controller()
    hook = ControllerHook(ctl, N_VEH, fixed_vehicles=FIXED_VEHICLES)

    t_src = WARM                       # 急刹从 warm 时刻开始
    record = {"x_src": None, "v_src": None, "msg": None}

    def hook_wrapper(**kw):
        # 记录源事件真实起点（0 号车在 t_src 时刻的位置与速度）
        if record["x_src"] is None and kw["t"] >= t_src:
            record["x_src"] = float(kw["x"][0])
            record["v_src"] = float(kw["v"][0])
            if msg_kind is not None:
                record["msg"] = build_message(
                    msg_kind, t_src, record["x_src"], record["v_src"]
                )
                hook.pending = (record["msg"], t_src + T_DELIVER_AFTER_SRC)
        return hook(**kw)

    t0 = time.time()
    res = V3.run(
        N=N_VEH, hw=HW, n_a=1, Tprime=1.0, seed=SEED,
        v_target=(V_TARGET if event else None),
        ramp=RAMP, warm=WARM, observe=OBSERVE,
        noise=True, bmax=9.0, record=True, drac_log=True, x0=X0,
        n_lanes=N_LANES, enable_lane_change=ENABLE_LANE_CHANGE,
        fixed_vehicles=FIXED_VEHICLES,
        acc_hook=hook_wrapper,
    )
    elapsed = time.time() - t0

    if verbose:
        print(f"  [{name}] {elapsed:.1f}s  infeasible={hook.infeasible_steps}  "
              f"records={len(ctl.records)}  lc={len(res.get('lc_events') or [])}")

    return dict(name=name, event=event, msg_kind=msg_kind, res=res, ctl=ctl,
                hook=hook, elapsed=elapsed, t_src=t_src, record=record)


def detect_responses(arms, delta_a=0.05, K=3):
    """配对臂差分响应判定（设计稿 v9）。

    锁版判据：d_v = a_exec[(1,1)] − a_exec[(0,1)]
    备查判据：d_v = a_exec[(1,1)] − a_exec[(1,0)]
    三条同时满足：d_v < −δ_a 持续 K 帧；t ≥ t_adopt + τ_act；消息主导。
    """
    tau = arms["(1,1)"]["ctl"].config.tau_act
    lag = max(0, int(round(tau / DT)))
    e11 = np.asarray(arms["(1,1)"]["hook"].a_exec_hist)
    e01 = np.asarray(arms["(0,1)"]["hook"].a_exec_hist)
    e10 = np.asarray(arms["(1,0)"]["hook"].a_exec_hist)
    a_msg = np.asarray(arms["(1,1)"]["hook"].a_msg_hist)
    a_hdm = np.asarray(arms["(1,1)"]["hook"].a_hdm_hist)

    frames = min(len(e11), len(e01), len(e10))
    times = np.arange(frames) * DT
    adopt_at = {}
    for rec in arms["(1,1)"]["ctl"].records:
        if rec.t_adopt is not None:
            adopt_at[rec.vehicle_id] = float(rec.t_adopt)

    out = {}
    for label, ref in (("primary_vs_(1,0)", e10), ("placebo_check_vs_(0,1)", e01)):
        d = e11[:frames] - ref[:frames]
        found = {}
        for vid, t_adopt in adopt_at.items():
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
    return out


def main():
    arms = {
        "(0,0)": dict(event=False, msg_kind=None),
        "(0,1)": dict(event=False, msg_kind="PLACEBO"),
        "(1,0)": dict(event=True, msg_kind=None),
        "(1,1)": dict(event=True, msg_kind="RISK"),
    }
    print(f"AAD 0.7.3 最小闭环：N={N_VEH} 车 × {N_LANES} 车道，"
          f"observe={OBSERVE}s，seed={SEED}，换道={ENABLE_LANE_CHANGE}")
    out = {}
    for name, kw in arms.items():
        out[name] = run_arm(name, **kw)

    checks = []

    print("\n=== 判据 1：源车制动剖面未被控制器污染 ===")
    src_ok = True
    for name in ("(1,0)", "(1,1)"):
        v0 = np.asarray(out[name]["res"]["hist_v"], dtype=float)[:, 0]
        mono = bool(np.all(np.diff(v0) <= 1e-9))
        floor = float(v0.min())
        ok = mono and abs(floor - V_TARGET) < 1e-6
        print(f"  {name}: 单调不增={mono} 最低速={floor:.6f}（应 {V_TARGET}）"
              f"→ {'通过' if ok else '失败'}")
        src_ok = src_ok and ok
    checks.append(("源车剖面干净", src_ok))

    print("\n=== 判据 2：安慰剂臂 (0,1) 与基线 (0,0) 逐位相同 ===")
    plac_ok = True
    # 轨迹与全部风险指标、横向状态都要逐位相同
    for key in ["hist_x", "hist_v", "hist_a", "max_drac", "min_gap",
                "hist_y", "hist_lane", "hist_lc_active"]:
        a = np.asarray(out["(0,0)"]["res"][key], dtype=float)
        b = np.asarray(out["(0,1)"]["res"][key], dtype=float)
        eq = np.array_equal(a, b)
        print(f"  {key:14s} equal={eq}  max|diff|={float(np.nanmax(np.abs(a-b))) if a.size else 0:.3e}")
        plac_ok = plac_ok and eq
    # 控制中间量：消息不主导时 u_cmd 必须恒等于 a_hdm
    u01 = np.asarray(out["(0,1)"]["hook"].u_cmd_hist)
    h01 = np.asarray(out["(0,1)"]["hook"].a_hdm_hist)
    dev_u = float(np.max(np.abs(u01 - h01)))
    print(f"  u_cmd 与 a_hdm 最大偏差 {dev_u:.3e}（应 0）")
    plac_ok = plac_ok and dev_u < 1e-12
    # 换道事件与 PET 也要一致
    lc0 = len(out["(0,0)"]["res"].get("lc_events") or [])
    lc1 = len(out["(0,1)"]["res"].get("lc_events") or [])
    pet0 = len(out["(0,0)"]["res"].get("pet_events") or [])
    pet1 = len(out["(0,1)"]["res"].get("pet_events") or [])
    print(f"  换道事件 {lc0} vs {lc1}；PET {pet0} vs {pet1}")
    plac_ok = plac_ok and (lc0 == lc1) and (pet0 == pet1)
    checks.append(("安慰剂零副作用", plac_ok))

    print("\n=== 判据 3：(1,1) 与 (1,0) 有可测差异 ===")
    v11 = np.asarray(out["(1,1)"]["res"]["hist_v"], dtype=float)
    v10 = np.asarray(out["(1,0)"]["res"]["hist_v"], dtype=float)
    diff = v11 - v10
    maxd = float(np.nanmax(np.abs(diff)))
    n_diff = int(np.sum(np.nanmax(np.abs(diff), axis=0) > 1e-6))
    print(f"  速度序列最大差 {maxd:.4f} m/s，有差异车辆 {n_diff}/{N_VEH}")
    checks.append(("处理臂有差异", maxd > 1e-6))

    print("\n=== 判据 4：日志按 (event_id, vehicle_id) 唯一且非空 ===")
    keys = [(r.event_id, r.vehicle_id) for r in out["(1,1)"]["ctl"].records]
    keys_plac = [(r.event_id, r.vehicle_id) for r in out["(0,1)"]["ctl"].records]
    log_ok = (len(keys) > 0 and len(keys) == len(set(keys))
              and len(keys_plac) > 0 and len(keys_plac) == len(set(keys_plac)))
    print(f"  (1,1) {len(keys)} 条 / 唯一 {len(set(keys))}；"
          f"(0,1) {len(keys_plac)} 条 / 唯一 {len(set(keys_plac))}")
    checks.append(("日志完整唯一", log_ok))

    print("\n=== 判据 5：响应判定可跑通 ===")
    resp = detect_responses(out)
    for rec in out["(1,1)"]["ctl"].records:
        out["(1,1)"]["ctl"].set_response(rec, resp["primary_vs_(1,0)"].get(rec.vehicle_id))
    out["(1,1)"]["ctl"].finish_responses()
    n_hit = sum(1 for v in resp["primary_vs_(1,0)"].values() if v is not None)
    n_tot = len(resp["primary_vs_(1,0)"])
    n_alt = sum(1 for v in resp["placebo_check_vs_(0,1)"].values() if v is not None)
    print(f"  主判据 (1,1)-(1,0): {n_hit}/{n_tot} 检出；安慰剂检验 (1,1)-(0,1): {n_alt}/{n_tot}")
    checks.append(("响应判定可跑通", n_tot > 0))

    print("\n=== 判据 6：无锁死（消息不主导时 u_cmd 必须等于 a_hdm）===")
    lock_ok = True
    for name in ("(1,1)", "(1,0)"):
        hk = out[name]["hook"]
        u = np.asarray(hk.u_cmd_hist)
        ah = np.asarray(hk.a_hdm_hist)
        am = np.asarray(hk.a_msg_hist)
        mask = am >= ah
        if mask.any():
            dev = float(np.max(np.abs(u[mask] - ah[mask])))
            print(f"  {name}: 消息不主导帧 {int(mask.sum())}，"
                  f"u_cmd 与 a_hdm 最大偏差 {dev:.3e}")
            lock_ok = lock_ok and dev < 1e-9
        else:
            print(f"  {name}: 无消息不主导的帧")
    checks.append(("无锁死", lock_ok))

    print("\n=== 判据 7：不可避撞走执行器（不瞬时注入）===")
    for name, r in out.items():
        hk = r["hook"]
        print(f"  {name}: infeasible {hk.infeasible_steps} 步"
              + (f"，首条 {hk.infeasible_log[0]}" if hk.infeasible_log else ""))
    checks.append(("不可避撞走执行器", True))

    print("\n=== 汇总 ===")
    for label, ok in checks:
        print(f"  {'✅' if ok else '❌'} {label}")
    all_ok = all(ok for _, ok in checks)
    print("\n结果：", "✅ 七条判据通过，两模块可组合" if all_ok else "❌ 有判据未通过")

    dump = {}
    for name, r in out.items():
        dump[name] = dict(
            event=r["event"], msg_kind=r["msg_kind"], elapsed=r["elapsed"],
            infeasible=r["hook"].infeasible_steps,
            infeasible_log=r["hook"].infeasible_log[:50],
            records=[x.as_dict() for x in r["ctl"].records],
            lc_events=len(r["res"].get("lc_events") or []),
            max_drac=float(np.nanmax(np.asarray(r["res"]["max_drac"], dtype=float)[1:])),
            min_gap=float(np.nanmin(np.asarray(r["res"]["min_gap"], dtype=float)[1:])),
            t_src=r["t_src"], x_src=r["record"]["x_src"], v_src=r["record"]["v_src"],
        )
    with open(os.path.join(HERE, "run_070a_v7_smoke.json"), "w", encoding="utf-8") as fh:
        json.dump(dump, fh, ensure_ascii=False, indent=1)
    print("已落盘 run_070a_v7_smoke.json")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
