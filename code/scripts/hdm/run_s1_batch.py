#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD S1 主批跑批（Stage I 收口 confirmatory，六臂）。

配置（2026-12-06 研究者确认，见 projects/AAD/record/0.3.7）：
  · 场景：15 km 环、三车道、709 车（hw 45 / 旁道 80）、预热 20 s、观测 300 s、DT 0.05
  · 源车 3 m/s 持续阻塞 600 s；消息半径 1000 m；τ_react = 1.0 s
  · **开全局 MOBIL**（lc_skip_mobil=False），MobilParams(min_gap_safe=30, b_safe=0.01, ttc_min_lc=4.0)
  · **零滞后补丁**：tau_act=0、T_act=DT、apply_safety 直通（与 0.3.3 旧批一致）
  · 六个臂全部 controller=True + msg_mode="lanechange"（臂间唯一差异＝有没有消息）

六个臂：
  A1 真靶向      arm=11b，RISK，x_src 真值
  A0 无消息      arm=10（有源事件、不发消息）
  Aw 下游错位    arm=11b，RISK，x_src 平移 +1500 m
  Ap 安慰剂      arm=11b，msg_kind="PLACEBO"
  B1 隔离注入    arm=01（无源事件）+ RISK 消息（载荷来自同一初态，物理波不存在）
  B0 隔离基线    arm=00（无源事件、无消息）

用法：
  python run_s1_batch.py --seeds 300-305 --arms A1,A0 --out <dir> --workers 4
  python run_s1_batch.py --seeds 300-319 --arms A1,A0,Aw,Ap,B1,B0 --out <dir> --workers 5
"""
import argparse
import json
import os
import sys
import time
import traceback
from multiprocessing import Pool

HDM = r"D:/shen/TJU/AAD/code/scripts/hdm"
if HDM not in sys.path:
    sys.path.insert(0, HDM)

BASE = dict(obs=300.0, L=15000.0, hw=45.0, hw_side=80.0, hold=120.0,
            lane_change=True, controller=True, msg_mode="lanechange",
            hook_kw={"tau_react": 1.0}, lc_skip_mobil=False,
            lc_gap_min=25.0, lc_ttc_min=4.0)

ARMS = {
    "A1": dict(run_arm="11b"),
    "A0": dict(run_arm="10"),
    # Aw：区内随机靶向。三家评审指出「下游错位」在构造上恒等于无消息（收信车全在
    # 目标区外、300 s 内绕不回），不成其为对照。改成在目标区（源车上游 400–1500 m）
    # 内随机抽与真靶向等量的车发同一条消息：收信车数量相同、换道都发生在目标区，
    # 唯一差别是「筛选依据是否与真实堵点有关」。
    "Aw": dict(run_arm="11b", random_target=True,
               hook_kw={"rt_lo": 400.0, "rt_hi": 1500.0}),
    "Ap": dict(run_arm="11b", msg_kind="PLACEBO"),
    "B1": dict(run_arm="01", msg_kind="RISK"),
    "B0": dict(run_arm="00"),
    # ---- 2026-12-06 三家评审后新增的正交诊断臂 ----
    # A1NP：收到真消息、记录采纳，但不给换道许可（剥离「通知」通道）
    "A1NP": dict(run_arm="11b", hook_kw={"no_lc_permit": True}),
    # A1PN：不发消息，直接按真值窗口给同一批车许可（剥离「许可」通道）
    "A1PN": dict(run_arm="10", hook_kw={"blind_permit": True}),
    # Af：收信车不变（按真坐标筛），但消息载荷里的坐标偏 600 m（剥离内容正确性）
    "Af": dict(run_arm="11b", msg_x_offset=600.0),
    # Ar：不发消息，强制回放 A1 那几次换道（谁、何时）；需要先跑 A1 拿事件表
    "Ar": dict(run_arm="10"),
    # ---- 控制器 v2（2026-12-07）：让消息内容真正进入决策 ----
    "V2A1": dict(run_arm="11b", hook_kw={"v2_control": True}),
    "V2Af": dict(run_arm="11b", msg_x_offset=600.0, hook_kw={"v2_control": True}),
    "V2Af300": dict(run_arm="11b", msg_x_offset=300.0, hook_kw={"v2_control": True}),
    "V2Af1200": dict(run_arm="11b", msg_x_offset=1200.0, hook_kw={"v2_control": True}),
    # Oracle 臂：控制器直接读真实队尾（速度<5 的最上游位置），信息完美的上界
    "V2Oracle": dict(run_arm="11b", hook_kw={"v2_control": True, "oracle_tail": True}),
    # 内容盲匹配臂：车号与真消息相同，但换道时刻±6 s 打乱（剪掉信息时机的作用）
    "A1CB": dict(run_arm="10"),
}


def _patch_controller():
    """零滞后补丁 + 严格 MOBIL 参数（与 0.3.3 旧批逐位一致的配置）。"""
    import controller_v7 as C
    import run_076_periodic as R
    from mobil import MobilParams

    _o = C.ControllerConfig

    class _P(_o):
        def __init__(self, **kw):
            kw["tau_act"] = 0.0
            kw["T_act"] = R.DT
            super().__init__(**kw)

    C.ControllerConfig = _P
    C.ControllerV7.apply_safety = lambda self, vid, control, lead=None: C.SafetyResult(
        u_safe=float(control.u_cmd), status="OK", avoidable=True,
        min_predicted_gap=float("nan"), reason=None)
    return MobilParams(a_th=0.2, min_gap_safe=30.0, b_safe=0.01, ttc_min_lc=4.0)


def _job(args):
    arm_name, seed, out_dir = args
    t0 = time.time()
    try:
        import numpy as np
        import run_076_periodic as R
        MP = _patch_controller()
        spec = dict(ARMS[arm_name])
        run_arm = spec.pop("run_arm")
        # hook_kw 与 BASE 合并，避免 Aw 的 rt_lo/rt_hi 把 tau_react 挤掉
        if "hook_kw" in spec:
            hk = dict(BASE.get("hook_kw") or {})
            hk.update(spec["hook_kw"])
            spec["hook_kw"] = hk
        # 随机靶向臂：每个种子独立随机流（可复现）
        if spec.get("random_target"):
            spec.setdefault("random_seed", 90000 + seed)
        # 内容盲臂（A1CB）：同车号、时刻打乱 ±6 s
        if arm_name == "A1CB":
            ev_path = os.path.join(out_dir, f"V2A1_{seed}_events.json")
            if not os.path.exists(ev_path):
                raise RuntimeError("缺少同种子 V2A1 的换道事件表，请先跑 V2A1")
            with open(ev_path, encoding="utf-8") as ef:
                evs = json.load(ef)
            import random as _rnd
            _r = _rnd.Random(seed)
            msg_evs = [e for e in evs if "msg_t_recv" in e]
            vehs = [int(e["veh_id"]) for e in msg_evs]
            times = [float(e["t_start"]) for e in msg_evs]
            _r.shuffle(times)   # 时刻分布不变，只打乱「谁在哪个时刻换」
            spec["lc_plan"] = dict(zip(vehs, times))
        # 换道回放臂（Ar）：读同种子 A1 的换道事件，只回放「来自消息」的那几次
        if arm_name == "Ar":
            ev_path = os.path.join(out_dir, f"A1_{seed}_events.json")
            if not os.path.exists(ev_path):
                raise RuntimeError("缺少同种子 A1 的换道事件表，请先跑 A1")
            with open(ev_path, encoding="utf-8") as ef:
                evs = json.load(ef)
            plan = {int(e["veh_id"]): float(e["t_start"])
                    for e in evs if "msg_t_recv" in e}
            spec["lc_plan"] = plan
        kw = dict(BASE)
        kw["mobil_params"] = MP
        kw.update(spec)
        out, res = R.run_one(run_arm, seed, **kw)

        tag = f"{arm_name}_{seed}"
        np.savez_compressed(
            os.path.join(out_dir, f"{tag}.npz"),
            x=np.asarray(res["hist_x"], dtype=np.float32),
            v=np.asarray(res["hist_v"], dtype=np.float32),
            lane=np.asarray(res["hist_lane"], dtype=np.int8),
            drac=np.asarray(res["drac"], dtype=np.float32),
        )
        lane_ch = int((np.diff(np.asarray(res["hist_lane"]), axis=0) != 0).sum())
        ev = res.get("lc_events") or []
        try:
            with open(os.path.join(out_dir, f"{tag}_v2log.json"), "w", encoding="utf-8") as vf:
                json.dump(res.get("v2_log") or [], vf, ensure_ascii=False, default=float)
        except Exception:
            pass
        try:
            with open(os.path.join(out_dir, f"{tag}_events.json"), "w", encoding="utf-8") as ef:
                json.dump(ev, ef, ensure_ascii=False, default=float)
        except Exception:
            pass
        row = dict(arm=arm_name, seed=seed, run_arm=run_arm,
                   edi_far=out.get("edi_far"), edi_near=out.get("edi_near"),
                   edi_fixed_anchor=out.get("edi_fixed_anchor"),
                   lane_changes=lane_ch,
                   n_lc_events=len(res.get("lc_events") or []),
                   contact=out.get("contact_frames"),
                   min_gap=out.get("min_gap"),
                   adoption=res.get("adoption_summary"),
                   secs=round(time.time() - t0, 1))
    except Exception as exc:  # noqa: BLE001
        row = dict(arm=arm_name, seed=seed, error=f"{type(exc).__name__}: {exc}",
                   trace=traceback.format_exc()[-1500:],
                   secs=round(time.time() - t0, 1))
    return row


def _parse_seeds(s):
    out = []
    for part in s.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-")
            out.extend(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", required=True)
    ap.add_argument("--arms", default="A1,A0,Aw,Ap,B1,B0")
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    seeds = _parse_seeds(args.seeds)
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    bad = [a for a in arms if a not in ARMS]
    if bad:
        raise SystemExit(f"未知臂: {bad}，可选 {list(ARMS)}")
    os.makedirs(args.out, exist_ok=True)

    jobs = [(a, s, args.out) for s in seeds for a in arms]
    print(f"计划 {len(jobs)} 次（{len(arms)} 臂 × {len(seeds)} 种子），workers={args.workers}", flush=True)

    jl = os.path.join(args.out, "batch.jsonl")
    done = 0
    with Pool(args.workers) as pool, open(jl, "a", encoding="utf-8") as f:
        for row in pool.imap_unordered(_job, jobs):
            done += 1
            f.write(json.dumps(row, ensure_ascii=False, default=float) + "\n")
            f.flush()
            print(f"[{done}/{len(jobs)}] {row['arm']} s{row['seed']} "
                  f"edi_far={row.get('edi_far')} lc={row.get('lane_changes')} "
                  f"contact={row.get('contact')} {row.get('secs')}s"
                  + (f" ERROR {row['error']}" if "error" in row else ""), flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
