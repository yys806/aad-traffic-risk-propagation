"""0.7.6 持续车流场景入口（周期环绕 + 三车道均匀初始化 + 源车有限脉冲）。

与 0.7.5 及以前的区别：
  · 车队不再是「一次性注入的一列」，而是在长度为 L 的环路上持续行驶
  · 三车道**均匀**初始化（不再全塞中间道靠 MOBIL 分散）
  · 源事件是**有限脉冲**（降速→维持 M 秒→恢复），事件只触发一次

用法：
  python run_076_periodic.py --arm 00 --seed 0 [--obs 140] [--L 6000] [--hw 45] [--hold 15]
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hdm_core_v3 as V3  # noqa: E402
from hdm_core_v3 import P  # noqa: E402
import controller_v7 as C  # noqa: E402
from run_070a_v7_smoke import ControllerHook, build_message  # noqa: E402

DT = 0.05
R_MSG = 1500.0   # 消息接收半径（米）：2026-12-07 与目标区 400-1500 对齐（原 1000 只重叠 600 m）
WARM = 20.0
RAMP = 6.0
V_TARGET_EVENT = 3.0

# 反应延迟消融（任务 2.1.1，2026-12-14）：仅在显式设置 AAD_IDM_TPRIME 时
# 覆盖本文件里写死的 Tprime=1.0，未设置时保持 1.0 逐位不变。
# 用途：测 EDI=94.60 里有多少来自这 1 秒反应延迟（R-H 红线要求区分 HDM 与纯 IDM）。
_TPRIME_OVERRIDE = os.environ.get("AAD_IDM_TPRIME")
TPRIME = float(_TPRIME_OVERRIDE) if _TPRIME_OVERRIDE else 1.0


def build_initial(ns, L, n_lanes, seed):
    """分车道初始化：ns 为每车道车辆数列表，各道按自身车头距等间距铺满环路。

    支持「源车道密、旁车道疏」：源车道出事才有可换出的空间，否则换道只是在
    两条堵车道之间搬家（实测三条同密度时换道成功率恒为 0）。
    """
    rng = np.random.default_rng(seed)
    total = int(sum(ns))
    x = np.zeros(total)
    lane = np.zeros(total, dtype=int)
    k = 0
    for li in range(n_lanes):
        m = int(ns[li])
        pitch = L / m
        off = (li * pitch / n_lanes) % pitch
        for j in range(m):
            x[k] = off + j * pitch
            lane[k] = li
            k += 1
    return x, lane


def zone_edi(res, x_src, L, zone_len=1000.0, k0=0, drac_th=3.4, cap=5.6, mode="fixed", down=0.0, near_skip=0.0, cyclic=True):
    """目标区内 EDI（主结局）与区内车·秒。

    目标区 = 源车上游 zone_len 米（按行驶方向），环形下用「源车到该车的后退距离」判定：
        d = (x_src - x) mod L，near_skip < d <= zone_len 即在区内（d = 0 是源车本身）。
    near_skip（AAD 2.2.0）：跳过紧贴源车的近场带，用于把「源车直接引发的局域激波」
    与「远场非局域作用」解耦。默认 0 保持旧口径逐位不变。
    EDI = dt * Σ_v Σ_t min(max(DRAC - drac_th, 0), cap)，只统计区内、净距 > 0 的帧。
    """
    hx = np.asarray(res["hist_x"], dtype=float)
    drac = np.asarray(res["drac"], dtype=float)
    dt = float(res.get("dt", DT))
    n_step, N = hx.shape
    tot = 0.0
    car_s = 0.0
    zone_frames = 0
    all_frames = 0
    _lo = max(float(near_skip), 1e-9)
    for k in range(max(k0, 1), n_step):
        xs = hx[k, 1:]
        # mode="tracking"：窗口锚在**源车当前位置**（源车坐标系上游 zone_len）
        # mode="fixed"   ：窗口锚在 t_evt 时刻源车位置（绝对空间段）
        anchor = float(hx[k, 0]) if mode == "tracking" else x_src
        # open_road（Y4.1-B / 1.7.1）：非环时不做取模，d = 锚点 − x；
        # 车跑到锚点前方（d<=0）自然落在区外，无需额外处理。
        d = ((anchor - xs) % L) if cyclic else (anchor - xs)
        # 区段 = 锚点上游 zone_len，可再向下游延伸 down 米（覆盖源车前进的距离）
        in_zone = ((d > _lo) & (d <= zone_len)) if down <= 0 else ((d <= zone_len) | (d >= L - down))
        zone_frames += int(in_zone.sum())
        all_frames += len(xs)
        if not in_zone.any():
            continue
        car_s += float(in_zone.sum()) * dt   # 分母：区内全部车·秒
        dr = drac[k, 1:][in_zone]
        # DRAC 只在净距 > 0 的车上计算，净距非正的帧 DRAC 记为 0，天然排除
        ok = np.isfinite(dr) & (dr > drac_th)
        if not ok.any():
            continue
        excess = np.minimum(np.maximum(dr[ok] - drac_th, 0.0), cap)
        tot += float(excess.sum()) * dt
    norm = tot / car_s if car_s > 0 else 0.0
    frac = zone_frames / all_frames if all_frames else 0.0
    return tot, norm, car_s, None, frac


def run_one(arm, seed, obs=140.0, warm=20.0, L=6000.0, hw=45.0, n_lanes=3, hold=15.0, event_gap=500.0, lane_change=True, controller=False, msg_mode="blanket", fix_release=True, hook_kw=None, v_queue=V_TARGET_EVENT, lc_skip_mobil=None, hw_side=None, msg_x_offset=0.0, mobil_params=None, auto_lc=False, penetration=1.0, lc_gap_min=25.0, lc_ttc_min=4.0, lc_rate_window=0.0, lc_rate_max=0, random_target=False, random_seed=0, msg_lo=0.0, msg_hi=None, msg_kind=None, lc_plan=None, fake_source=False, open_road=False, lane_close_x=None, lane_close_n=1, close_as_event=False, noise=True):
    """arm: 00 / 01 / 10 / 11 / 11b

    msg_mode="blanket"  = 11a 一刀切（config.factor 倍）
    msg_mode="gradient" = 11b 距离渐变（协议锁 v1.4 §3.2）
    """
    warm = float(warm)
    src, opn = arm[0] == "1", arm[1] == "1"
    # 分车道密度：源车道按 hw（密，出事才堵得住），旁车道按 hw_side（疏，才有换出的空间）
    _hw_side = float(hw_side) if hw_side else float(hw)
    # ---- Y4.1-B 方案一（1.7.4）：封道即事件 ----
    # close_as_event=True 时：封闭车道只铺到 x_close 之前（方案 A），
    # 源车直接停在 x_close（它就是那堵墙），不再有「源车降速」这回事。
    if close_as_event and lane_close_x is not None:
        _xcE = float(lane_close_x)
        _spanE = _xcE - 30.0            # 封闭车道可用段：[0, x_close-30)
        _n_closed = max(1, int(round(_spanE / float(hw))))
        ns = [_n_closed] + [int(round(L / _hw_side))] * (n_lanes - 1)
        n_per_lane = ns[0]
        N = int(sum(ns))
        x_init, lane_init = build_initial(ns, L, n_lanes, seed)
        # 封闭车道的车按 _spanE 重铺（不用整圈 pitch），旁道保持原样
        _m0 = lane_init == 0
        if _m0.any():
            _pitch0 = _spanE / float(_m0.sum())
            _ord = np.argsort(x_init[_m0])
            _ids0 = np.where(_m0)[0][_ord]
            for _j, _vid0 in enumerate(_ids0):
                x_init[_vid0] = _pitch0 * _j
    else:
        ns = [int(round(L / float(hw)))] + [int(round(L / _hw_side))] * (n_lanes - 1)
        n_per_lane = ns[0]
        N = int(sum(ns))
        x_init, lane_init = build_initial(ns, L, n_lanes, seed)

    # 🔴 初态必须严格落在一圈内：位置超过 L 会让「单调序 = 环上序」这个前提失效，
    # 车辆实际跨了两圈，环形前车逻辑会错乱（实测表现为假净距 −5867 / 真追尾 12044）。
    x_init = x_init % L
    # 把源车（0 号）旋到环上 65% 处，离接缝足够远
    shift = (L * 0.65 - x_init[0]) % L
    x_init = (x_init + shift) % L

    # close_as_event：把源车钉在封道点（它就是墙），封闭车道按 x_close 对齐重铺
    if close_as_event and lane_close_x is not None:
        _xcE2 = float(lane_close_x)
        x_init[0] = _xcE2
        _m0b = lane_init == 0
        _ids0b = np.where(_m0b)[0]
        _ids0b = _ids0b[_ids0b != 0]
        if len(_ids0b):
            _pitch0b = (_xcE2 - 30.0) / float(len(_ids0b) + 1)
            for _j, _vid0 in enumerate(_ids0b):
                x_init[_vid0] = _xcE2 - _pitch0b * (_j + 1)

    # 自检：各车道沿环一圈的相邻间距必须全部等于该道自身的 pitch
    if not (close_as_event and lane_close_x is not None):
        for li in range(n_lanes):
            xs = np.sort(x_init[lane_init == li])
            gaps = np.diff(np.concatenate([xs, [xs[0] + L]]))
            _pitch_i = L / ns[li]
            if not np.allclose(gaps, _pitch_i, atol=1e-6):
                raise AssertionError(f"车道{li} 初态间距不等于 pitch={_pitch_i:.3f}：{gaps[:5]}")

    hook = None
    acc_hook = None
    msg_record = None
    # r26 换场景：消息触发的一次性换道触发表。消息层写入（收到消息的车），
    # 内核读取并在成功换道后自删，保证一辆车一辈子只换一次。
    lc_trigger = {}
    # AAD S1 换道回放臂（Ar）：直接注入预计算好的换道时刻表 {veh_id: t_start}
    if lc_plan:
        for _k, _t in dict(lc_plan).items():
            lc_trigger[int(_k)] = float(_t)
    if controller:
        ctl = C.ControllerV7(
            eligible_vehicles=(range(1, N) if penetration >= 1.0 else
                               sorted(np.random.default_rng(100000 + seed).choice(
                                   np.arange(1, N),
                                   size=max(1, int(round((N - 1) * penetration))),
                                   replace=False))),
            config=C.ControllerConfig(
                factor=0.70, dt=DT, tau_act=0.2, T_act=0.3,
                a_min=-9.0, a_max=1.0, delta_a=0.05,
                # 规格 0.7.9：追队尾模式不因「降到目标以下」而失效，改为进入队列才退出
                exit_on_below_target=(msg_mode != "chase"),
                v_queue=float(v_queue),
                # 追队尾模式：环形坐标 + 退出由「进入队列/越过源车」决定，
                # TTL 放宽到远大于观测窗，避免乘早失效
                period=(L if msg_mode == "chase" else 0.0),
                TTL_ctrl=(1.0e9 if msg_mode == "chase" else 120.0),
            ),
        )
        hook = ControllerHook(ctl, N, fixed_vehicles=(0,), period=L, r_msg=R_MSG,
                              only_src_lane=True, msg_mode=msg_mode, fix_release=fix_release,
                              lc_out=lc_trigger,
                              random_target=bool(random_target),
                              random_seed=int(random_seed),
                              msg_lo=float(msg_lo),
                              msg_hi=(None if msg_hi is None else float(msg_hi)),
                              **(hook_kw or {}))

        def acc_hook(**kw):
            # 源事件确立时刻记录源车状态；有消息臂在此时投递
            nonlocal msg_record
            if msg_record is None and kw["t"] >= warm:
                msg_record = dict(x_src=float(kw["x"][0]), v_src=float(kw["v"][0]))
                kind = (msg_kind if msg_kind is not None
                        else ("RISK" if src else "PLACEBO")) if opn else None
                if kind is not None:
                    msg = build_message(kind, warm, msg_record["x_src"] + float(msg_x_offset),
                                        msg_record["v_src"], lane_src=int(kw["lane"][0]),
                                        ttl=1.0e9)   # 2026-12-09 修复缺陷 3：原为 ttl=float(hold)=120 s，
                                                     # 会淘汰远场车（其 _est 越跑越远、ETA 永 >20 s），
                                                     # 到 t=140 被 pop_ttl 永久失效。改为不过期。
                    hook.pending = (msg, warm + DT)   # τ_msg = 1 帧（理想通信）
                    # AAD S1 错源臂（Af）：载荷坐标被改过时，把真坐标交给 hook 用于筛选
                    # fake_source=True（假源对照）：收信也按假坐标筛，让「另一处的车」收到
                    if float(msg_x_offset) != 0.0 and not fake_source:
                        hook.x_src_true = float(msg_record["x_src"])
            return hook(**kw)

    t0 = time.time()
    res = V3.run(
        N=N,
        hw=hw,
        n_a=1,
        Tprime=TPRIME,
        seed=seed,
        v_target=(0.0 if (src and close_as_event) else (V_TARGET_EVENT if src else None)),
        ramp=RAMP,
        warm=warm,
        observe=obs,
        record=True,
        drac_log=True,
        n_lanes=n_lanes,
        init_lane=lane_init,
        x_init=x_init,
        enable_lane_change=lane_change,
        noise=noise,
        fixed_vehicles=(0,),
        periodic=not open_road,
        L_period=L,
        lane_close_x=lane_close_x,
        lane_close_n=lane_close_n,
        # close_as_event：源车自己就是墙（位置 x_close、v=0），内核不必再加幽灵墙
        wall_from_lane=(not close_as_event),
        permanent_head=close_as_event,
        head_hold=hold,
        acc_hook=acc_hook,
        lc_trigger=lc_trigger,
        lc_gap_min=float(lc_gap_min),
        lc_ttc_min=float(lc_ttc_min),
        lc_rate_window=float(lc_rate_window),
        lc_rate_max=int(lc_rate_max),
        lc_auto=bool(auto_lc),
        lc_skip_mobil=(bool(lc_skip_mobil) if lc_skip_mobil is not None
                       else (msg_mode == "lanechange" or bool(auto_lc))),
        mobil_params=mobil_params,
    )
    if hook is not None:
        res["_hook"] = hook          # 供实现检查读取计数，不参与任何数值计算
        # AAD v2：逐事件日志（每条消息的 ETA 触发/兜底减速），供追溯
        res["v2_log"] = getattr(hook, "v2_log", None) or []
        # AAD S1（2026-12-06）：把「消息采纳」与「换道事件」串成可追溯链。
        # 只做关联与统计，不改任何轨迹。
        _adopt = getattr(hook, "adoption_log", None) or []
        if _adopt:
            _by_vid = {e["veh_id"]: e for e in _adopt}
            for _ev in (res.get("lc_events") or []):
                _a = _by_vid.get(int(_ev.get("veh_id", -1)))
                if _a is None:
                    continue
                _ev["msg_t_recv"] = _a["t_recv"]
                _ev["msg_x_src"] = _a["x_src"]
                _ev["msg_d_up"] = _a["d_up"]
                _ev["msg_t_allow"] = _a["t_allow"]
                _ev["msg_event_id"] = _a["event_id"]
                _ev["lc_delay_after_allow"] = float(_ev["t_start"]) - _a["t_allow"]
            _n_ev = len(res.get("lc_events") or [])
            res["adoption_log"] = _adopt
            res["adoption_summary"] = dict(
                n_rx=len(_adopt),
                n_adopted=sum(1 for e in _adopt if e["reject_code"] is None),
                n_rejected=sum(1 for e in _adopt if e["reject_code"] is not None),
                n_lc_total=_n_ev,
                n_lc_from_msg=sum(1 for e in (res.get("lc_events") or []) if "msg_t_recv" in e),
            )
    elapsed = time.time() - t0

    mg = np.asarray(res["min_gap"], dtype=float)[1:]
    drac = np.asarray(res["max_drac"], dtype=float)[1:]

    # 源车位置：t_evt 那一帧的纵向坐标
    k_src = int(round(warm / DT))
    hx = np.asarray(res["hist_x"], dtype=float)
    x_src = float(hx[min(k_src, hx.shape[0] - 1), 0])

    edi, edi_norm, zone_car_s, segs_in_zone, zone_car_frac = zone_edi(
        res, x_src, L, zone_len=1000.0, k0=k_src, drac_th=3.4, cap=5.6, mode="tracking",
        cyclic=not open_road
    )
    # 协议锁 v1.4 §2.1：目标区 = 源车上游 1.5 km 固定锚（原为 1000.0，与协议不符，2026-11-29 修正）
    edi_fix, edi_fix_norm, zone_s_fix, _, _ = zone_edi(
        res, x_src, L, zone_len=1500.0, k0=k_src, drac_th=3.4, cap=5.6, mode="fixed",
        cyclic=not open_road
    )
    # 1.5 km 口径车·秒（P003：此前只输出 1 km 的 zone_car_seconds，配给 1.5 km 分子会错位）
    zone_car_seconds_fixed_anchor = zone_s_fix
    # AAD 2.2.0（Gemini r45）：远场目标区 = 源车上游 [400, 1500] m，剔除近场局域激波带。
    # 主指标改用它；[0, 1500] 全上游口径保留作补充对照。
    edi_far, edi_far_norm, zone_s_far, _, _ = zone_edi(
        res, x_src, L, zone_len=1500.0, k0=k_src, drac_th=3.4, cap=5.6, mode="fixed", near_skip=400.0, cyclic=not open_road
    )
    edi_near, edi_near_norm, zone_s_near, _, _ = zone_edi(
        res, x_src, L, zone_len=400.0, k0=k_src, drac_th=3.4, cap=5.6, mode="fixed",
        cyclic=not open_road
    )
    edi_buf, edi_buf_norm, zone_s_buf, _, _ = zone_edi(
        res, x_src, L, zone_len=1000.0, k0=k_src, drac_th=3.4, cap=5.6, mode="fixed", down=400.0
    )
    out = dict(
        arm=arm, seed=seed, obs=obs, L=L, hw=hw, N=N, n_per_lane=n_per_lane,
        v_queue=float(v_queue),
        hold=hold, elapsed_s=round(elapsed, 1),
        min_gap=float(np.nanmin(mg)) if np.isfinite(mg).any() else None,
        max_drac=float(np.nanmax(drac)) if np.isfinite(drac).any() else None,
        # AAD 1.5.0：主口径改用独立二维接触检测（safety.contact_obs）；
        # 旧的车道索引口径保留为 legacy 字段供对照（它有系统性假阳性）。
        contact_frames=(res.get("safety") or {}).get("contact_obs", res.get("contact_frames")),
        contact_frames_legacy_1d=res.get("contact_frames"),
        infeasible=res["hook"].infeasible_steps if "hook" in res else None,
        safety_override_steps=(hook.override_steps if hook is not None else None),
        safety_override_max_delta=(round(hook.override_max_delta, 3) if hook is not None else None),
        collision_avoid_steps=(hook.collision_avoid_steps if hook is not None else None),
        msg_rx_count=(hook.last_rx_count if hook is not None else None),
        jerk_steps=(hook.jerk_steps if hook is not None else None),
        collision_avoid_impulse=(round(hook.collision_avoid_impulse, 2) if hook is not None else None),
        jerk_impulse=(round(hook.jerk_impulse, 2) if hook is not None else None),
        stale_ctrl_frames=(hook.stale_ctrl_frames if hook is not None else None),
        release_v_med=(round(float(np.median(hook.release_v)), 3) if hook is not None and hook.release_v else None),
        v_queue_edie=(round(hook.q_dist / hook.q_time, 3) if hook is not None and hook.q_time > 0 else None),
        x_src=x_src,
        edi=round(edi, 4),
        edi_fixed_anchor=round(edi_fix, 4),
        edi_norm_fixed_anchor=round(edi_fix_norm, 6),
        zone_car_seconds_fixed_anchor=round(zone_s_fix, 1),
        # AAD 2.2.0：远场主指标（[400,1500] m）与近场对照（[0,400] m）
        edi_far=round(edi_far, 4),
        edi_far_norm=round(edi_far_norm, 6),
        zone_car_seconds_far=round(zone_s_far, 1),
        edi_near=round(edi_near, 4),
        edi_near_norm=round(edi_near_norm, 6),
        zone_car_seconds_near=round(zone_s_near, 1),
        edi_fixed_buffer=round(edi_buf, 4),
        edi_norm_fixed_buffer=round(edi_buf_norm, 6),
        zone_car_seconds_buffer=round(zone_s_buf, 1),
        edi_normalized=round(edi_norm, 6),
        zone_car_seconds=round(zone_car_s, 1),
        zone_car_frac=round(zone_car_frac, 4),
        segs_in_zone=segs_in_zone,
    )
    return out, res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arm", default="00")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--obs", type=float, default=140.0)
    ap.add_argument("--L", type=float, default=6000.0)
    ap.add_argument("--hw", type=float, default=45.0)
    ap.add_argument("--hold", type=float, default=15.0)
    ap.add_argument("--json", default=None)
    ap.add_argument("--no-lc", action="store_true")
    ap.add_argument("--controller", action="store_true")
    a = ap.parse_args()

    t0 = time.time()
    out, res = run_one(a.arm, a.seed, obs=a.obs, L=a.L, hw=a.hw, hold=a.hold,
                       lane_change=not a.no_lc, controller=a.controller)
    wall = time.time() - t0
    out["wall_s"] = round(wall, 1)
    print(json.dumps(out, ensure_ascii=False))
    if a.json:
        Path(a.json).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()