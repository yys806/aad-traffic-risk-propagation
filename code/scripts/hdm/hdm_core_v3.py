"""AAD HDM 多车道内核 v3（0.7 阶段：三车道 + MOBIL 换道）

依据：
- TASK.md（任务书 B：多车道与换道）
- 0.7-P0-协议锁-v1-20261128.md
- 0.7-设计稿-v9-锁版-20261128.md
- hdm_core_v2.py（冻结单车道基线，不得修改）

核心约束：
- M1：三车道同向，全长 15 km，车道宽 3.5 m，100 辆车初始均匀分布在中间车道，车头距 45 m，
      目标区纵向 [3981.1, 5879.6] m 横跨三车道。
- M2：MOBIL 冻结参数 a_th=0.2, b_safe=3.0, p=0.2, T_lc=3.0 s, cooldown=5.0 s。
- M3：横向位置 y 在 T_lc=3.0 s 内线性过渡；纵向加速度全程连续；过渡期不可嵌套新换道。
- M4：换道车自身取原/目标两车道风险最大值（不标 NOT_APPLICABLE）；目标车道后车在车身侵入
      >= 0.5 m 时切换前车；同车连续超阈风险帧不因前车 ID 切换拆段。
- M5：PET 作为辅助指标单列输出，不进主结局。
- M6：目标区归属仅看事件起始帧纵向位置，不看车道；额外输出窗内换道车次/比例与暴露时长。
- M7：enable_lane_change=False 时与 hdm_core_v2 单车道基线逐位相同。
"""
from bisect import bisect_left
import numpy as np

from hdm_core_v2 import (
    P,
    DRAC_THRESHOLD,
    DRAC_MIN_DURATION,
    beta,
    s_star,
    idm_acc,
    equilibrium_speed,
    head_profile,
)
from hdm_msg import count_episodes
from mobil import MobilParams, decide_step_lane_changes, idm_accel_deterministic
from aad_fast import FAST as _FAST

# ---------------- 多车道几何与冻结常量 ----------------
N_LANES_DEFAULT = 3
LANE_WIDTH = 3.5            # m，车道宽
ROAD_LENGTH = 15000.0       # m，路段全长 15 km
VEH_WIDTH = 1.8             # m，标准乘用车宽
INTRUSION_THRESHOLD = 0.5   # m，目标车道后车切换前车的横向侵入阈值（协议锁 §9）
ZONE_LO = 3981.1            # m，目标区上游边界（纵坐标下界）
ZONE_HI = 5879.6            # m，目标区下游边界（纵坐标上界）
MERGE_GAP_S = 0.30          # s，DRAC 事件合并间隙（沿用 run_060A_spatial.py）


def lane_center_y(lane_id, lane_width=LANE_WIDTH):
    """车道中心横向坐标 y（m）：lane 0 -> 1.75, lane 1 -> 5.25, lane 2 -> 8.75。"""
    return (float(lane_id) + 0.5) * float(lane_width)


def lateral_intrusion(y, from_lane, to_lane, lane_width=LANE_WIDTH, veh_width=VEH_WIDTH):
    """计算换道车车身侵入目标车道的横向深度（m）。

    车身靠目标车道一侧边缘越过两车道分界线的距离：
      intrusion = max(0, (y - y_from)*sign + veh_width/2 - lane_width/2)
    """
    if from_lane == to_lane:
        return 0.0
    sign = 1.0 if to_lane > from_lane else -1.0
    y_from = lane_center_y(from_lane, lane_width)
    dy = (float(y) - y_from) * sign
    if dy <= 0.0:
        return 0.0
    return max(0.0, dy + 0.5 * float(veh_width) - 0.5 * float(lane_width))


# ---------------- 车道索引与邻车查询（每帧重建） ----------------
class LaneIndex:
    """按车道维护车辆纵向位置降序列表，提供前车/后车查询。

    primary[L]   : 当前归属车道 lane[i] == L 的车辆列表（按 x 降序，同 x 按车号升序）
    effective[L] : primary[L] 加上正在向 L 换道且侵入 >= 0.5 m 的车辆（按 x 降序）
    """

    def __init__(self, x, lane, n_lanes=N_LANES_DEFAULT, effective_extra=None, period=None,
                 _no_fast=False):
        self.x = np.asarray(x, dtype=float)
        self.lane = np.asarray(lane, dtype=int)
        self.n_lanes = int(n_lanes)
        # period=None 时行为与旧版逐位相同；给定时按「模位置 x % period」排序，
        # 车辆位置本身仍保持单调递增（不取模），以免历史插值跨圈断裂。
        self.period = None if period is None else float(period)
        # perf（AAD_FAST）：数组化构造（排序键与 (sort_key, idx) 完全等价），
        # 见 hdm_fast.lane_index_build_fast；前提不满足时返回 False，走下面原实现。
        if _FAST and not _no_fast:
            import hdm_fast as _hf
            if _hf.lane_index_build_fast(self, effective_extra):
                return
        self.primary = [[] for _ in range(self.n_lanes)]
        self.effective = [[] for _ in range(self.n_lanes)]
        self.pos_primary = [{} for _ in range(self.n_lanes)]
        self.pos_effective = [{} for _ in range(self.n_lanes)]
        self._neg_x_primary = [[] for _ in range(self.n_lanes)]
        self._neg_x_effective = [[] for _ in range(self.n_lanes)]

        n_veh = len(self.x)
        for i in range(n_veh):
            l_id = int(self.lane[i])
            self.primary[l_id].append(i)

        # AAD 1.2.0：环形下必须按**模位置**排序。
        # 旧写法用单调坐标，前提是「车队纵向跨度 < period」；但本场景车队总长 ≈ 圈长
        # （源车道 133×45≈5985 m、旁车道 75×80=6000 m），任何时刻都有车跨接缝，
        # 于是「实际相邻、绝对坐标差 L」的车对被甩到数组两端，get_follower 直接漏车
        # （实测 s183：车 232 在 48 后方 3.9 m，查询返回 None，MOBIL 据此批准换道，
        #  3 s 后两车重叠 128 帧）。period=None 时保持原行为，保证非环形逐位不变。
        for l_id in range(self.n_lanes):
            self.primary[l_id].sort(key=lambda idx: (self._sort_key(idx), idx))
            self.pos_primary[l_id] = {idx: pos for pos, idx in enumerate(self.primary[l_id])}
            self._neg_x_primary[l_id] = [self._sort_key(idx) for idx in self.primary[l_id]]

            extras = effective_extra.get(l_id, ()) if effective_extra else ()
            if extras:
                seen = set(self.primary[l_id])
                eff = list(self.primary[l_id])
                for idx in extras:
                    idx_int = int(idx)
                    if idx_int not in seen:
                        eff.append(idx_int)
                        seen.add(idx_int)
                eff.sort(key=lambda idx: (self._sort_key(idx), idx))
                self.effective[l_id] = eff
                self.pos_effective[l_id] = {idx: pos for pos, idx in enumerate(eff)}
                self._neg_x_effective[l_id] = [self._sort_key(idx) for idx in eff]
            else:
                self.effective[l_id] = self.primary[l_id]
                self.pos_effective[l_id] = self.pos_primary[l_id]
                self._neg_x_effective[l_id] = self._neg_x_primary[l_id]

    def _sort_key(self, idx):
        """环形下按模位置排序（AAD 1.2.0）；非环形返回 -x，保持逐位不变。"""
        xv = float(self.x[idx])
        if self.period is None:
            return -xv
        xm = xv % self.period
        if xm >= self.period:      # 浮点边界：极小负偏移会算出恰好 P
            xm = 0.0
        return -xm

    def _query_pos(self, veh_id):
        """查询用的位置：环形取模，非环形原值。"""
        xv = float(self.x[veh_id])
        if self.period is None:
            return xv
        xm = xv % self.period
        if xm >= self.period:
            xm = 0.0
        return xm

    def _get_list_and_pos(self, lane_id, use_effective=True):
        if use_effective:
            return self.effective[lane_id], self.pos_effective[lane_id], self._neg_x_effective[lane_id]
        return self.primary[lane_id], self.pos_primary[lane_id], self._neg_x_primary[lane_id]

    def get_leaders(self, veh_id, lane_id=None, n_a=1, use_effective=True):
        """返回 veh_id 在 lane_id 中前方最多 n_a 辆前车（由近及远）。"""
        l_id = int(self.lane[veh_id]) if lane_id is None else int(lane_id)
        order, pos_map, neg_xs = self._get_list_and_pos(l_id, use_effective)
        if not order:
            return []
        if veh_id in pos_map:
            pos = pos_map[veh_id]
            n = len(order)
            out = []
            p = pos - 1
            steps = 0
            while len(out) < n_a and steps < n:
                if p < 0:
                    if self.period is None:
                        break
                    p = n - 1
                cand = order[p]
                if cand != veh_id:
                    out.append(cand)
                p -= 1
                steps += 1
            return out
        # 跨车道查询：找严格在 veh_id 前方（x > x[veh_id]）的最近 n_a 辆车
        xi = self._query_pos(veh_id)
        idx = bisect_left(neg_xs, -xi)
        out = []
        n = len(order)
        p = idx - 1
        steps = 0
        while len(out) < n_a and steps < n:
            if p < 0:
                if self.period is None:
                    break
                p = n - 1
            cand = order[p]
            # 环形时跨接缝的那辆车 x 比本车小，不能用 x 大小排除它
            if cand != veh_id and (self.period is not None or self.x[cand] > xi):
                out.append(cand)
            p -= 1
            steps += 1
        return out

    def get_leader(self, veh_id, lane_id=None, use_effective=True):
        """返回 veh_id 在 lane_id 中最近的一辆前车，无则返回 None。"""
        leaders = self.get_leaders(veh_id, lane_id=lane_id, n_a=1, use_effective=use_effective)
        return leaders[0] if leaders else None

    def get_follower(self, veh_id, lane_id=None, use_effective=True):
        """返回 veh_id 在 lane_id 中最近的一辆后车（x <= x[veh_id]），无则返回 None。"""
        l_id = int(self.lane[veh_id]) if lane_id is None else int(lane_id)
        order, pos_map, neg_xs = self._get_list_and_pos(l_id, use_effective)
        if not order:
            return None
        if veh_id in pos_map:
            pos = pos_map[veh_id]
            n = len(order)
            p = pos + 1
            steps = 0
            while steps < n:
                if p >= n:
                    if self.period is None:
                        return None
                    p = 0
                if order[p] != veh_id:
                    return order[p]
                p += 1
                steps += 1
            return None
        xi = self._query_pos(veh_id)
        idx = bisect_left(neg_xs, -xi)
        if idx >= len(order):
            # 环形：模位置比本车道最小的还小，说明后车在数组另一端（跨接缝）
            if self.period is None:
                return None
            idx = 0
        while idx < len(order):
            if order[idx] != veh_id:
                return order[idx]
            idx += 1
        return None


def build_lane_index(x, lane, n_lanes=N_LANES_DEFAULT, effective_extra=None, period=None,
                     _no_fast=False):
    """每帧重建车道索引的便捷入口。"""
    return LaneIndex(x, lane, n_lanes=n_lanes, effective_extra=effective_extra, period=period,
                     _no_fast=_no_fast)


def _collect_intrusion_extras(y, lc_active, lc_from, lc_to, n_lanes, lane_width, veh_width):
    """收集当前所有车身侵入目标车道 >= INTRUSION_THRESHOLD 的换道车。"""
    extras = {}
    for i in range(len(y)):
        if bool(lc_active[i]):
            intr = lateral_intrusion(
                y[i], int(lc_from[i]), int(lc_to[i]),
                lane_width=lane_width, veh_width=veh_width,
            )
            if intr >= INTRUSION_THRESHOLD - 1e-12:
                tgt = int(lc_to[i])
                if tgt not in extras:
                    extras[tgt] = []
                extras[tgt].append(i)
    return extras


# ---------------- 多车道跟驰加速度（复用 hdm_core_v2 数学公式） ----------------
def _hdm_accel_for_leaders(
    i, leaders, k_d, k_d2, w_frac_i, xi, vi, ai,
    hist_x, hist_v, n_a, Tp_i, noise, ws_i, wv_i, bmax_i, v0_i=None, period=None
):
    """对给定前车列表 leaders 计算单车 HDM 加速度（v0_i=None 时与 hdm_core_v2 逐位一致）。"""
    v0 = P.v0 if v0_i is None else float(v0_i)
    s_list, dv_list = [], []
    for al, j in enumerate(leaders, start=1):
        xj = (1 - w_frac_i) * hist_x[k_d, j] + w_frac_i * hist_x[k_d2, j]
        vj = (1 - w_frac_i) * hist_v[k_d, j] + w_frac_i * hist_v[k_d2, j]
        dx = xj - xi
        if period is not None:
            # 环形：真实间距取模长，避免前车已绕回起点时算出负距离
            dx = dx % period
        s_cum = dx - P.L * al
        s_list.append(max(s_cum, 0.2))
        dv_list.append(vi - vj)
    if not s_list:
        return P.a * (1.0 - (min(max(vi, 0.0), v0) / v0) ** 4)
    if noise:
        s_est = s_list[0] * np.exp(P.Vs * ws_i)
        dv_est = dv_list[0] + s_list[0] * P.rc * wv_i
    else:
        s_est, dv_est = s_list[0], dv_list[0]
    s_pr = max(s_est - Tp_i * dv_est, 0.1)
    v_pr = vi + Tp_i * ai
    nb = min(n_a, len(s_list))
    bt_i = beta(nb)
    sb_i = np.sqrt(bt_i)
    s0r_i, Tr_i = P.s0 / sb_i, P.T / sb_i
    if v0_i is None:
        afree_i = P.a * (1.0 - (max(v_pr, 0.0) / P.v0) ** 4)
        aint_i = idm_acc(v_pr, max(s_pr, 1e-3), dv_est, s0r_i, Tr_i) - afree_i
        for al in range(1, len(s_list)):
            aint_i += idm_acc(v_pr, s_list[al], dv_list[al], s0r_i, Tr_i) - afree_i
    else:
        afree_i = P.a * (1.0 - (max(v_pr, 0.0) / v0) ** 4)
        ss0 = max(s_star(v_pr, dv_est, s0r_i, Tr_i), 0.0)
        aint_i = -P.a * (ss0 / max(max(s_pr, 1e-3), 1e-6)) ** 2
        for al in range(1, len(s_list)):
            ss_al = max(s_star(v_pr, dv_list[al], s0r_i, Tr_i), 0.0)
            aint_i += -P.a * (ss_al / max(s_list[al], 1e-6)) ** 2
    aint_i = max(aint_i, -(bmax_i + afree_i))
    return afree_i + aint_i


def car_accels_multilane(
    k, hist_x, hist_v, hist_a, N, n_a, Tp, dt, noise, ws, wv, rng, e, sq, bmax_arr,
    lane_index, lc_active=None, lc_from=None, lc_to=None, fixed_vehicles=(0,), v0_arr=None,
    period=None, _no_fast=False
):
    """第 k 步多车道各车加速度（未限幅）。

    - 使用 lane_index 查找同车道前车，不许用 i-1。
    - 换道过渡期内，同时受原车道前车与目标车道前车约束，取二者加速度最小值，
      确保纵向加速度全程连续且不碰撞。
    - enable_lane_change=False 且全车在同车道时，与 hdm_core_v2.car_accels 逐位相同。
    - AAD_FAST（默认）：走 hdm_fast 的逐位等价向量化实现；AAD_FAST=0 或 _no_fast=True 走下面原实现。
    """
    if _FAST and not _no_fast:
        import hdm_fast as _hf
        return _hf.car_accels_multilane_fast(
            k, hist_x, hist_v, hist_a, N, n_a, Tp, dt, noise, ws, wv, rng, e, sq, bmax_arr,
            lane_index, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to,
            fixed_vehicles=fixed_vehicles, v0_arr=v0_arr, period=period, _orig=_car_accels_orig)
    new_acc = np.zeros(N)
    dly = Tp / dt
    n_int = np.floor(dly).astype(int)
    w_frac = dly - n_int
    fixed_set = set(fixed_vehicles) if fixed_vehicles else set()

    for i in range(N):
        if i in fixed_set:
            continue
        k_d = max(k - n_int[i], 0)
        k_d2 = max(k - n_int[i] - 1, 0)
        w_i = w_frac[i]
        xi = (1 - w_i) * hist_x[k_d, i] + w_i * hist_x[k_d2, i]
        vi = (1 - w_i) * hist_v[k_d, i] + w_i * hist_v[k_d2, i]
        ai = (1 - w_i) * hist_a[k_d, i] + w_i * hist_a[k_d2, i]
        v0_i = None if v0_arr is None else float(v0_arr[i])

        in_lc = (lc_active is not None) and bool(lc_active[i])
        if not in_lc:
            leaders = lane_index.get_leaders(i, n_a=n_a, use_effective=True)
            if not leaders:
                v0_eff = P.v0 if v0_i is None else v0_i
                new_acc[i] = P.a * (1.0 - (min(max(vi, 0.0), v0_eff) / v0_eff) ** 4)
                continue
            if noise:
                ws[i] = e * ws[i] + sq * rng.standard_normal()
                wv[i] = e * wv[i] + sq * rng.standard_normal()
            new_acc[i] = _hdm_accel_for_leaders(
                i, leaders, k_d, k_d2, w_i, xi, vi, ai,
                hist_x, hist_v, n_a, Tp[i], noise, ws[i], wv[i], bmax_arr[i], v0_i=v0_i,
                period=period
            )
        else:
            leaders_orig = lane_index.get_leaders(i, lane_id=int(lc_from[i]), n_a=n_a, use_effective=True)
            leaders_tgt = lane_index.get_leaders(i, lane_id=int(lc_to[i]), n_a=n_a, use_effective=True)
            if noise and (leaders_orig or leaders_tgt):
                ws[i] = e * ws[i] + sq * rng.standard_normal()
                wv[i] = e * wv[i] + sq * rng.standard_normal()
            acc_orig = _hdm_accel_for_leaders(
                i, leaders_orig, k_d, k_d2, w_i, xi, vi, ai,
                hist_x, hist_v, n_a, Tp[i], noise, ws[i], wv[i], bmax_arr[i], v0_i=v0_i,
                period=period
            )
            acc_tgt = _hdm_accel_for_leaders(
                i, leaders_tgt, k_d, k_d2, w_i, xi, vi, ai,
                hist_x, hist_v, n_a, Tp[i], noise, ws[i], wv[i], bmax_arr[i], v0_i=v0_i,
                period=period
            )
            new_acc[i] = min(acc_orig, acc_tgt)
    return new_acc


def _car_accels_orig(*args, **kw):
    """原实现入口（供快速路径回退与影子对拍）。"""
    return car_accels_multilane(*args, _no_fast=True, **kw)


# ---------------- 单帧风险计算（M4） ----------------
def _periodic_gap(dx, period):
    """净间距 g = 中心距 - 车长。环形时中心距取模长；period=None 时与旧版逐位相同。"""
    if period is None:
        return dx - P.L
    return (dx % period) - P.L


def count_2d_contacts(x, y, veh_len=P.L, veh_width=1.8, period=None):
    """全车对二维环形包围盒接触检测（AAD 1.5.0，Gemini r33 指定）。

    独立于 lane_index：不按车道分组、不跳过换道车、不漏跨接缝、不漏双向并入。
    判据：环形纵向中心距 <= 车长 且 |Δy| < 车宽。返回「有接触的车对数」。

    背景（INDEX §35）：旧口径按车道索引取前车、只用纵向间距判接触，换道过渡期内
    两车横向还差一两米就被记成碰撞；5 km 车队铺满一圈时还会因未取模而爆出海量假值。
    """
    n = len(x)
    if n < 2:
        return 0
    xv = np.asarray(x, dtype=float)
    yv = np.asarray(y, dtype=float)
    if _FAST and np.all(np.isfinite(xv)) and np.all(np.isfinite(yv)):
        return _count_2d_contacts_fast(xv, yv, veh_len, veh_width, period)
    if period is None:
        order = np.argsort(xv)
        xs, ys = xv[order], yv[order]
        cnt = 0
        for i in range(n - 1):
            for j in range(i + 1, n):
                if xs[j] - xs[i] > veh_len:
                    break
                if abs(ys[j] - ys[i]) < veh_width:
                    cnt += 1
        return cnt
    xm = xv % period
    order = np.argsort(xm)
    xs, ys = xm[order], yv[order]
    # 展开两圈后只数 i<j，保证每对只数一次、且跨 0/period 接缝的车对不被漏
    xs2 = np.concatenate([xs, xs + period])
    ys2 = np.concatenate([ys, ys])
    cnt = 0
    for i in range(n):
        for j in range(i + 1, 2 * n):
            dx = xs2[j] - xs2[i]
            if dx > veh_len:
                break
            if abs(ys2[j] - ys2[i]) < veh_width:
                cnt += 1
    return cnt


def _count_2d_contacts_fast(xv, yv, veh_len, veh_width, period):
    """count_2d_contacts 的向量化版本（AAD_FAST），与原双循环逐位等价。

    原循环对每个 i 数 j = i+1, i+2, ... 直到 xs[j]-xs[i] > veh_len 为止。xs 升序时
    浮点差 xs[j]-xs[i] 对 j 单调不减，所以被数的 j 恰是满足 xs[j]-xs[i] <= veh_len 的
    连续前缀。这里先用 searchsorted 取一个必然覆盖该前缀的宽窗口（多 1 m 余量），
    再在窗口内用与原循环完全相同的浮点表达式 xs[j]-xs[i] 与 |ys[j]-ys[i]| 精确判定。
    排序调用（np.argsort 默认参数）与原实现相同。调用方保证 x、y 全部有限。
    """
    n = len(xv)
    if period is None:
        order = np.argsort(xv)
        xs, ys = xv[order], yv[order]
        m = n                      # 原循环 j < n
    else:
        xm = xv % period
        order = np.argsort(xm)
        xs1, ys1 = xm[order], yv[order]
        xs = np.concatenate([xs1, xs1 + period])
        ys = np.concatenate([ys1, ys1])
        m = 2 * n                  # 原循环 j < 2n
    i_idx = np.arange(n if period is not None else n - 1)
    hi = np.searchsorted(xs, xs[i_idx] + (float(veh_len) + 1.0), side="right")
    hi = np.minimum(np.maximum(hi, i_idx + 1), m)
    cnt_w = hi - (i_idx + 1)
    tot = int(cnt_w.sum())
    if tot == 0:
        return 0
    ii = np.repeat(i_idx, cnt_w)
    starts = np.cumsum(cnt_w) - cnt_w
    jj = np.arange(tot) - np.repeat(starts, cnt_w) + ii + 1
    dx = xs[jj] - xs[ii]
    ok = (dx <= veh_len) & (np.abs(ys[jj] - ys[ii]) < veh_width)
    # 窗口末端必须已超出 veh_len（证明窗口覆盖了原循环的全部 j），否则说明余量不够
    last_ok = hi < m
    if np.any(last_ok):
        il = i_idx[last_ok]
        assert np.all(xs[hi[last_ok]] - xs[il] > veh_len), "contacts fast window too narrow"
    return int(np.count_nonzero(ok))


def compute_frame_risk_multilane(x, v, lane_index, lc_active=None, lc_from=None, lc_to=None, fixed_vehicles=(0,), period=None,
                                 _no_fast=False):
    """计算单帧各车 DRAC、TTC、最小净距及主导前车 ID。

    严格遵循 M4：
    - 换道车自身：同时受原车道前车与目标车道前车约束，DRAC 取两者最大值，净距取两者最小值，
      TTC 取两者最小值（绝不标为 NOT_APPLICABLE）。
    - 目标车道后车：通过 lane_index.effective 在车身侵入 >= 0.5 m 时自动切换前车为换道车。
    - 原车道后车：换道车离开后自动切回原前车。
    """
    if _FAST and not _no_fast:
        # perf（AAD_FAST）：逐位等价向量化版本，见 hdm_fast.compute_frame_risk_multilane_fast
        import hdm_fast as _hf
        return _hf.compute_frame_risk_multilane_fast(
            x, v, lane_index, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to,
            fixed_vehicles=fixed_vehicles, period=period, _orig=_frame_risk_orig)
    N = len(x)
    drac = np.zeros(N)
    ttc = np.full(N, np.inf)
    gap_arr = np.full(N, np.inf)
    leader_ids = np.full(N, -1, dtype=int)
    fixed_set = set(fixed_vehicles) if fixed_vehicles else set()

    for i in range(N):
        if i in fixed_set:
            continue
        in_lc = (lc_active is not None) and bool(lc_active[i])
        if not in_lc:
            ldr = lane_index.get_leader(i, use_effective=True)
            if ldr is not None:
                leader_ids[i] = ldr
                g = _periodic_gap(x[ldr] - x[i], period)
                gap_arr[i] = g
                dvv = v[i] - v[ldr]
                if g > 0.0 and dvv > 0.0:
                    drac[i] = dvv * dvv / (2.0 * g)
                    ttc[i] = g / dvv
        else:
            ldr_o = lane_index.get_leader(i, lane_id=int(lc_from[i]), use_effective=True)
            ldr_t = lane_index.get_leader(i, lane_id=int(lc_to[i]), use_effective=True)
            best_dr = 0.0
            best_ldr = -1
            best_ttc = np.inf
            best_gap = np.inf
            for ldr in (ldr_o, ldr_t):
                if ldr is None:
                    continue
                g = _periodic_gap(x[ldr] - x[i], period)
                if g < best_gap:
                    best_gap = g
                dvv = v[i] - v[ldr]
                dr_l = (dvv * dvv / (2.0 * g)) if (g > 0.0 and dvv > 0.0) else 0.0
                ttc_l = (g / dvv) if (g > 0.0 and dvv > 0.0) else np.inf
                if ttc_l < best_ttc:
                    best_ttc = ttc_l
                if dr_l > best_dr or best_ldr == -1:
                    best_dr = dr_l
                    best_ldr = ldr
            drac[i] = best_dr
            ttc[i] = best_ttc
            gap_arr[i] = best_gap
            leader_ids[i] = best_ldr
    return drac, ttc, gap_arr, leader_ids


def _frame_risk_orig(*args, **kw):
    """原逐车实现（AAD_FAST 回退用）。"""
    return compute_frame_risk_multilane(*args, _no_fast=True, **kw)


# ---------------- 多车道观测期指标 ----------------
class MetricsMultiLane:
    """多车道观测期统计（单车道关闭换道时与 hdm_core_v2.Metrics 逐位一致）。"""

    def __init__(self, N, v_eq, dt):
        self.N = N
        self.v_eq = v_eq
        self.dt = dt
        self.max_drac = np.zeros(N)
        self.min_gap = np.full(N, np.inf)
        self.drac_run = np.zeros(N)
        self.drac_max_run = np.zeros(N)
        self.first_arrival = np.full(N, np.nan)
        self.contact_frames = 0

    def update(self, k, x, v, steps_warm, lane_index, lc_active=None, lc_from=None, lc_to=None, fixed_vehicles=(0,), period=None,
               _no_fast=False):
        if k < steps_warm:
            return
        if _FAST and not _no_fast:
            # perf（AAD_FAST）：逐位等价向量化版本，见 hdm_fast.metrics_update_fast
            import hdm_fast as _hf

            def _orig(*a, **kw):
                return self.update(*a, _no_fast=True, **kw)
            return _hf.metrics_update_fast(
                self, k, x, v, steps_warm, lane_index, lc_active=lc_active, lc_from=lc_from,
                lc_to=lc_to, fixed_vehicles=fixed_vehicles, period=period, _orig=_orig)
        fixed_set = set(fixed_vehicles) if fixed_vehicles else set()
        for i in range(self.N):
            if i in fixed_set:
                continue
            in_lc = (lc_active is not None) and bool(lc_active[i])
            if not in_lc:
                ldr = lane_index.get_leader(i, use_effective=True)
                if ldr is not None:
                    gap = _periodic_gap(x[ldr] - x[i], period)
                    self.min_gap[i] = min(self.min_gap[i], gap)
                    if gap <= 0.0:
                        self.contact_frames += 1
                    dv = v[i] - v[ldr]
                    dr = (dv * dv / (2.0 * gap)) if (gap > 0 and dv > 0) else 0.0
                else:
                    dr = 0.0
            else:
                ldr_o = lane_index.get_leader(i, lane_id=int(lc_from[i]), use_effective=True)
                ldr_t = lane_index.get_leader(i, lane_id=int(lc_to[i]), use_effective=True)
                dr = 0.0
                contact = False
                for ldr in (ldr_o, ldr_t):
                    if ldr is None:
                        continue
                    gap = _periodic_gap(x[ldr] - x[i], period)
                    self.min_gap[i] = min(self.min_gap[i], gap)
                    if gap <= 0.0:
                        contact = True
                    dv = v[i] - v[ldr]
                    dr_l = (dv * dv / (2.0 * gap)) if (gap > 0 and dv > 0) else 0.0
                    if dr_l > dr:
                        dr = dr_l
                if contact:
                    self.contact_frames += 1

            self.max_drac[i] = max(self.max_drac[i], dr)
            if dr >= DRAC_THRESHOLD:
                self.drac_run[i] += self.dt
                self.drac_max_run[i] = max(self.drac_max_run[i], self.drac_run[i])
            else:
                self.drac_run[i] = 0.0
            if np.isnan(self.first_arrival[i]) and v[i] < self.v_eq - 0.5:
                self.first_arrival[i] = (k + 1) * self.dt - steps_warm * self.dt

    @property
    def event(self):
        return self.drac_max_run >= DRAC_MIN_DURATION

    def as_dict(self):
        return dict(
            max_drac=self.max_drac,
            min_gap=self.min_gap,
            event=self.event,
            arrival=self.first_arrival,
            contact_frames=self.contact_frames,
        )


# ---------------- 主仿真循环 ----------------
def run(
    N=100,
    hw=45.0,
    n_a=1,
    Tprime=0.65,
    seed=0,
    v_target=None,
    ramp=6.0,
    warm=40.0,
    observe=300.0,
    noise=True,
    bmax=None,
    record=True,
    dt=None,
    v_init=None,
    s_init=None,
    msg_state=None,
    drac_log=False,
    x0=0.0,
    # ---- 多车道与换道新增参数 ----
    n_lanes=N_LANES_DEFAULT,
    lane_width=LANE_WIDTH,
    veh_width=VEH_WIDTH,
    init_lane=None,
    x_init=None,
    enable_lane_change=False,
    mobil_params=None,
    mobil_dry_run=False,
    lc_trigger=None,
    lc_gap_min=25.0,
    lc_ttc_min=4.0,
    lc_rate_window=0.0,          # 限流窗口（秒）；0 表示不限
    lc_rate_max=0,               # 窗口内最多批准数；0 表示不限
    b_safe_lc=1.5,
    lc_auto=False,
    lc_skip_mobil=False,
    fixed_vehicles=(0,),
    v0_init=None,
    acc_hook=None,
    # ---- 周期环绕（持续车流）----
    periodic=False,
    L_period=None,
    # ---- 源车有限脉冲（持续车流下必须给 hold，否则永久阻塞）----
    head_hold=None,
    head_recover_rate=1.5,
    # ---- Y4.1-B 方案一（1.7.3）：车道收窄（施工封道）----
    # lane_close_x=None 表示关闭，全流程逐位不变。
    # 语义：编号 < lane_close_n 的车道在 x >= lane_close_x 处不存在；
    # 这些车道上的车在 x_close 处被一辆「幽灵墙车」（v=0、位置 x_close + P.L）挡住，
    # 只能向编号更大的车道合流（绝不向更外侧换）。
    lane_close_x=None,
    lane_close_n=1,
    merge_b_safe=3.0,
    wall_from_lane=True,
    permanent_head=False,
    longitudinal_view=None,
):
    """三车道 + MOBIL 换道 HDM 仿真内核。

    - enable_lane_change=False 时，所有车锁定在初始车道，不执行任何换道或 MOBIL 逻辑，
      与 hdm_core_v2.run 逐位相同（M7）。
    - mobil_dry_run=True（第 2 步验证模式）：运行 MOBIL 决策并写入 lc_dry_run_log，但不执行换道。
    """
    rng = np.random.default_rng(seed)
    _lc_approved_times = []      # 2.4.5 限流：窗口内已批准时刻
    lc_rate_blocked = 0          # 2.4.5 限流：被拦下的批准次数
    dt = float(P.dt if dt is None else dt)
    # 周期环绕：车辆位置保持单调递增（不取模，避免历史插值跨圈断裂），
    # 只有「排序」与「间距」按模长计算。periodic=False 时全流程与旧版逐位相同。
    period = float(L_period) if (periodic and L_period is not None) else None
    hw = float(hw)
    s_eq = hw - P.L
    v_eq = equilibrium_speed(hw)
    mparams = MobilParams() if mobil_params is None else mobil_params

    if x_init is not None:
        x = np.asarray(x_init, dtype=float).copy()
    else:
        x = x0 - np.arange(N) * hw
    v = np.full(N, v_eq)
    if v_init is not None:
        v = np.asarray(v_init, dtype=float).copy()
    if s_init is not None and x_init is None:
        x = np.zeros(N)
        for i in range(1, N):
            x[i] = x[i - 1] - (s_init[i] + P.L)

    v0_arr = None if v0_init is None else np.asarray(v0_init, dtype=float).copy()

    if init_lane is None:
        mid = n_lanes // 2
        lane = np.full(N, mid, dtype=int)
    elif np.isscalar(init_lane):
        lane = np.full(N, int(init_lane), dtype=int)
    else:
        lane = np.asarray(init_lane, dtype=int).copy()
    y = np.array([lane_center_y(l_id, lane_width) for l_id in lane], dtype=float)

    acc = np.zeros(N)
    if isinstance(bmax, str) and bmax == "markkula":
        samp = rng.normal(6.68, 1.69, N)
        bmax_arr = np.clip(np.abs(samp), 3.5, 9.5)
    elif bmax is None:
        bmax_arr = np.full(N, float(P.bmax))
    elif np.isscalar(bmax):
        bmax_arr = np.full(N, float(bmax))
    else:
        bmax_arr = np.asarray(bmax, dtype=float)

    ws = rng.standard_normal(N)
    wv = rng.standard_normal(N)
    Tp = np.full(N, Tprime)
    if Tprime is None:
        Tp = rng.uniform(0.60, 0.80, N)

    steps_warm = int(round(warm / dt))
    steps_obs = int(round(observe / dt))
    total = steps_warm + steps_obs

    hist_x = np.zeros((total + 1, N))
    hist_v = np.zeros((total + 1, N))
    hist_a = np.zeros((total + 1, N))
    hist_y = np.zeros((total + 1, N)) if record else None
    hist_lane = np.zeros((total + 1, N), dtype=int) if record else None
    hist_lc_active = np.zeros((total + 1, N), dtype=bool) if record else None
    hist_leader = np.full((total + 1, N), -1, dtype=int) if (record or drac_log) else None
    hist_x[0], hist_v[0] = x, v
    if record:
        hist_y[0] = y
        hist_lane[0] = lane

    # 换道状态机
    lc_active = np.zeros(N, dtype=bool)
    lc_from = np.full(N, -1, dtype=int)
    lc_to = np.full(N, -1, dtype=int)
    lc_t_start = np.full(N, -np.inf, dtype=float)
    lc_done = set()   # 已换过道的车（lc_auto 模式下不再提名，保证一辈子只换一次）
    lc_intruded = np.zeros(N, dtype=bool)
    lc_event_idx = np.full(N, -1, dtype=int)
    cooldown_until = np.full(N, -np.inf, dtype=float)
    last_from_lane = np.full(N, -1, dtype=int)
    last_lc_start = np.full(N, -np.inf, dtype=float)

    lc_events = []
    lc_dry_run_log = []
    active_pet_monitors = []
    pet_events = []

    preclip_min = 0.0
    preclip_steps = 0
    preclip_max_cars = 0
    M = MetricsMultiLane(N, v_eq, dt)
    drac_buf = np.zeros((total + 1, N)) if drac_log else None
    ttc_buf = np.full((total + 1, N), np.inf) if drac_log else None
    safety = dict(
        contact_warm=0,
        contact_obs=0,
        nonfinite=0,
        oob=0,
        teleport=0,
        max_abs_x=0.0,
        min_x=float("inf"),
        min_speed=float("inf"),
        max_speed=0.0,
    )
    x_prev = x.copy()
    v_prev = v.copy()
    x_head_pin = float(x[0]) if permanent_head else 0.0
    # 源车恢复完成后交还跟驰模型：跟驰计算不再把它当固定车，但风险统计仍排除它
    head_released = False
    head_v_start = None   # 接管那一刻源车的实际速度（避免速度跳变、保证四臂同源）

    e = np.exp(-dt / P.taur)
    sq = np.sqrt(2.0 * dt / P.taur)
    fixed_set = set(fixed_vehicles) if fixed_vehicles else set()

    # ---- Y4.1-B 方案一（1.7.3）：封道初始合法性 ----
    # 封闭车道在 x >= x_close 处不存在，初态里落在该区域的车必须挪到相邻可用车道，
    # 否则第 0 帧就是「车在墙上」。lane_close_x=None 时整段跳过，逐位不变。
    if lane_close_x is not None:
        # 🔴 按「位置交替」分配到各可用车道，不能全塞进 1 号道：
        # 实测全塞进 1 号道会让该段密度骤增，37 s 就出现慢车追尾（gap=-0.46，v=2.1/6.8）。
        _xc0 = float(lane_close_x)
        _avail = list(range(int(lane_close_n), int(n_lanes)))
        if _avail:
            _k = 0
            for _i in range(N):
                if int(lane[_i]) < int(lane_close_n) and float(x[_i]) >= _xc0:
                    _c = _avail[_k % len(_avail)]
                    _k += 1
                    lane[_i] = _c
                    y[_i] = lane_center_y(_c, lane_width)

    for k in range(total):
        t = k * dt
        t_end = (k + 1) * dt
        # 🔴 只在**预热结束之后**才接管源车。预热期让它正常跟驰，否则无事件臂与
        # 事件臂的源车从第 0 秒就分叉（事件臂被写死 v_eq、无事件臂按跟驰），
        # 四臂的源车轨迹不可比（实测 t_evt 时刻位置差 7.8 m）。
        # Y4.1-B（1.7.4）：permanent_head 时源车从 t=0 就固定（预热期也不许跑，
        # 否则 20 s × 22 m/s = 440 m 会直接越过封道点）
        if 0 in fixed_set and v_target is not None and (t >= warm or permanent_head):
            # 🔴 只有**有事件**时源车才被外部速度剖面驱动。无事件臂（v_target=None）里
            # 若仍写死 v[0]=v_eq，源车会以平衡车速追穿已因噪声降速的前车（实测 −4.97 重叠）。
            # 外部速度剖面只在事件窗口内生效；恢复完成必须**交还跟驰模型**，
            # 否则源车以 v_eq 前进会追穿前方已经堵慢的车（实测净距 −4.97 = 两车重叠）。
            _release = None
            if head_hold is not None and v_target is not None:
                _t_recover = abs(v_eq - v_target) / max(head_recover_rate, 1e-9)
                _release = warm + ramp + head_hold + _t_recover
            if permanent_head:
                # Y4.1-B（1.7.4）封道即事件：源车就是墙。
                # 不依赖 head_profile（它在 ramp 前会保持原速），直接每帧写 v=0。
                v[0] = 0.0
                acc[0] = 0.0
                _release = 0.0      # 让下面的 if 分支跳过 head_profile 写入
            if _release is None or t <= _release:
                if head_v_start is None:
                    head_v_start = float(v[0])
                v[0] = head_profile(t, v_eq, v_target, warm, ramp,
                                    hold=head_hold, recover_rate=head_recover_rate,
                                    v_start=head_v_start)
                acc[0] = 0.0
            elif not head_released:
                head_released = True
            # t > _release：不写 v[0]，源车按 HDM 正常跟驰（见下方 acc_fixed）

        # 1) 每帧步初重建车道索引（含已侵入 >=0.5 m 的换道车）
        extras_start = (
            _collect_intrusion_extras(y, lc_active, lc_from, lc_to, n_lanes, lane_width, veh_width)
            if enable_lane_change
            else None
        )
        lane_index = build_lane_index(x, lane, n_lanes=n_lanes, effective_extra=extras_start, period=period)

        # 1.4) 简化自主换道：每个整秒提名尚未换过道的车（内核在 1.5 做真实间隙判定）
        if lc_auto and enable_lane_change and n_lanes > 1:
            if abs((t % 1.0)) < dt / 2 and t >= warm:
                if lc_trigger is None:
                    lc_trigger = {}
                for _i in range(1, N):
                    if _i not in lc_done:          # 一辈子只换一次，换过的不再提名
                        lc_trigger.setdefault(_i, t)

        # 1.5) 换道触发（两条来源共用：AAD 消息许可 + 简化的自主换道）
        # ---- Y4.1-B（1.7.3）合流：封闭车道上的车必须换到编号更大的车道 ----
        # 与消息/自主换道独立成第三通道（cause="merge"），不进 lc_done、不进 v2_triggered。
        # 安全判据用 merge_b_safe（默认 3.0）：主批的 b_safe=0.01 会让停住的车永远汇不进去。
        if lane_close_x is not None and enable_lane_change and n_lanes > 1:
            _xc = float(lane_close_x)
            for _i in range(1, N):
                if int(lane[_i]) >= int(lane_close_n) or bool(lc_active[_i]):
                    continue
                _gap_to_wall = _xc - float(x[_i]) - float(P.L)
                # 只在墙前一定距离内（按自身速度算的制动距离 + 换道时长）才强制合流
                # 触发距离必须足够早：车还在动的时候才换得出去。
                # 实测（1.7.3 诊断）：按「制动距离+T_lc+20 m」触发太晚，等触发时车已排队、
                # 后车间隙只剩 0.3 m，合流 0 次 → 死锁。改为制动距离 + 2×T_lc + 150 m。
                _need = (float(v[_i]) ** 2 / (2.0 * 1.5)
                         + 2.0 * float(v[_i]) * mparams.T_lc + 150.0)
                if _gap_to_wall > _need:
                    continue
                if t < float(cooldown_until[_i]) - 1e-12:
                    continue
                _cur = int(lane[_i])
                _tgt = int(lane_close_n) if _cur < int(lane_close_n) else _cur + 1
                if _tgt >= n_lanes:
                    continue
                # 目标车道安全：间隙 >= min_gap_safe，且后车不被逼急刹（b_safe=merge_b_safe）
                _ok = True
                _ldr = lane_index.get_leader(_i, lane_id=_tgt)
                _fol = lane_index.get_follower(_i, lane_id=_tgt)
                if _ldr is not None:
                    _g = (float(x[_ldr]) - float(x[_i])) % period if period else float(x[_ldr]) - float(x[_i])
                    if _g < float(mparams.min_gap_safe):
                        _ok = False
                # 合流判据：只用间隙（前后 >= min_gap_safe）+ 后车 TTC。
                # 不用 b_safe 否决：Claude 算过 b_safe=0.01 会让停住的车永远汇不进去；
                # 而 merge_b_safe=3.0 在旁道间距 80 m 下也几乎必然否决（实测合流 0 次）。
                if _ok and _fol is not None:
                    _g2 = (float(x[_i]) - float(x[_fol])) % period if period else float(x[_i]) - float(x[_fol])
                    if _g2 < float(mparams.min_gap_safe):
                        _ok = False
                    else:
                        _closing = float(v[_fol]) - float(v[_i])
                        if _closing > 0.5 and _g2 / _closing < float(lc_ttc_min):
                            _ok = False
                if not _ok:
                    continue
                lc_active[_i] = True
                lc_from[_i] = _cur
                lc_to[_i] = _tgt
                lc_t_start[_i] = t
                lc_intruded[_i] = False
                last_lc_start[_i] = t
                lc_event_idx[_i] = len(lc_events)
                cooldown_until[_i] = float(t) + float(mparams.cooldown)
                lc_events.append(dict(
                    veh_id=int(_i), from_lane=_cur, to_lane=_tgt,
                    t_start=float(t), t_end=None,
                    x_start=float(x[_i]), x_end=None,
                    gain_self=0.0, gain_other=0.0, incentive=0.0,
                    a_new_follower=0.0, cause="merge",
                ))

        if lc_trigger and enable_lane_change and n_lanes > 1:
            # 2.4.5 限流：滚动窗口内已批准数达到上限则本帧不再批准（记录被拦次数）
            if lc_rate_max and lc_rate_max > 0:
                _lc_approved_times = [tt for tt in _lc_approved_times if tt > t - lc_rate_window]
            for _vid in list(lc_trigger.keys()):
                if t < lc_trigger[_vid] or bool(lc_active[_vid]):
                    continue
                _cur = int(lane[_vid])
                _pos = float(x[_vid])
                _v_me = float(v[_vid])
                # 候选目标车道：相邻两条（不再限定只从 0 号换出）
                for _tgt in (_cur - 1, _cur + 1):
                    if _tgt < 0 or _tgt >= n_lanes:
                        continue
                    # Y4.1-B（1.7.3）：禁止换入「即将/已经不存在」的车道
                    if lane_close_x is not None and int(_tgt) < int(lane_close_n):
                        _would_cross = (float(_pos) + max(float(_v_me), 0.0) * mparams.T_lc
                                        >= float(lane_close_x))
                        if _would_cross:
                            continue
                    _ok = True
                    for _j in range(N):
                        if _j == _vid:
                            continue
                        # 换道过渡中的车按其目标车道计入（否则会「隐身」，
                        # 导致目标车道看起来没车——实测净距 −4.98 m 仍放行）
                        if bool(lc_active[_j]):
                            _jl = int(lc_to[_j]) if int(lc_to[_j]) >= 0 else int(lane[_j])
                        else:
                            _jl = int(lane[_j])
                        if _jl != _tgt:
                            continue
                        if period:
                            _rel = (float(x[_j]) - _pos + period / 2.0) % period - period / 2.0
                        else:
                            _rel = float(x[_j]) - _pos
                        if abs(_rel) < lc_gap_min:
                            _ok = False
                            break
                        if _rel < 0:
                            _closing = float(v[_j]) - _v_me
                            if _closing > 0 and (-_rel) / _closing < lc_ttc_min:
                                _ok = False
                                break
                    if not _ok:
                        continue
                    if lc_rate_max and lc_rate_max > 0 and len(_lc_approved_times) >= lc_rate_max:
                        lc_rate_blocked += 1
                        continue
                    if lc_rate_max and lc_rate_max > 0:
                        _lc_approved_times.append(t)
                    lc_active[_vid] = True
                    lc_from[_vid] = _cur
                    lc_to[_vid] = _tgt
                    lc_t_start[_vid] = t
                    lc_intruded[_vid] = False
                    last_lc_start[_vid] = t
                    lc_event_idx[_vid] = len(lc_events)
                    lc_events.append(
                        dict(
                            veh_id=int(_vid), from_lane=_cur, to_lane=_tgt,
                            t_start=float(t), t_end=None,
                            x_start=_pos, x_end=None,
                            gain_self=0.0, gain_other=0.0, incentive=0.0,
                            a_new_follower=0.0,
                        )
                    )
                    del lc_trigger[_vid]   # 一辈子只换一次
                    lc_done.add(int(_vid))
                    break

        # 2) MOBIL 换道决策
        if enable_lane_change and n_lanes > 1 and not lc_skip_mobil:
            decs = decide_step_lane_changes(
                t=t,
                x=x,
                v=v,
                lane=lane,
                n_lanes=n_lanes,
                lc_active=lc_active,
                lc_to=lc_to,
                cooldown_until=cooldown_until,
                build_index_fn=build_lane_index,
                params=mparams,
                fixed_vehicles=fixed_vehicles,
                v0_arr=v0_arr,
                last_from_lane=last_from_lane,
                last_lc_start=last_lc_start,
                dry_run=mobil_dry_run,
                period=period,
                # perf：无过渡车时复用步初索引（AAD_FAST=0 退回每次重建）
                base_index=(lane_index if _FAST else None),
            )
            # Y4.1-B（1.7.3）：MOBIL 通道也要禁止换入封闭车道
            # （内核触发表已经禁了，但 MOBIL 是独立通道，漏了它车会自己开进死路）
            if lane_close_x is not None and decs:
                _xcM = float(lane_close_x)
                decs = [d for d in decs
                        if not (int(getattr(d, "to_lane", -1)) < int(lane_close_n)
                                and float(x[int(d.veh_id)]) + max(float(v[int(d.veh_id)]), 0.0) * mparams.T_lc
                                >= _xcM)]
            if mobil_dry_run:
                for dec in decs:
                    lc_dry_run_log.append(
                        dict(
                            step=k,
                            t=t,
                            veh_id=dec.veh_id,
                            from_lane=dec.from_lane,
                            to_lane=dec.to_lane,
                            gain_self=dec.gain_self,
                            gain_other=dec.gain_other,
                            incentive=dec.incentive,
                            a_new_follower=dec.a_new_follower,
                        )
                    )
            else:
                for dec in decs:
                    vi_id = dec.veh_id
                    lc_active[vi_id] = True
                    lc_from[vi_id] = dec.from_lane
                    lc_to[vi_id] = dec.to_lane
                    lc_t_start[vi_id] = t
                    lc_intruded[vi_id] = False
                    last_lc_start[vi_id] = t
                    lc_event_idx[vi_id] = len(lc_events)
                    lc_events.append(
                        dict(
                            veh_id=int(vi_id),
                            from_lane=int(dec.from_lane),
                            to_lane=int(dec.to_lane),
                            t_start=float(t),
                            t_end=None,
                            x_start=float(x[vi_id]),
                            x_end=None,
                            gain_self=float(dec.gain_self),
                            gain_other=float(dec.gain_other),
                            incentive=float(dec.incentive),
                            a_new_follower=float(dec.a_new_follower),
                        )
                    )

        # 3) 纵向跟驰加速度（换道过渡期全程连续，同时受双车道前车约束）
        # 预热期（t < warm）源车也必须正常跟驰：否则有事件的臂会把源车加速度置零、
        # 速度冻结在初值，与无事件臂从第 0 秒就分叉（实测位置差 7.8 m）。
        # 无事件（v_target=None）或事件已恢复完成时，**只有源车（0 号）**交还跟驰模型，
        # 其余 fixed_vehicles 必须原样保留——否则会把调用方固定的其它车一并解除。
        if head_released or v_target is None or t < warm:
            acc_fixed = tuple(v for v in fixed_vehicles if int(v) != 0)
        else:
            acc_fixed = fixed_vehicles
        # Optional experimental view for longitudinal following only.
        # Mobility decisions, controller, contact and measured risk still read the original index.
        follow_index = lane_index if longitudinal_view is None else longitudinal_view(
            k, lane_index, y, lc_active, lc_from, lc_to, lane_width, veh_width
        )
        new_acc = car_accels_multilane(
            k, hist_x, hist_v, hist_a, N, n_a, Tp, dt,
            noise, ws, wv, rng, e, sq, bmax_arr,
            lane_index=follow_index,
            lc_active=lc_active if enable_lane_change else None,
            lc_from=lc_from if enable_lane_change else None,
            lc_to=lc_to if enable_lane_change else None,
            fixed_vehicles=acc_fixed,
            v0_arr=v0_arr,
            period=period,
        )

        # ---- Y4.1-B（1.7.3）幽灵墙：封闭车道在 x_close 处视为静止障碍 ----
        # IDM 的前车来自 lane_index，改 hist_x 无效；因此直接按 IDM 公式算出
        # 「以墙为前车」的加速度，再与现有加速度取较小值（更保守）。
        # 这样墙在任何距离都可见（不是进区才突然出现），且不触碰 lane_index。
        if lane_close_x is not None and wall_from_lane:
            _xc = float(lane_close_x)
            for _i in range(N):
                if int(lane[_i]) >= int(lane_close_n):
                    continue
                # 🔴 换道过渡期的车仍受墙约束：横向移动要 T_lc=3 s，车以 20 m/s 能跑 60 m，
                # 足够越过封道点（实测穿墙 2 辆）。按 lc_from 判断它「还在不在封闭车道」。
                if bool(lc_active[_i]) and int(lc_from[_i]) >= int(lane_close_n):
                    continue          # 从非封闭车道换出，不受墙约束
                _gap_wall = _xc - float(x[_i]) - float(P.L)   # 净距
                if _gap_wall <= -float(P.L):
                    continue          # 已越过封道点（初始合法性已保证不发生）
                _vi = float(v[_i])
                _v0i = float(v0_arr[_i]) if v0_arr is not None else float(v_eq)
                _ai_wall = idm_accel_deterministic(
                    _vi, float(x[_i]), _xc + float(P.L), 0.0, v0=_v0i)
                if _ai_wall < new_acc[_i]:
                    new_acc[_i] = _ai_wall
        raw_min = float(np.min(new_acc[1:])) if N > 1 else 0.0
        if raw_min < preclip_min:
            preclip_min = raw_min
        _ex = np.sum(new_acc[1:] < -bmax_arr[1:])
        if _ex > 0:
            preclip_steps += 1
            preclip_max_cars = max(preclip_max_cars, int(_ex))

        new_acc = np.minimum(np.maximum(new_acc, -bmax_arr), P.a)

        # 挂载点：控制器接管加速度（acc_hook=None 时行为完全不变）
        if acc_hook is not None:
            new_acc = acc_hook(
                k=k, t=t_end, x=x, v=v, a_hdm=new_acc,
                lane=lane, lane_index=lane_index,
                lc_active=lc_active if enable_lane_change else None,
                lc_from=lc_from if enable_lane_change else None,
                lc_to=lc_to if enable_lane_change else None,
            )
        v_new = np.maximum(v + new_acc * dt, 0.0)
        acc = new_acc
        if msg_state is not None:
            v_new, modified = msg_state.apply(v_new, v, t_end, dt, x=x)
            if modified.any():
                acc = new_acc.copy()
                acc[modified] = (v_new[modified] - v[modified]) / dt
        x_new = x + 0.5 * (v + v_new) * dt
        v, x = v_new, x_new
        if permanent_head and 0 in fixed_set:
            # Y4.1-B（1.7.4）：源车就是墙，位置钉死在初值（否则浮点残速会漂移，
            # 实测 20 s 后漂到 x_close+4.97 m，导致「穿墙 1 辆」）
            x[0] = x_head_pin
            v[0] = 0.0

        # 4) 推进横向过渡（M3：T_lc 内线性插值 y）
        if enable_lane_change and np.any(lc_active):
            for i in range(N):
                if not lc_active[i]:
                    continue
                frac = (t_end - lc_t_start[i]) / mparams.T_lc
                y_start = lane_center_y(lc_from[i], lane_width)
                y_tgt = lane_center_y(lc_to[i], lane_width)
                if frac >= 1.0 - 1e-12:
                    y[i] = y_tgt
                    last_from_lane[i] = int(lc_from[i])
                    lane[i] = int(lc_to[i])
                    lc_active[i] = False
                    lc_from[i] = -1
                    lc_to[i] = -1
                    lc_intruded[i] = False
                    cooldown_until[i] = t_end + mparams.cooldown
                    ev_i = int(lc_event_idx[i])
                    if ev_i >= 0:
                        lc_events[ev_i]["t_end"] = float(t_end)
                        lc_events[ev_i]["x_end"] = float(x[i])
                    lc_event_idx[i] = -1
                else:
                    y[i] = y_start + frac * (y_tgt - y_start)

        hist_x[k + 1], hist_v[k + 1], hist_a[k + 1] = x, v, acc
        if record:
            hist_y[k + 1] = y
            hist_lane[k + 1] = lane
            hist_lc_active[k + 1] = lc_active

        # 5) 步末重建车道索引（含侵入 >=0.5 m 的换道车）并触发/结算 PET（M5）
        extras_end = (
            _collect_intrusion_extras(y, lc_active, lc_from, lc_to, n_lanes, lane_width, veh_width)
            if enable_lane_change
            else None
        )
        lane_index_end = build_lane_index(x, lane, n_lanes=n_lanes, effective_extra=extras_end, period=period)

        if enable_lane_change:
            # 检测首次达到横向侵入 >= 0.5 m 的换道车，建立 PET 监测器
            for i in range(N):
                if lc_active[i] and not lc_intruded[i]:
                    intr = lateral_intrusion(
                        y[i], int(lc_from[i]), int(lc_to[i]),
                        lane_width=lane_width, veh_width=veh_width,
                    )
                    if intr >= INTRUSION_THRESHOLD - 1e-12:
                        lc_intruded[i] = True
                        tgt = int(lc_to[i])
                        f_id = lane_index_end.get_follower(i, lane_id=tgt, use_effective=True)
                        if f_id is not None:
                            active_pet_monitors.append(
                                dict(
                                    lc_veh=int(i),
                                    follower=int(f_id),
                                    target_lane=tgt,
                                    t_enter=float(t_end),
                                    x_zone=float(x[i] - P.L),
                                    x_lc=float(x[i]),
                                )
                            )
            # 更新未结算的 PET 监测器
            still_active = []
            for mon in active_pet_monitors:
                f_id = mon["follower"]
                if x[f_id] >= mon["x_zone"]:
                    dx_f = float(x[f_id] - x_prev[f_id])
                    alpha = ((mon["x_zone"] - float(x_prev[f_id])) / dx_f) if dx_f > 1e-12 else 1.0
                    alpha = float(np.clip(alpha, 0.0, 1.0))
                    t_f_enter = t + alpha * dt
                    pet_val = max(0.0, t_f_enter - mon["t_enter"])
                    pet_events.append(
                        dict(
                            lc_veh=mon["lc_veh"],
                            follower=f_id,
                            target_lane=mon["target_lane"],
                            t_enter=mon["t_enter"],
                            t_follower=float(t_f_enter),
                            x_zone=mon["x_zone"],
                            pet=float(pet_val),
                        )
                    )
                else:
                    in_tgt = (int(lane[f_id]) == mon["target_lane"]) or (
                        bool(lc_active[f_id]) and int(lc_to[f_id]) == mon["target_lane"]
                    )
                    if in_tgt:
                        still_active.append(mon)
            active_pet_monitors = still_active

        # 6) 逐帧 DRAC / TTC / 前车 ID 记录（M4）
        if drac_log or record:
            if drac_log and k >= steps_warm:
                dr_frame, ttc_frame, _, ldr_frame = compute_frame_risk_multilane(
                    x, v, lane_index_end,
                    lc_active=lc_active if enable_lane_change else None,
                    lc_from=lc_from if enable_lane_change else None,
                    lc_to=lc_to if enable_lane_change else None,
                    fixed_vehicles=fixed_vehicles,
                    period=period,
                )
                drac_buf[k + 1] = dr_frame
                ttc_buf[k + 1] = ttc_frame
                hist_leader[k + 1] = ldr_frame
            elif hist_leader is not None:
                _, _, _, ldr_frame = compute_frame_risk_multilane(
                    x, v, lane_index_end,
                    lc_active=lc_active if enable_lane_change else None,
                    lc_from=lc_from if enable_lane_change else None,
                    lc_to=lc_to if enable_lane_change else None,
                    fixed_vehicles=fixed_vehicles,
                    period=period,
                )
                hist_leader[k + 1] = ldr_frame

        # 7) 全程安全检查
        if not (np.all(np.isfinite(x)) and np.all(np.isfinite(v))):
            safety["nonfinite"] += 1
        else:
            ax = float(np.max(np.abs(x)))
            if ax > safety["max_abs_x"]:
                safety["max_abs_x"] = ax
            if float(np.min(x)) < -1.0:
                safety["oob"] += 1
            dx_step = np.abs(x - x_prev)
            vlim = 1.05 * np.maximum(np.abs(v_prev), np.abs(v)) * dt + 1e-9
            if int(np.sum(dx_step > vlim)) > 0:
                safety["teleport"] += 1
                safety["teleport_cars"] = safety.get("teleport_cars", 0) + int(np.sum(dx_step > vlim))
            safety["min_speed"] = min(safety["min_speed"], float(np.min(v)))
            safety["max_speed"] = max(safety["max_speed"], float(np.max(v)))
            safety["min_x"] = min(safety.get("min_x", float("inf")), float(np.min(x)))
            x_prev = x.copy()
            v_prev = v.copy()

        # AAD 1.5.0：改用独立的全车对二维环形包围盒检测（Gemini r33 指定）。
        # 旧写法按 lane_index.effective 取相邻车、用未取模的 x 算间距：车队铺满
        # 一圈时会爆出数千帧假接触（实测 s202 contact_obs=8404），且按车道分组
        # 会漏掉「两侧同时并入同一车道」的碰撞（s202 的 258/196）。
        n_contact = count_2d_contacts(x, y, P.L, veh_width, period)
        if n_contact:
            if k < steps_warm:
                safety["contact_warm"] += n_contact
            else:
                safety["contact_obs"] += n_contact

        M.update(
            k, x, v, steps_warm, lane_index_end,
            lc_active=lc_active if enable_lane_change else None,
            lc_from=lc_from if enable_lane_change else None,
            lc_to=lc_to if enable_lane_change else None,
            fixed_vehicles=fixed_vehicles,
            period=period,
        )

    out = dict(
        v_eq=v_eq,
        s_eq=s_eq,
        preclip_min=preclip_min,
        preclip_steps=preclip_steps,
        preclip_max_cars=preclip_max_cars,
        hist_x=hist_x if record else None,
        hist_v=hist_v if record else None,
        hist_a=hist_a if record else None,
        hist_y=hist_y if record else None,
        hist_lane=hist_lane if record else None,
        hist_lc_active=hist_lc_active if record else None,
        hist_leader=hist_leader if (record or drac_log) else None,
        lc_events=lc_events,
        lc_rate_blocked=lc_rate_blocked,
        lc_trigger_pending=len(lc_trigger) if lc_trigger else 0,
        lc_dry_run_log=lc_dry_run_log,
        pet_events=pet_events,
        dt=dt,
        steps_warm=steps_warm,
        n_lanes=n_lanes,
        enable_lane_change=bool(enable_lane_change),
    )
    out.update(M.as_dict())
    out["safety"] = safety
    if drac_log:
        out["drac"] = drac_buf
        out["ttc"] = ttc_buf
    return out


# ---------------- M4 / M5 / M6 / M8 统计与校验工具 ----------------
def extract_segments(res, k_src, cars=None, dt=None, drac_th=DRAC_THRESHOLD, merge_gap_s=MERGE_GAP_S, mask_lc=False):
    """全域逐车切段（M4：不因前车 ID 切换拆段），返回 [(k_start, k_end, dur, x_start, car)]。

    mask_lc=True 仅用于设计稿 §3.3 要求的「剔除过渡期」敏感性对照，不得替代主结果。
    """
    dt = float(res.get("dt", P.dt) if dt is None else dt)
    hx = res["hist_x"]
    drac = res["drac"]
    if mask_lc and res.get("hist_lc_active") is not None:
        drac = drac.copy()
        drac[res["hist_lc_active"]] = 0.0
    N = hx.shape[1]
    if cars is None:
        cars = range(1, N)
    out = []
    for i in cars:
        for a, b, dd in count_episodes(drac[k_src:, i], dt, th=drac_th, merge_gap_s=merge_gap_s):
            k = a + k_src
            x_start = float(hx[min(k + 1, len(hx) - 1), i])
            out.append((int(k), int(b + k_src), float(dd), x_start, int(i)))
    return out


def analyze_zone(res, k_src, lo=ZONE_LO, hi=ZONE_HI, cars=None, dt=None, drac_th=DRAC_THRESHOLD, merge_gap_s=MERGE_GAP_S):
    """目标区风险归属与附加指标汇总（M4 / M5 / M6）。

    - 归属判据：事件起始帧纵向位置 x_start 落在 [lo, hi]，不看车道，后续换道不改变归属。
    - 同时输出：窗内换道车次与比例、固定队列在窗内的暴露时长、剔除过渡期敏感性对照、PET 辅助汇总。
    """
    dt = float(res.get("dt", P.dt) if dt is None else dt)
    hx = res["hist_x"]
    N = hx.shape[1]
    cars_list = list(range(1, N)) if cars is None else list(cars)

    segs_main = extract_segments(res, k_src, cars=cars_list, dt=dt, drac_th=drac_th, merge_gap_s=merge_gap_s, mask_lc=False)
    in_zone = [s for s in segs_main if lo <= s[3] <= hi]
    overflow_up = [s for s in segs_main if s[3] > hi]
    overflow_down = [s for s in segs_main if s[3] < lo]

    segs_excl_lc = extract_segments(res, k_src, cars=cars_list, dt=dt, drac_th=drac_th, merge_gap_s=merge_gap_s, mask_lc=True)
    in_zone_excl_lc = [s for s in segs_excl_lc if lo <= s[3] <= hi]

    # 窗内暴露时长（车·秒）与超阈风险暴露时长
    in_window_mask = (hx[k_src:, cars_list] >= lo) & (hx[k_src:, cars_list] <= hi)
    zone_car_seconds = float(in_window_mask.sum() * dt)
    cohort_entered = int(np.sum(np.any(in_window_mask, axis=0)))
    if res.get("drac") is not None:
        dr_win = res["drac"][k_src:, cars_list]
        zone_risk_seconds = float(np.sum(in_window_mask & (dr_win >= drac_th)) * dt)
    else:
        zone_risk_seconds = 0.0

    # 窗内换道车次与比例（事件起始时刻 >= k_src*dt 且 x_start 落在 [lo, hi]）
    t_src = k_src * dt
    cars_set = set(cars_list)
    zone_lcs = [
        ev for ev in res.get("lc_events", [])
        if ev["veh_id"] in cars_set and ev["t_start"] >= t_src - 1e-12 and (lo <= ev["x_start"] <= hi)
    ]
    zone_lc_vehicles = len({ev["veh_id"] for ev in zone_lcs})
    zone_lc_ratio = (float(zone_lc_vehicles) / float(cohort_entered)) if cohort_entered > 0 else 0.0

    # M5 PET 辅助指标单列（不进主结局）
    pets = [float(ev["pet"]) for ev in res.get("pet_events", []) if ev["t_enter"] >= t_src - 1e-12]
    pet_aux = dict(
        count=len(pets),
        min=float(min(pets)) if pets else None,
        median=float(np.median(pets)) if pets else None,
        values=pets,
    )

    return dict(
        zone=[float(lo), float(hi)],
        total_all=len(segs_main),
        in_zone=len(in_zone),
        overflow_up=len(overflow_up),
        overflow_down=len(overflow_down),
        in_zone_segments=in_zone,
        in_zone_excl_lc_sensitivity=len(in_zone_excl_lc),
        zone_cohort_vehicles=cohort_entered,
        zone_lc_count=len(zone_lcs),
        zone_lc_vehicles=zone_lc_vehicles,
        zone_lc_ratio=zone_lc_ratio,
        zone_car_seconds=zone_car_seconds,
        zone_risk_exposure_seconds=zone_risk_seconds,
        pet_auxiliary=pet_aux,
    )


def compute_lane_change_rate(res, t_start=0.0, t_end=None, cars=None):
    """计算换道频率（次/车/公里），用于 M8 宏观合理性校验。"""
    dt = float(res.get("dt", P.dt))
    hx = res["hist_x"]
    total_steps = hx.shape[0] - 1
    N = hx.shape[1]
    k0 = max(0, int(round(t_start / dt)))
    k1 = total_steps if t_end is None else min(total_steps, int(round(t_end / dt)))
    cars_list = list(range(1, N)) if cars is None else list(cars)
    cars_set = set(cars_list)
    t0 = k0 * dt
    t1 = k1 * dt

    n_lc = sum(
        1 for ev in res.get("lc_events", [])
        if ev["veh_id"] in cars_set and (t0 - 1e-12 <= ev["t_start"] <= t1 + 1e-12)
    )
    dist_m = float(np.sum(np.maximum(hx[k1, cars_list] - hx[k0, cars_list], 0.0)))
    veh_km = dist_m / 1000.0
    rate = (n_lc / veh_km) if veh_km > 0.0 else 0.0
    return dict(rate_per_veh_km=float(rate), n_changes=int(n_lc), total_veh_km=float(veh_km))


def detect_ping_pong(lc_events, window_s=10.0):
    """检测同一车辆在 window_s（默认 10 s）内是否发生原路来回切（A->B 后 B->A）。"""
    by_veh = {}
    for ev in lc_events:
        by_veh.setdefault(ev["veh_id"], []).append(ev)
    violations = []
    for vid, evs in by_veh.items():
        evs_sorted = sorted(evs, key=lambda e: e["t_start"])
        for a, b in zip(evs_sorted[:-1], evs_sorted[1:]):
            if a["from_lane"] == b["to_lane"] and a["to_lane"] == b["from_lane"]:
                dt_start = b["t_start"] - a["t_start"]
                if dt_start < window_s - 1e-12:
                    violations.append(
                        dict(veh_id=vid, first=a, second=b, dt_start=float(dt_start))
                    )
    return violations
