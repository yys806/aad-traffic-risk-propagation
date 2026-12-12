"""AAD 仿真内核的逐位等价向量化实现（perf/numpy-vec，AAD_FAST=1 时启用）。

原则：
- 每个函数都与 hdm_core_v3 中对应的原实现逐位一致；原实现保留，AAD_FAST=0 走原路径。
- 只对「非换道过渡车」这一主体做数组运算；换道过渡车、无前车车等少数情况仍逐车调用原函数。
- 浮点表达式保持与原实现相同的运算顺序与结合方式；Python 内建 max/min 用 np.where 精确复刻
  （max(a, b) 返回 a，除非 b > a；min(a, b) 返回 a，除非 b < a）。
- 原实现里对 numpy 标量做的 `x ** 2`，数组上会走 x*x 快路径、与标量 pow 差 1 ULP，
  因此这一项逐元素用 numpy 标量计算（_pow2_scalar），与原实现在构造上完全相同。
"""
import numpy as np

from hdm_core_v2 import P, beta, idm_acc


def _pow2_scalar(arr):
    """逐元素用 numpy float64 标量的 ** 2（与原实现标量语义完全相同）。"""
    return np.fromiter((q ** 2 for q in arr), dtype=float, count=len(arr))


def leader1_nonlc(lane_index):
    """非换道车在本车道 effective 视图中的最近前车（n_a=1），无则 -1。

    与 LaneIndex.get_leaders(i, n_a=1, use_effective=True) 对「i 在其所在车道
    effective 列表中」的车完全一致：前车 = order[pos-1]；pos=0 时环形取 order[-1]、
    非环形无前车；列表只有本车时无前车。结果缓存在 lane_index 上（索引建好后不再变）。
    """
    cached = getattr(lane_index, "_fast_leader1", None)
    if cached is not None:
        return cached
    n = len(lane_index.x)
    ldr = np.full(n, -1, dtype=np.int64)
    for l_id in range(lane_index.n_lanes):
        order = lane_index.effective[l_id]
        m = len(order)
        if m < 2:
            continue
        arr = np.asarray(order, dtype=np.int64)
        prev = np.roll(arr, 1)
        if lane_index.period is None:
            prev[0] = -1
        own = lane_index.lane[arr] == l_id
        ldr[arr[own]] = prev[own]
    # 只写本车道 == l_id 的车（换道车可能同时出现在两条车道的 effective 列表里）；
    # 调用方只对非换道车使用本数组，并会再次校验「本车确在本车道列表中」。
    lane_index._fast_leader1 = ldr
    return ldr


def _in_own_lane_effective(lane_index, ids):
    """校验 ids 中每辆车都在其 lane 所在车道的 effective 列表里（leader1_nonlc 的前提）。"""
    lane = lane_index.lane
    # 步骤 G：索引由 lane_index_build_fast 建成时，用其成员矩阵（与 pos_effective 同为构造时快照、
    # 内容一致）整列判定；车道号越界（原实现会按 Python 负下标/越界语义处理）时走下面原循环。
    member = getattr(lane_index, "_fast_eff_member", None)
    if member is not None:
        ids_a = np.asarray(ids, dtype=np.int64)
        if len(ids_a) == 0:
            return True
        li = lane[ids_a]
        if int(li.min()) >= 0 and int(li.max()) < member.shape[0] and int(ids_a.max()) < member.shape[1] \
                and int(ids_a.min()) >= 0:
            return bool(member[li, ids_a].all())
    for i in ids:
        if int(i) not in lane_index.pos_effective[int(lane[i])]:
            return False
    return True


# ---------------- 步骤 E：LaneIndex 数组化构造 ----------------
def lane_index_build_fast(li, effective_extra):
    """LaneIndex.__init__ 的数组化版本（逐位等价），成功返回 True；前提不满足返回 False（调用方走原实现）。

    等价性依据：
    - 排序键：原实现 _sort_key 对每车做 Python float 的 `x % period`（>= period 归 0.0）后取负；
      这里用 np.remainder 整列计算。实测 np.remainder 与 Python float / numpy 标量取模逐位相同
      （CPython float_rem 与 npy_divmod 同为 fmod 加同号修正、零值 copysign）。
    - 排序：原实现按 (sort_key, idx) 升序；idx 全不相同，故是全序、结果唯一。这里对按车号升序的
      候选做 kind="stable" 的 argsort（同键保持车号升序），与之相同；-0.0 与 0.0 两边都视为相等。
    - 键含 NaN/inf、车道号越界、附加车号越界时，Python 与 numpy 的语义可能不同，一律回退原实现。
    - effective 的「有 extras 才新建列表，否则与 primary 是同一对象」的别名关系照原样保留。
    """
    x, lane, n_lanes, per = li.x, li.lane, li.n_lanes, li.period
    N = len(x)
    if x.ndim != 1 or lane.ndim != 1 or len(lane) != N:
        return False
    if N and (int(lane.min()) < 0 or int(lane.max()) >= n_lanes):
        return False
    if per is None:
        key = -x
    else:
        xm = np.remainder(x, per)
        xm[xm >= per] = 0.0
        key = -xm
    if not np.all(np.isfinite(key)):
        return False

    primary, effective = [], []
    pos_p, pos_e, neg_p, neg_e = [], [], [], []
    member = np.zeros((n_lanes, N), dtype=bool)
    for l_id in range(n_lanes):
        ids = np.flatnonzero(lane == l_id)
        o = ids[np.argsort(key[ids], kind="stable")]
        lst = o.tolist()
        primary.append(lst)
        pos_p.append(dict(zip(lst, range(len(lst)))))
        neg_p.append(key[o].tolist())

        extras = effective_extra.get(l_id, ()) if effective_extra else ()
        if extras:
            ex = [int(q) for q in extras]
            for q in ex:
                if q < 0 or q >= N:
                    return False
            u = np.union1d(ids, np.asarray(ex, dtype=ids.dtype))
            oe = u[np.argsort(key[u], kind="stable")]
            elst = oe.tolist()
            effective.append(elst)
            pos_e.append(dict(zip(elst, range(len(elst)))))
            neg_e.append(key[oe].tolist())
            member[l_id, oe] = True
        else:
            effective.append(lst)
            pos_e.append(pos_p[l_id])
            neg_e.append(neg_p[l_id])
            member[l_id, o] = True

    li.primary, li.effective = primary, effective
    li.pos_primary, li.pos_effective = pos_p, pos_e
    li._neg_x_primary, li._neg_x_effective = neg_p, neg_e
    li._fast_eff_member = member      # member[L, i]：i 在 effective[L] 中（构造时快照，与 pos_effective 同步）
    return True


# ---------------------------------------------------------------- 创新记录/回放（1.5.0）
# 目的：让 B0（无事件、不固定 0 号车）复用 A0 实际抽到的随机数，消掉
# 「固定车跳过抽样 → 两臂随机流错位」导致的伪分叉（见 record/1.5.0）。
# 默认全部为 None：不记录、不回放，走原路径，逐位不变。
_INNOV_REC = None       # dict: 步号 k -> (ids, z[m,2])，跑完再拼成数组
_INNOV_PLAY = None      # (n_step, N, 2) float32：B0 从这里取
_INNOV_FILL = None      # 回放遇到 A0 未抽的格（如事件期 0 号车）时的补充流


def innov_start(mode: str, source=None, fill_seed: int = 20261212):
    """开启记录或回放。mode: "record" | "play"。"""
    global _INNOV_REC, _INNOV_PLAY, _INNOV_FILL
    if mode == "record":
        _INNOV_REC = {}
        _INNOV_PLAY = None
        _INNOV_FILL = None
        return _INNOV_REC
    if mode == "play":
        buf = np.asarray(source, dtype=np.float32)
        if buf.ndim != 3 or buf.shape[2] != 2:
            raise ValueError(f"创新缓冲形状应为 (n_step, N, 2)，实际 {buf.shape}")
        _INNOV_PLAY = buf
        _INNOV_REC = None
        _INNOV_FILL = np.random.default_rng(int(fill_seed))
        return _INNOV_PLAY
    raise ValueError(f"未知 mode: {mode}")


def innov_stop(n_step: int = 0, n_veh: int = 0):
    """关闭记录/回放。记录模式下把字典拼成 (n_step, N, 2) 数组返回（未抽的格为 NaN）。"""
    global _INNOV_REC, _INNOV_PLAY, _INNOV_FILL
    rec = _INNOV_REC
    out = None
    if rec is not None:
        if not n_step:
            n_step = (max(rec) + 1) if rec else 0
        if not n_veh:
            n_veh = max((int(ids.max()) + 1) for ids, _ in rec.values()) if rec else 0
        out = np.full((int(n_step), int(n_veh), 2), np.nan, dtype=np.float32)
        for k, (ids, z) in rec.items():
            out[int(k), ids, :] = z
    _INNOV_REC = _INNOV_PLAY = _INNOV_FILL = None
    return out


def car_accels_multilane_fast(
    k, hist_x, hist_v, hist_a, N, n_a, Tp, dt, noise, ws, wv, rng, e, sq, bmax_arr,
    lane_index, lc_active=None, lc_from=None, lc_to=None, fixed_vehicles=(0,), v0_arr=None,
    period=None, _orig=None
):
    """hdm_core_v3.car_accels_multilane 的向量化版本（n_a=1、v0_arr=None 时启用）。

    其余配置直接回退原实现（_orig）。随机数：原实现按车号升序、每车先 ws 后 wv
    各抽一次标准正态；这里先确定哪些车抽样，再一次性按同样顺序批量抽取
    （Generator.standard_normal(m) 与 m 次标量抽样序列逐位相同、状态相同）。
    """
    from hdm_core_v3 import _hdm_accel_for_leaders
    if n_a != 1 or v0_arr is not None:
        return _orig(k, hist_x, hist_v, hist_a, N, n_a, Tp, dt, noise, ws, wv, rng, e, sq, bmax_arr,
                     lane_index, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to,
                     fixed_vehicles=fixed_vehicles, v0_arr=v0_arr, period=period)

    new_acc = np.zeros(N)
    dly = Tp / dt
    n_int = np.floor(dly).astype(int)
    w_frac = dly - n_int
    fixed_mask = np.zeros(N, dtype=bool)
    if fixed_vehicles:
        for f in fixed_vehicles:
            fixed_mask[int(f)] = True

    k_d = np.maximum(k - n_int, 0)
    k_d2 = np.maximum(k - n_int - 1, 0)
    ar = np.arange(N)
    W = w_frac
    xi = (1 - W) * hist_x[k_d, ar] + W * hist_x[k_d2, ar]
    vi = (1 - W) * hist_v[k_d, ar] + W * hist_v[k_d2, ar]
    ai = (1 - W) * hist_a[k_d, ar] + W * hist_a[k_d2, ar]

    if lc_active is not None:
        lc_mask = np.asarray(lc_active, dtype=bool) & ~fixed_mask
    else:
        lc_mask = np.zeros(N, dtype=bool)
    nonlc = ~fixed_mask & ~lc_mask
    nonlc_ids = np.nonzero(nonlc)[0]
    if not _in_own_lane_effective(lane_index, nonlc_ids):
        return _orig(k, hist_x, hist_v, hist_a, N, n_a, Tp, dt, noise, ws, wv, rng, e, sq, bmax_arr,
                     lane_index, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to,
                     fixed_vehicles=fixed_vehicles, v0_arr=v0_arr, period=period)
    ldr_all = leader1_nonlc(lane_index)

    # 换道车：逐车取两条车道的前车（与原实现同一查询）
    lc_ids = np.nonzero(lc_mask)[0]
    lc_leaders = {}
    for i in lc_ids:
        i = int(i)
        lo = lane_index.get_leaders(i, lane_id=int(lc_from[i]), n_a=n_a, use_effective=True)
        lt = lane_index.get_leaders(i, lane_id=int(lc_to[i]), n_a=n_a, use_effective=True)
        lc_leaders[i] = (lo, lt)

    # 抽样车：非换道且有前车；换道且任一车道有前车
    draw = np.zeros(N, dtype=bool)
    draw[nonlc_ids] = ldr_all[nonlc_ids] >= 0
    for i, (lo, lt) in lc_leaders.items():
        if lo or lt:
            draw[i] = True
    if noise:
            d_ids = np.nonzero(draw)[0]
            m = len(d_ids)
            if m:
                if _INNOV_PLAY is not None:
                    # 回放：优先用 A0 在 (k, 车号) 抽到的值；A0 那格没抽（如事件期 0 号车）
                    # 就用独立的补充流，绝不动主 RNG，保持 A0 自己逐位不变。
                    z = np.array(_INNOV_PLAY[k, d_ids, :], dtype=np.float64)
                    miss = ~np.isfinite(z).all(axis=1)
                    if miss.any():
                        z[miss] = _INNOV_FILL.standard_normal((int(miss.sum()), 2))
                else:
                    z = rng.standard_normal(2 * m).reshape(m, 2)
                if _INNOV_REC is not None:
                    _INNOV_REC[int(k)] = (d_ids, np.array(z, dtype=np.float32))
                ws[d_ids] = e * ws[d_ids] + sq * z[:, 0]
                wv[d_ids] = e * wv[d_ids] + sq * z[:, 1]

    # 非换道、无前车：自由流（逐车，罕见）
    for i in nonlc_ids[ldr_all[nonlc_ids] < 0]:
        i = int(i)
        v0_eff = P.v0
        new_acc[i] = P.a * (1.0 - (min(max(vi[i], 0.0), v0_eff) / v0_eff) ** 4)

    # 非换道、有前车：向量化 _hdm_accel_for_leaders（n_a=1、v0_i=None 分支）
    G = nonlc_ids[ldr_all[nonlc_ids] >= 0]
    if len(G):
        j = ldr_all[G]
        wg = W[G]
        kd, kd2 = k_d[G], k_d2[G]
        xg, vg, ag = xi[G], vi[G], ai[G]
        xj = (1 - wg) * hist_x[kd, j] + wg * hist_x[kd2, j]
        vj = (1 - wg) * hist_v[kd, j] + wg * hist_v[kd2, j]
        dx = xj - xg
        if period is not None:
            dx = dx % period
        s_cum = dx - P.L * 1
        s1 = np.where(0.2 > s_cum, 0.2, s_cum)                 # max(s_cum, 0.2)
        dv1 = vg - vj
        if noise:
            s_est = s1 * np.exp(P.Vs * ws[G])
            dv_est = dv1 + s1 * P.rc * wv[G]
        else:
            s_est, dv_est = s1, dv1
        Tg = Tp[G]
        t_ = s_est - Tg * dv_est
        s_pr = np.where(0.1 > t_, 0.1, t_)                      # max(., 0.1)
        v_pr = vg + Tg * ag
        bt_i = beta(1)
        sb_i = np.sqrt(bt_i)
        s0r_i, Tr_i = P.s0 / sb_i, P.T / sb_i
        vcl = np.where(0.0 > v_pr, 0.0, v_pr)                   # max(v_pr, 0.0)
        afree_i = P.a * (1.0 - (vcl / P.v0) ** 4)
        # idm_acc(v_pr, max(s_pr, 1e-3), dv_est, s0r_i, Tr_i)，逐项展开、顺序不变
        s_arg = np.where(1e-3 > s_pr, 1e-3, s_pr)
        afree2 = P.a * (1.0 - (v_pr / P.v0) ** 4)
        sst = s0r_i + v_pr * Tr_i + v_pr * dv_est / (2.0 * np.sqrt(P.a * P.b))
        ss = np.maximum(sst, 0.0)
        ratio = ss / np.maximum(s_arg, 1e-6)
        aint2 = -P.a * _pow2_scalar(ratio)
        aint_i = (afree2 + aint2) - afree_i
        lo_b = -(bmax_arr[G] + afree_i)
        aint_i = np.where(lo_b > aint_i, lo_b, aint_i)          # max(aint_i, lo_b)
        new_acc[G] = afree_i + aint_i

    # 换道车：逐车调用原函数（ws/wv 已按原顺序更新）
    for i, (lo, lt) in lc_leaders.items():
        w_i = w_frac[i]
        acc_orig = _hdm_accel_for_leaders(
            i, lo, k_d[i], k_d2[i], w_i, xi[i], vi[i], ai[i],
            hist_x, hist_v, n_a, Tp[i], noise, ws[i], wv[i], bmax_arr[i], v0_i=None,
            period=period)
        acc_tgt = _hdm_accel_for_leaders(
            i, lt, k_d[i], k_d2[i], w_i, xi[i], vi[i], ai[i],
            hist_x, hist_v, n_a, Tp[i], noise, ws[i], wv[i], bmax_arr[i], v0_i=None,
            period=period)
        new_acc[i] = min(acc_orig, acc_tgt)
    return new_acc


# ---------------- 步骤 B：整帧风险与观测期指标 ----------------
def _split_cars(lane_index, N, lc_active, fixed_vehicles):
    fixed_mask = np.zeros(N, dtype=bool)
    if fixed_vehicles:
        for f in fixed_vehicles:
            fixed_mask[int(f)] = True
    if lc_active is not None:
        lc_mask = np.asarray(lc_active, dtype=bool) & ~fixed_mask
    else:
        lc_mask = np.zeros(N, dtype=bool)
    nonlc_ids = np.nonzero(~fixed_mask & ~lc_mask)[0]
    lc_ids = np.nonzero(lc_mask)[0]
    return fixed_mask, nonlc_ids, lc_ids


def _gap_vec(dx, period):
    """hdm_core_v3._periodic_gap 的数组版（同一表达式）。"""
    if period is None:
        return dx - P.L
    return (dx % period) - P.L


def compute_frame_risk_multilane_fast(x, v, lane_index, lc_active=None, lc_from=None, lc_to=None,
                                      fixed_vehicles=(0,), period=None, _orig=None):
    """hdm_core_v3.compute_frame_risk_multilane 的向量化版本（非换道车数组化，换道车逐车原逻辑）。"""
    from hdm_core_v3 import _periodic_gap
    N = len(x)
    _, nonlc_ids, lc_ids = _split_cars(lane_index, N, lc_active, fixed_vehicles)
    if not _in_own_lane_effective(lane_index, nonlc_ids):
        return _orig(x, v, lane_index, lc_active=lc_active, lc_from=lc_from, lc_to=lc_to,
                     fixed_vehicles=fixed_vehicles, period=period)
    drac = np.zeros(N)
    ttc = np.full(N, np.inf)
    gap_arr = np.full(N, np.inf)
    leader_ids = np.full(N, -1, dtype=int)
    ldr_all = leader1_nonlc(lane_index)
    G = nonlc_ids[ldr_all[nonlc_ids] >= 0]
    if len(G):
        j = ldr_all[G]
        leader_ids[G] = j
        g = _gap_vec(x[j] - x[G], period)
        gap_arr[G] = g
        dvv = v[G] - v[j]
        m = (g > 0.0) & (dvv > 0.0)
        Gm, gm, dm = G[m], g[m], dvv[m]
        drac[Gm] = dm * dm / (2.0 * gm)
        ttc[Gm] = gm / dm
    for i in lc_ids:
        i = int(i)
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


def metrics_update_fast(M, k, x, v, steps_warm, lane_index, lc_active=None, lc_from=None, lc_to=None,
                        fixed_vehicles=(0,), period=None, _orig=None):
    """MetricsMultiLane.update 的向量化版本。每车状态互相独立，contact_frames 为整数和，
    因此非换道车数组化、换道车逐车原逻辑，结果与原循环逐位一致。"""
    from hdm_core_v3 import _periodic_gap, DRAC_THRESHOLD
    if k < steps_warm:
        return
    N = M.N
    _, nonlc_ids, lc_ids = _split_cars(lane_index, N, lc_active, fixed_vehicles)
    if not _in_own_lane_effective(lane_index, nonlc_ids):
        return _orig(k, x, v, steps_warm, lane_index, lc_active=lc_active, lc_from=lc_from,
                     lc_to=lc_to, fixed_vehicles=fixed_vehicles, period=period)
    dr_all = np.zeros(N)
    ldr_all = leader1_nonlc(lane_index)
    G = nonlc_ids[ldr_all[nonlc_ids] >= 0]
    if len(G):
        j = ldr_all[G]
        gap = _gap_vec(x[j] - x[G], period)
        mg = M.min_gap[G]
        M.min_gap[G] = np.where(gap < mg, gap, mg)              # min(min_gap, gap)
        M.contact_frames += int(np.count_nonzero(gap <= 0.0))
        dv = v[G] - v[j]
        m = (gap > 0) & (dv > 0)
        drg = np.zeros(len(G))
        drg[m] = dv[m] * dv[m] / (2.0 * gap[m])
        dr_all[G] = drg
    for i in lc_ids:
        i = int(i)
        ldr_o = lane_index.get_leader(i, lane_id=int(lc_from[i]), use_effective=True)
        ldr_t = lane_index.get_leader(i, lane_id=int(lc_to[i]), use_effective=True)
        dr = 0.0
        contact = False
        for ldr in (ldr_o, ldr_t):
            if ldr is None:
                continue
            gap = _periodic_gap(x[ldr] - x[i], period)
            M.min_gap[i] = min(M.min_gap[i], gap)
            if gap <= 0.0:
                contact = True
            dv = v[i] - v[ldr]
            dr_l = (dv * dv / (2.0 * gap)) if (gap > 0 and dv > 0) else 0.0
            if dr_l > dr:
                dr = dr_l
        if contact:
            M.contact_frames += 1
        dr_all[i] = dr
    A = np.concatenate([nonlc_ids, lc_ids]) if len(lc_ids) else nonlc_ids
    dr = dr_all[A]
    md = M.max_drac[A]
    M.max_drac[A] = np.where(dr > md, dr, md)                   # max(max_drac, dr)
    hit = dr >= DRAC_THRESHOLD
    Ah = A[hit]
    if len(Ah):
        M.drac_run[Ah] += M.dt
        run = M.drac_run[Ah]
        dmr = M.drac_max_run[Ah]
        M.drac_max_run[Ah] = np.where(run > dmr, run, dmr)      # max(drac_max_run, drac_run)
    M.drac_run[A[~hit]] = 0.0
    fa = M.first_arrival[A]
    arr = np.isnan(fa) & (v[A] < M.v_eq - 0.5)
    if np.any(arr):
        M.first_arrival[A[arr]] = (k + 1) * M.dt - steps_warm * M.dt


# ---------------- 步骤 D：MOBIL 整步决策 ----------------
def _same_primary_inputs(idx, x, lane, n_lanes, period):
    """idx 的 primary 视图是否必然与「用 (x, lane, n_lanes, period) 新建索引」的 primary 相同。"""
    if idx is None:
        return False
    if int(getattr(idx, "n_lanes", -1)) != int(n_lanes):
        return False
    _p = None if period is None else float(period)
    if getattr(idx, "period", "missing") != _p:
        return False
    if not (idx.x is x or np.array_equal(idx.x, np.asarray(x, dtype=float))):
        return False
    if not np.array_equal(idx.lane, np.asarray(lane, dtype=int)):
        return False
    return True


# 步骤 F 开关：True 时激励/安全准则数组化；False 时过门车整车走原逐车评估（第一轮做法），影子对拍用
_MOBIL_VEC = True
_IDM_DEN = 2.0 * np.sqrt(P.a * P.b)     # 与 idm_accel_deterministic 里的 2.0 * np.sqrt(a * b) 同式（np.float64）


def _pow4_pyfloat(arr):
    """逐元素用 Python float 的 ** 4（原实现 (v_clamped / v0) ** 4 的两侧都是 Python float）。"""
    return np.fromiter((q ** 4 for q in arr.tolist()), dtype=float, count=len(arr))


def _idm_det_vec(vv, sx, has_l, lx, lv, afree):
    """mobil.idm_accel_deterministic（默认参数）的逐元素等价版本。

    afree 为每行的自由流项 a * (1 - (v_clamped / v0) ** 4)（调用方按原式逐元素算好）；
    has_l=False 的行返回 afree（原式 leader_x is None 分支）。其余按原式：
      s = (lx - sx) - L；s <= 0 返回 -1e6；
      ss = max((s0 + vc*T) + (vc*dv) / (2*sqrt(a*b)), 0)；aint = (-a) * (ss / max(s, 1e-6)) ** 2。
    max(p, q) 用 np.where(q > p, q, p) 复刻；**2 逐元素走 numpy 标量（原式 ss 是 np.float64）。
    """
    out = afree.copy()
    m = np.nonzero(has_l)[0]
    if len(m):
        s = (lx[m] - sx[m]) - P.L
        vm = vv[m]
        vc = np.where(0.0 > vm, 0.0, vm)
        dv = vm - lv[m]
        ss = (P.s0 + vc * P.T) + (vc * dv) / _IDM_DEN
        ss = np.where(0.0 > ss, 0.0, ss)
        ratio = ss / np.where(1e-6 > s, 1e-6, s)
        r = afree[m] + (-P.a) * _pow2_scalar(ratio)
        r[s <= 0.0] = -1e6
        out[m] = r
    return out


def _mobil_eval_pairs_fast(pv, pc, nl, nf, lane_a, plane, ppos, plen, ordrs, x, v, params, v0_arr):
    """对已过第 1 段净距门的 (车, 候选车道) 对，数组化计算 evaluate_candidate_lane 的第 2–4 段与
    两条准则，并按 decide_vehicle_lane_change 的候选顺序选 best，返回获批决策（MobilDecision）。

    前提（调用方保证）：环形（period 非 None）；每辆车都在其 lane 对应的 primary 列表中；
    nl/nf 为跨车道 primary 查询结果（-1 表示无）。与原实现的对应：
    - old_leader/old_follower：本车道 primary 中 pos∓1（环形取模），列表只有本车时为 None；
    - idm_accel_deterministic 见 _idm_det_vec；gain/incentive 的加法顺序与原式相同；
    - 准则：有新后车且 a_new_nf < -b_safe 拒绝；incentive < a_th 拒绝；
    - best：偶数车号按 [cur-1, cur+1]、奇数按 [cur+1, cur-1]，后者仅当 incentive > best + 1e-12 时替换。
    """
    from mobil import MobilDecision
    m = len(pv)
    if m == 0:
        return []
    N = len(x)
    cur = lane_a[pv]
    ol = np.full(m, -1, dtype=np.int64)
    of = np.full(m, -1, dtype=np.int64)
    for l_id in range(len(ordrs)):
        n = int(plen[l_id])
        if n < 2:
            continue
        s = np.nonzero(cur == l_id)[0]
        if not len(s):
            continue
        p = ppos[pv[s]]
        ol[s] = ordrs[l_id][(p - 1) % n]
        of[s] = ordrs[l_id][(p + 1) % n]

    hnl, hnf, hol, hof = nl >= 0, nf >= 0, ol >= 0, of >= 0
    # 自由流项：只对用到的车（本车、新后车、旧后车）逐车算一次
    need = np.unique(np.concatenate([pv, nf[hnf], of[hof]]))
    vn = v[need]
    vcn = np.where(0.0 > vn, 0.0, vn)
    if v0_arr is None:
        v0n = np.full(len(need), float(P.v0))
    else:
        v0n = np.fromiter((float(v0_arr[int(q)]) for q in need), dtype=float, count=len(need))
    af = np.zeros(N)
    af[need] = P.a * (1.0 - _pow4_pyfloat(vcn / v0n))

    xv, vv_ = x[pv], v[pv]
    a_old_self = _idm_det_vec(vv_, xv, hol, x[ol], v[ol], af[pv])
    a_new_self = _idm_det_vec(vv_, xv, hnl, x[nl], v[nl], af[pv])
    gain_self = a_new_self - a_old_self
    xf, vf = x[nf], v[nf]
    a_old_nf = _idm_det_vec(vf, xf, hnf & hnl, x[nl], v[nl], af[nf])
    a_new_nf = _idm_det_vec(vf, xf, hnf, xv, vv_, af[nf])
    gain_nf = np.where(hnf, a_new_nf - a_old_nf, 0.0)
    a_new_nf = np.where(hnf, a_new_nf, 0.0)
    xo, vo = x[of], v[of]
    a_old_of = _idm_det_vec(vo, xo, hof, xv, vv_, af[of])
    a_new_of = _idm_det_vec(vo, xo, hof & hol, x[ol], v[ol], af[of])
    gain_of = np.where(hof, a_new_of - a_old_of, 0.0)
    gain_other = gain_nf + gain_of
    incentive = gain_self + params.p * gain_other
    appr = ~(hnf & (a_new_nf < -params.b_safe)) & ~(incentive < params.a_th)

    ok = np.nonzero(appr)[0]
    if not len(ok):
        return []
    # 候选顺序：偶数车 [cur-1, cur+1]，奇数车 [cur+1, cur-1]
    first = np.where(pv % 2 == 0, cur - 1, cur + 1)
    rank = (pc != first).astype(np.int64)
    ok = ok[np.lexsort((rank[ok], pv[ok]))]
    inc_l = incentive.tolist()
    best = {}
    for k in ok.tolist():
        vid = int(pv[k])
        b = best.get(vid)
        if b is None or inc_l[k] > inc_l[b] + 1e-12:
            best[vid] = k
    gs, go = gain_self.tolist(), gain_other.tolist()
    aos, ans, anf = a_old_self.tolist(), a_new_self.tolist(), a_new_nf.tolist()
    out = []
    for vid, k in best.items():
        out.append(MobilDecision(
            veh_id=vid, from_lane=int(cur[k]), to_lane=int(pc[k]),
            approved=True, reason="approved",
            gain_self=gs[k], gain_other=go[k], incentive=inc_l[k],
            a_old_self=aos[k], a_new_self=ans[k], a_new_follower=anf[k],
            old_leader=None if ol[k] < 0 else int(ol[k]),
            new_leader=None if nl[k] < 0 else int(nl[k]),
            old_follower=None if of[k] < 0 else int(of[k]),
            new_follower=None if nf[k] < 0 else int(nf[k]),
        ))
    return out


def decide_step_lane_changes_fast(
    t, x, v, lane, n_lanes, lc_active, lc_to, cooldown_until, build_index_fn, params,
    fixed_vehicles=(0,), v0_arr=None, last_from_lane=None, last_lc_start=None,
    dry_run=False, period=None, base_index=None, _orig=None,
):
    """mobil.decide_step_lane_changes 的加速版本（逐位等价）。

    等价性依据：
    1. 逐车评估 evaluate_candidate_lane 固定 use_effective=False，只读索引的 primary 视图；
       primary 只由 (x, lane, n_lanes, period) 决定，planned_extra 只改 effective 视图。
       所以帧内「每批准一辆就重建规划索引」不改变任何一辆车的评估结果，评估可以一次做完；
       这里直接用步初索引（输入相同才用，否则按原样新建一次）。
    2. 对每个 (车, 候选车道) 先用数组精确复算第 1 段物理净距门（gap_leader / gap_follower），
       必然被拒的候选不会成为 best；至少一个候选过门的车，整车交给原 decide_vehicle_lane_change
       逐车评估（构造上与原实现完全相同）。门内用到的取模用 numpy 标量逐个算（同原实现）。
    3. 获批车按原顺序（-x 降序、同 x 车号升序）逐个做与原实现相同的占位硬冲突校验，
       批准即加入 planned_extra，保持「下游到上游、批准即更新」的应用顺序。
    """
    import mobil as Mo
    if period is None:
        return _orig(t=t, x=x, v=v, lane=lane, n_lanes=n_lanes, lc_active=lc_active, lc_to=lc_to,
                     cooldown_until=cooldown_until, build_index_fn=build_index_fn, params=params,
                     fixed_vehicles=fixed_vehicles, v0_arr=v0_arr, last_from_lane=last_from_lane,
                     last_lc_start=last_lc_start, dry_run=dry_run, period=period,
                     base_index=base_index)
    N = len(x)
    fixed_set = set(fixed_vehicles) if fixed_vehicles else set()
    planned_extra = {l_id: [] for l_id in range(n_lanes)}
    lc_act = np.asarray(lc_active, dtype=bool)
    for i in np.nonzero(lc_act)[0]:
        planned_extra[int(lc_to[i])].append(int(i))

    if _same_primary_inputs(base_index, x, lane, n_lanes, period):
        idx = base_index
    else:
        idx = build_index_fn(x, lane, n_lanes=n_lanes, effective_extra=planned_extra, period=period)

    # 可评估的车（decide_vehicle_lane_change 开头两条早退的数组版，表达式相同）
    elig = ~lc_act
    elig &= ~(t < np.asarray(cooldown_until, dtype=float) - 1e-12)
    for f in fixed_set:
        elig[int(f)] = False
    cars = np.nonzero(elig)[0]
    lane_a = np.asarray(lane, dtype=int)

    # 候选对 (veh, cand)
    pv, pc = [], []
    pp_on = (params.ping_pong_window > 0.0 and last_from_lane is not None and last_lc_start is not None)
    for d in (-1, 1):
        c = lane_a[cars] + d
        ok = (c >= 0) & (c < n_lanes)
        if pp_on:
            vv = cars
            pp = (np.asarray(last_from_lane)[vv].astype(int) == c) & (
                (t - np.asarray(last_lc_start, dtype=float)[vv]) < params.ping_pong_window - 1e-12)
            ok &= ~pp
        pv.append(cars[ok])
        pc.append(c[ok])
    pv = np.concatenate(pv)
    pc = np.concatenate(pc)

    # 主路径（AAD_FAST）：激励与安全准则整批数组化（mobil_eval_pairs_fast）；
    # _MOBIL_VEC=False 时退回第一轮做法（过门车整车走原逐车评估），供影子对拍用。
    approved = []
    if len(pv):
        per = idx.period
        # 跨车道前车/后车（与 LaneIndex.get_leaders/get_follower 跨车道分支相同，环形）。
        # 模位置：np.remainder 与原 Python float 取模逐位相同（见 lane_index_build_fast 说明）。
        xq = np.remainder(np.asarray(idx.x, dtype=float), per)
        xq[xq >= per] = 0.0
        nl = np.full(len(pv), -1, dtype=np.int64)
        nf = np.full(len(pv), -1, dtype=np.int64)
        # 本车道 primary 中的位置（own-lane 查询用）；plane[i] = i 所在的 primary 车道
        plane = np.full(N, -1, dtype=np.int64)
        ppos = np.zeros(N, dtype=np.int64)
        plen = np.zeros(n_lanes, dtype=np.int64)
        ordrs = []
        for l_id in range(n_lanes):
            order = idx.primary[l_id]
            n = len(order)
            ordr = np.asarray(order, dtype=np.int64)
            ordrs.append(ordr)
            plen[l_id] = n
            if n:
                plane[ordr] = l_id
                ppos[ordr] = np.arange(n)
            sel = np.nonzero(pc == l_id)[0]
            if not len(sel) or n == 0:
                continue
            negs = np.asarray(idx._neg_x_primary[l_id], dtype=float)
            pos = np.searchsorted(negs, -xq[pv[sel]], side="left")
            nl[sel] = ordr[(pos - 1) % n]
            nf[sel] = ordr[np.where(pos >= n, 0, pos)]
        rej = np.zeros(len(pv), dtype=bool)
        hl = nl >= 0
        if np.any(hl):
            g = np.remainder(x[nl[hl]] - x[pv[hl]], period) - P.L
            rej[np.nonzero(hl)[0][g < params.min_gap_safe]] = True
        hf = (nf >= 0) & ~rej
        if np.any(hf):
            ids = np.nonzero(hf)[0]
            vi_, fi_ = pv[ids], nf[ids]
            gnf = np.remainder(x[vi_] - x[fi_], period) - P.L
            closing = v[fi_] - v[vi_]
            pos_c = (closing > 0.0) & (gnf > 1e-6)
            a_nf = np.zeros(len(ids))
            a_nf[pos_c] = -(closing[pos_c] * closing[pos_c]) / (2.0 * gnf[pos_c])
            ttc_ok = (closing <= 0.0) | (gnf / np.where(1e-6 > closing, 1e-6, closing) >= params.ttc_min_lc)
            bad = (gnf < params.min_gap_safe) | ~ttc_ok | ((-a_nf) > params.b_safe)
            rej[ids[bad]] = True

        # 本车不在其 lane 对应的 primary 列表中（索引快照与 lane 不一致）时，原实现会走跨车道分支，
        # 预筛前提不成立：这些车不论预筛结果，整车交给原逐车评估。主批实测为零辆。
        odd = plane[pv] != lane_a[pv]
        odd_cars = set(int(q) for q in pv[odd])
        keep = ~rej & ~odd
        if _MOBIL_VEC:
            approved.extend(_mobil_eval_pairs_fast(
                pv[keep], pc[keep], nl[keep], nf[keep], lane_a, plane, ppos, plen, ordrs,
                x, v, params, v0_arr))
            eval_cars = odd_cars
        else:
            eval_cars = set(int(q) for q in pv[keep]) | odd_cars
        for veh_id in eval_cars:
            dec = Mo.decide_vehicle_lane_change(
                veh_id=veh_id, t=t, x=x, v=v, lane=lane, n_lanes=n_lanes, lane_index=idx,
                lc_active=lc_active, cooldown_until=cooldown_until, params=params, v0_arr=v0_arr,
                last_from_lane=last_from_lane, last_lc_start=last_lc_start, period=period,
            )
            if dec is not None and dec.approved:
                approved.append(dec)
    approved.sort(key=lambda d: (-float(x[d.veh_id]), d.veh_id))

    decisions = []
    for dec in approved:
        veh_id = dec.veh_id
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
                    _closing = float(v[veh_id]) - float(v[_j])
                    if _closing > 0 and _rel / _closing < params.ttc_min_lc:
                        _blocked = True
                        break
            if _blocked:
                continue
        decisions.append(dec)
        if not dry_run:
            planned_extra[dec.to_lane].append(veh_id)
    return decisions
