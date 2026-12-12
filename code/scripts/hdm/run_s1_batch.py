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

HDM = os.path.dirname(os.path.abspath(__file__))   # 2026-12-12：不再硬编码绝对路径
if HDM not in sys.path:
    sys.path.insert(0, HDM)

BASE = dict(obs=300.0, warm=20.0, L=15000.0, hw=45.0, hw_side=80.0, hold=120.0, open_road=(os.environ.get("AAD_OPEN_ROAD") == "1"),
            lane_close_x=(float(os.environ["AAD_LANE_CLOSE_X"]) if os.environ.get("AAD_LANE_CLOSE_X") else None),
            lane_close_n=int(os.environ.get("AAD_LANE_CLOSE_N", "1")),
            lane_change=True, controller=True, msg_mode="lanechange",
            hook_kw={"tau_react": 1.0}, lc_skip_mobil=False,
            lc_gap_min=25.0,
            # 2026-12-10 冒烟修正：主批（0.7.2 起，含 0.9.5/0.9.7）实际用的是 ttc=8
            # （`--ttc-min 8`，见 0.9.6 记录），原默认 4 会让漏写 --ttc-min 的批次静默偏离主批：
            # 实测同种子 s240，ttc=4 → edi_far 143.029，ttc=8 → 192.180，差 25.6%。
            # 默认改为 8，与主批口径一致；要别的值必须显式传 --ttc-min。
            lc_ttc_min=8.0)


def _num(x):
    """转成 float；取不到或不可转就返回 None（JSON 里是 null，不破坏落账）。"""
    try:
        v = float(x)
        return None if v != v else v      # NaN → None
    except Exception:  # noqa: BLE001
        return None


def _git_commit() -> str:
    """当前代码版本（短 hash）。用于让每条结果自证是哪个内核版本跑出来的。"""
    try:
        import subprocess
        out = subprocess.run(
            ["git", "-C", os.path.dirname(os.path.abspath(__file__)), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5)
        return (out.stdout or "").strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


class _Params(dict):
    """参数快照的只读包装：取不到就返回 None，绝不因为记日志而让结果落不了账。"""
    def __init__(self, **kw):
        super().__init__(**kw)

    def __getattr__(self, k):
        return self.get(k)


def _idm_snapshot():
    """读取内核当前 IDM 参数（含环境变量通道生效后的值）。失败返回空 dict。"""
    try:
        from hdm_core_v2 import P as _PC
        # 参数名以 hdm_core_v2.P 的实际属性为准（无 delta，有 Tprime/L/dt/bmax）
        return _Params(v0=_num(getattr(_PC, "v0", None)),
                       T=_num(getattr(_PC, "T", None)),
                       s0=_num(getattr(_PC, "s0", None)),
                       a=_num(getattr(_PC, "a", None)),
                       b=_num(getattr(_PC, "b", None)),
                       Tprime=_num(getattr(_PC, "Tprime", None)),
                       bmax=_num(getattr(_PC, "bmax", None)),
                       L=_num(getattr(_PC, "L", None)),
                       dt=_num(getattr(_PC, "dt", None)))
    except Exception:  # noqa: BLE001
        return _Params()


_P = _idm_snapshot()

ARMS = {
    "A1": dict(run_arm="11b"),
    "A0": dict(run_arm="10"),
    # Y2.3-A 功效试点臂（2026-12-12，任务 1.6.3）：不发消息，只在 t0 强制一辆车换道一次。
    # 选车规则冻结见 record/1.6.3 §四：t0=25 s、源道距源车 600±50 m、取最接近 600 m 的一辆、目标道 +1。
    # 只注入既有的 lc_plan（内核 lc_trigger，5 个臂已在用），**不改内核**。
    # 依赖同种子 A0 npz（先跑 --arms A0）；候选为空则记「未施加」，不补不扩窗。
    "V2AImpulse": dict(run_arm="10"),
    # Y3.1-A 探针（2026-12-12，任务 1.6.5）：验证「消息真正减速」通道是否存在。
    # 只用于冒烟：跑 1 次与 A0 对比窗口均速 / 换道数 / EDI。
    # msg_mode="gradient" 会写 v_tgt（run_070a_v7_smoke.py:177）；若 v2 路径绕过它，就是空臂。
    "V2A1Grad": dict(run_arm="11b", hook_kw={"v2_control": True}, msg_mode="gradient"),
    # Y3.1-A 探针二：减速 + 禁换道（Y3.1-A 真正要的那个臂）。
    # no_lc_permit 是 1.2.7 为 V2ABrakeOnly 加的守卫；配 gradient 后应「只减速不换道」。
    "V2A1GradNoLC": dict(run_arm="11b", hook_kw={"v2_control": True, "no_lc_permit": True},
                          msg_mode="gradient"),
    # Y3.2 决策异质性（2026-12-12，任务 1.6.8）：提前量 t_adv 按对数正态逐车抽，
    # 均值锁在 20 s、标准差 = t_adv_sigma（秒）。现有机制，σ=0 时零影响且不消耗随机数。
    "V2AdvS3": dict(run_arm="11b", hook_kw={"v2_control": True, "t_adv_sigma": 3.0}),
    "V2AdvS6": dict(run_arm="11b", hook_kw={"v2_control": True, "t_adv_sigma": 6.0}),
    "V2AdvS12": dict(run_arm="11b", hook_kw={"v2_control": True, "t_adv_sigma": 12.0}),
    # Y3.1-C（1.6.9）方案一：消息给 MOBIL 激励加偏置，够阈值才挂单（不再 ETA≤20 强制）。
    # 三个偏置档用于剂量校准：目标是换道总数接近主批（约 111）。
    "V2Bias05": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 0.5}),
    "V2Bias10": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 1.0}),
    "V2Bias20": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 2.0}),
    "V2Bias15": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 1.5}),
    "V2Bias30": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 3.0}),
    "V2Bias50": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 5.0}),
    "V2Bias80": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 8.0}),
    # Y3.1-C 时刻匹配对照：偏置臂也必须满足 ETA≤20 s（与强制臂同一时刻闸），
    # 两臂只差「是否要求 MOBIL 激励」。三档偏置用于剂量校准。
    "V2Bias30E": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 3.0,
                                              "v2_bias_require_eta": True}),
    "V2Bias50E": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 5.0,
                                              "v2_bias_require_eta": True}),
    "V2Bias80E": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_mobil_bias": 8.0,
                                              "v2_bias_require_eta": True}),
    # Aw：区内随机靶向。三家评审指出「下游错位」在构造上恒等于无消息（收信车全在
    # 目标区外、300 s 内绕不回），不成其为对照。改成在目标区（源车上游 400–1500 m）
    # 内随机抽与真靶向等量的车发同一条消息：收信车数量相同、换道都发生在目标区，
    # 唯一差别是「筛选依据是否与真实堵点有关」。
    "Aw": dict(run_arm="11b", random_target=True,
               hook_kw={"rt_lo": 400.0, "rt_hi": 1500.0}),
    # R-v2（2026-12-09，0.6.0 第一步）：与 Aw 完全同范围（400–1500 m 随机抽等量车），
    # 唯一差别是把 v1 控制器换成 v2（ETA≤20s 才触发换道）。用于回答
    # 「Aw 的 0.869 是随机抽车造成，还是 v1 控制器造成」。
    "R_v2": dict(run_arm="11b", random_target=True,
                 hook_kw={"rt_lo": 400.0, "rt_hi": 1500.0, "v2_control": True}),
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
    # Y4.1-B 方案三探针（2026-12-12，任务 1.7.2）：源车**永久静止**（v_target=0、hold>观测窗），
    # 用来先回答「永久封堵 vs 有限阻塞」——成本约 1/5，是封道实验的分流器。
    # 必须配 --open-road（环道里每圈会再撞一次）。
    "StopA0": dict(run_arm="10", v_queue=0.0, hold=400.0),
    "StopMsg": dict(run_arm="11b", v_queue=0.0, hold=400.0, hook_kw={"v2_control": True}),
    # B1_nobrake（2026-12-09，原名 B1，因与第 56 行既有 B1 臂重名而改名）：
    # v2 但关掉 ETA≤2s 兜底减速。
    # **2026-12-10 12:27 更正**：0.6.8 审计时该分支因 if/elif 优先级永不执行（零 kind="fb"），
    # 但 0.6.9 已修复死代码，修复后 fb 实际触发 19 次（19/20 种子各 1 次，占换道 3%）。
    # 故本臂与 V2A1 不再「实质相同」，需跑 20 种子验证（S8 / 0.9.5）。
    "B1_nobrake": dict(run_arm="11b", hook_kw={"v2_control": True, "v2_no_brake": True}),
    "V2Af": dict(run_arm="11b", msg_x_offset=600.0, hook_kw={"v2_control": True}),
    "V2Af300": dict(run_arm="11b", msg_x_offset=300.0, hook_kw={"v2_control": True}),
    "V2Af1200": dict(run_arm="11b", msg_x_offset=1200.0, hook_kw={"v2_control": True}),
    # ---- F6（2026-12-08）：能触发的错内容臂 ----
    # 原 V2Af 往上游偏 +600 m → 到达时间变长 → 永远超过 20 s 窗口 → 0 次换道（对照退化）。
    # 改为往下游偏 −200 m（报「堵点更近」）→ 到达时间变短 → 会触发换道，但换在错误位置。
    "V2AfN200": dict(run_arm="11b", msg_x_offset=-200.0, hook_kw={"v2_control": True}),
    "V2AfN100": dict(run_arm="11b", msg_x_offset=-100.0, hook_kw={"v2_control": True}),
    # ---- E2b 空间梯度（2026-12-09）：往上游偏 200/300/400 m，看效应是否逐渐衰减 ----
    "V2Af200": dict(run_arm="11b", msg_x_offset=200.0, hook_kw={"v2_control": True}),
    # 注：V2Af300 已在第 74 行定义（msg_x_offset=300.0，完全相同），此处原有一份重复定义，
    # 2026-12-10 第 0 步断言检查发现并删除，避免后定义静默覆盖。
    "V2Af400": dict(run_arm="11b", msg_x_offset=400.0, hook_kw={"v2_control": True}),
    # ---- 假源对照（2026-12-08）：消息指向环上另一侧、实际无拥堵的地方 ----
    # 收信也按假坐标筛（fake_source=True），所以收到消息的是「那一带的车」，
    # 而不是真堵点上方的车。用来切开「真耦合」与「纯换道扰动」两个假说。
    "V2AFake": dict(run_arm="11b", msg_x_offset=-6000.0, fake_source=True,
                    hook_kw={"v2_control": True}),
    # 到达时刻偏 +10 s：位置不变、时间错，用于分离「空间错」与「时间错」
    "V2AtPlus10": dict(run_arm="11b", msg_x_offset=-400.0, hook_kw={"v2_control": True}),
    # Oracle 臂：控制器直接读真实队尾（速度<5 的最上游位置），信息完美的上界
    "V2Oracle": dict(run_arm="11b", hook_kw={"v2_control": True, "oracle_tail": True}),
    # 内容盲匹配臂：车号与真消息相同，但换道时刻±6 s 打乱（剪掉信息时机的作用）
    "A1CB": dict(run_arm="10"),
    # Yoked 配对臂：保留时机、打乱人选（与 A1PN 互补）
    "V2AYoked": dict(run_arm="10"),
    # 落点匹配臂（2026-12-11，任务 1.1.2）：换道**条数与位置都匹配**真消息，
    # 只把「谁换」换成随机车 → 分离「落点决定风险」与「身份/信息决定风险」
    "V2AYokedPos": dict(run_arm="10"),
    # 匹配随机换人（严格版，Y1 / 任务 1.2.7）：**时刻 + 相对源位置（±15 m）+ 源道**，
    # 只换身份。禁止静默降级——候选为空即记「未匹配」，**不扩窗、不跳过不报、不补条数**。
    # 与 V2AYokedPos 的差别：① 用相对源坐标（环上绝对坐标会随源车漂移）；
    # ② 候选枯竭时不再退化成「随便一辆源道车」（那正是 1.1.2 只有 4% 的根因）；
    # ③ 独立 RNG，不碰主仿真随机流；④ 逐种子落 plan.json 供事后执行量核对。
    "V2AYokedMatch": dict(run_arm="10"),
    # 只减速不换道（Y1 中介检验，2026-12-11）：v2 控制器不给换道许可。
    # 🔴 **已实测为空臂**（种子 240：lc=31 与 A0 相同、窗口均速差 0.005 m/s、edi_far 92.04）。
    # 根因：msg_mode="lanechange" 下根本不调用 adopt_message（无 v_tgt → 无主动减速），
    # 消息的唯一执行通道就是换道许可。**不要再用它下任何结论**，见 record/1.2.7。
    # 注：依赖 run_070a_v7_smoke:801 补上的 no_lc_permit 守卫（原 v2 路径漏了它）。
    "V2ABrakeOnly": dict(run_arm="11b", hook_kw={"v2_control": True, "no_lc_permit": True}),
    # 换道回放（Y2 / Pd2，2026-12-11）：把 V2A1 的换道清单按 (车号, 时刻) 原样回放，**不发消息**，
    # 用来检验「整组换道本身是否足以复现现象」。ReplayAll 回放全部 111 条；ReplayMsg 只回放带
    # msg_t_recv 的 45 条。lc_trigger 由内核独立消费（hdm_core_v3:845），与消息无关。
    # 执行特性：换道有约 3 s 过渡期，lane 数组在过渡结束时才翻——核对执行率必须用
    # 「计划时刻起 10 s 内是否换道」，不许用单帧相等（我曾因此误判为死臂，见
    # record/error/我误判回放臂为死臂-核查窗口只有一帧.md）。
    "V2AReplayAll": dict(run_arm="10"),
    "V2AReplayMsg": dict(run_arm="10"),
    # ---- S9 / 0.9.8 控制器参数敏感性（2026-12-10）----
    # 六个档位：w_tail ±30%、t_adv 10/30、tau_react 0.5/2.0
    # 命名规则：V2 + 参数名 + 取值（小数点去掉），一眼能看出改的是哪个参数
    "V2Wtail223": dict(run_arm="11b", hook_kw={"v2_control": True, "w_tail": -2.23}),
    "V2Wtail413": dict(run_arm="11b", hook_kw={"v2_control": True, "w_tail": -4.13}),
    "V2Tadv10": dict(run_arm="11b", hook_kw={"v2_control": True, "t_adv": 10.0}),
    "V2Tadv30": dict(run_arm="11b", hook_kw={"v2_control": True, "t_adv": 30.0}),
    "V2Tau05": dict(run_arm="11b", hook_kw={"v2_control": True, "tau_react": 0.5}),
    "V2Tau20": dict(run_arm="11b", hook_kw={"v2_control": True, "tau_react": 2.0}),
}


def _patch_controller():
    """零滞后补丁 + 严格 MOBIL 参数（与 0.3.3 旧批逐位一致的配置）。"""
    import controller_v7 as C
    import run_076_periodic as R
    from mobil import MobilParams

    _o = C.ControllerConfig

    # 2026-12-11 任务 1.1.9：MOBIL 参数族（环境变量覆盖，缺省保持协议锁）
    _ath = os.environ.get("AAD_MOBIL_ATH")
    _bsf = os.environ.get("AAD_MOBIL_BSAFE")

    class _P(_o):
        def __init__(self, **kw):
            kw["tau_act"] = 0.0
            kw["T_act"] = R.DT
            super().__init__(**kw)

    C.ControllerConfig = _P
    _passthrough = lambda self, vid, control, lead=None: C.SafetyResult(  # noqa: E731
        u_safe=float(control.u_cmd), status="OK", avoidable=True,
        min_predicted_gap=float("nan"), reason=None)
    # perf：声明本直通实现不读 lead，ControllerHook 据此跳过 _stricter_lead（逐位等价）
    _passthrough._aad_ignores_lead = True
    # perf：声明本实现为纯直通（u_safe = float(u_cmd)），ControllerHook 据此批量执行无消息车
    _passthrough._aad_passthrough = True
    C.ControllerV7.apply_safety = _passthrough
    _mp = dict(a_th=0.2, min_gap_safe=30.0, b_safe=0.01, ttc_min_lc=4.0)
    if _ath is not None:
        _mp["a_th"] = float(_ath)
    if _bsf is not None:
        _mp["b_safe"] = float(_bsf)
    _mgs = os.environ.get("AAD_MOBIL_MINGAP")
    if _mgs is not None:
        _mp["min_gap_safe"] = float(_mgs)
    _ttclc = os.environ.get("AAD_MOBIL_TTCLC")
    if _ttclc is not None:
        _mp["ttc_min_lc"] = float(_ttclc)
    return MobilParams(**_mp)


def _job(args):
    arm_name, seed, out_dir = args
    # S4 边界扫描：旁道间距与时延由环境变量传入（子进程继承）
    # 2026-12-10：加 AAD_HW（源道间距），此前只能改 BASE 常量
    _hw = float(os.environ.get("AAD_HW", BASE["hw"]))
    BASE["hw"] = _hw
    _hws = float(os.environ.get("AAD_HW_SIDE", BASE["hw_side"]))
    _tau = float(os.environ.get("AAD_TAU_COMM", 0.0))
    _ttc = float(os.environ.get("AAD_TTC_MIN", BASE["lc_ttc_min"]))
    BASE["lc_ttc_min"] = _ttc
    BASE["warm"] = float(os.environ.get("AAD_WARM", BASE["warm"]))
    BASE["hw_side"] = _hws
    BASE.setdefault("hook_kw", {})["tau_comm"] = _tau
    t0 = time.time()
    try:
        import numpy as np
        import run_076_periodic as R
        MP = _patch_controller()
        spec = dict(ARMS[arm_name])
        run_arm = spec.pop("run_arm")
        # hook_kw 与 BASE 合并，避免 Aw 的 rt_lo/rt_hi 把 tau_react 挤掉
        if "hook_kw" in spec:
            _hk0 = BASE.get("hook_kw")
            hk: dict = dict(_hk0) if isinstance(_hk0, dict) else {}
            hk.update(spec["hook_kw"])
            # 2026-12-11 任务 1.0.1：ETA 阈值异质性（环境变量传，0/缺省=原标量路径）
            _sig = float(os.environ.get("AAD_TADV_SIGMA", "0") or 0)
            if _sig > 0:
                hk["t_adv_sigma"] = _sig
            # 2026-12-11 任务 1.0.2：装车率（0<pen<1 时按 (盐,种子) 抽嵌套装车集合）
            _pen = float(os.environ.get("AAD_PEN", "1") or 1)
            if _pen < 1.0:
                hk["penetration"] = _pen
                hk["pen_seed"] = int(seed)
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
        # Y2.3-A 功效试点（2026-12-12，任务 1.6.3）：单次强制换道。
        # 规则冻结见 record/1.6.3 §四，跑后不许改。不动内核，只注入 lc_plan。
        if arm_name == "V2AImpulse":
            import numpy as _npi
            a0_path = os.path.join(out_dir, f"A0_{seed}.npz")
            if not os.path.exists(a0_path):
                raise RuntimeError("V2AImpulse 需要同种子 A0 npz（先跑 --arms A0）")
            with _npi.load(a0_path) as _z:
                _x = _z["x"]
                _lane = _z["lane"]
            _K = min(int(round(25.0 / 0.05)), _x.shape[0] - 1)
            _xsrc = float(_x[_K, 0])
            _d = (_xsrc - _x[_K, 1:]) % float(BASE["L"])
            _m = (_lane[_K, 1:] == 0) & (_d >= 550.0) & (_d <= 650.0)
            _idx = _npi.where(_m)[0]
            _rec = {"applied": False, "t0": 25.0, "n_cand": int(_idx.size)}
            if _idx.size == 0:
                print(f"  [Impulse] seed {seed}: 候选池为空 → 未施加")
            else:
                # 2026-12-12 18:06 修订（1.6.3 §十一）：原规则「取最接近 600 m」在 10 个种子里
                # 全选中同一辆车 287（初始车队确定性编号）→ 身份没有随机化。改为候选池内按
                # 种子独立随机抽一辆；RNG 独立，不消耗主仿真随机流。
                import random as _rnd_imp
                _r_imp = _rnd_imp.Random(int(seed) * 1000 + 7)
                _pick = int(_idx[_r_imp.randrange(int(_idx.size))] + 1)
                spec["lc_plan"] = {_pick: 25.0}
                _rec.update(applied=True, veh=_pick, dist=round(float(_d[_pick - 1]), 2),
                            lane_from=int(_lane[_K, _pick]))
                print(f"  [Impulse] seed {seed}: 强制车 {_pick}"
                      f"（距源车 {_d[_pick-1]:.1f} m，车道 {int(_lane[_K,_pick])}）@ 25.0 s")
            with open(os.path.join(out_dir, f"impulse_{seed}.json"), "w", encoding="utf-8") as _f:
                json.dump(_rec, _f, ensure_ascii=False)

        # Yoked 配对臂（V2AYoked，2026-12-09 三家建议）：保留真消息的「放行时机」，
        # 但把换道人选换成随机抽的其他源道车。与 A1PN（保留人选、打乱时机）互补，
        # 用来分离「谁换」和「何时换」。
        if arm_name == "V2AYoked":
            ev_path = os.path.join(out_dir, f"V2A1_{seed}_events.json")
            if not os.path.exists(ev_path):
                raise RuntimeError("缺少同种子 V2A1 的换道事件表，请先跑 V2A1")
            with open(ev_path, encoding="utf-8") as ef:
                evs = json.load(ef)
            msg_evs = [e for e in evs if "msg_t_recv" in e]
            times = [float(e["t_start"]) for e in msg_evs]
            orig = {int(e["veh_id"]) for e in msg_evs}
            # 取同种子 A0 轨迹，筛出 t=400 帧时在源道（lane 0）的车作为候选池
            a0_path = os.path.join(out_dir, f"A0_{seed}.npz")
            import numpy as _np
            if os.path.exists(a0_path):
                _z = _np.load(a0_path)
                _lane0 = _z["lane"][400] if _z["lane"].shape[0] > 400 else _z["lane"][0]
                pool = [int(v) for v in range(1, _z["lane"].shape[1]) if int(_lane0[v]) == 0]
            else:
                pool = [v for v in range(1, 709)]
            pool = [v for v in pool if v not in orig]
            import random as _rnd2
            _r2 = _rnd2.Random(seed + 7777)
            _r2.shuffle(pool)
            chosen = pool[:len(times)]
            if len(chosen) < len(times):
                raise RuntimeError(f"候选池不足：需要 {len(times)}，只有 {len(chosen)}")
            spec["lc_plan"] = dict(zip(chosen, times))
        # 落点匹配臂（V2AYokedPos，任务 1.1.2）：真消息那几次换道发生在**哪个位置**，
        # 就让一个随机车在同一时刻、同一位置换道。条数与落点都匹配，只有身份不同。
        # 判定：若效应仍在（≈1.7），说明「落点」决定风险；若掉到 ≈1，说明「身份」才是关键。
        if arm_name == "V2AYokedPos":
            import numpy as _np2
            ev_path = os.path.join(out_dir, f"V2A1_{seed}_events.json")
            v2_path = os.path.join(out_dir, f"V2A1_{seed}.npz")
            a0_path = os.path.join(out_dir, f"A0_{seed}.npz")
            if not (os.path.exists(ev_path) and os.path.exists(v2_path) and os.path.exists(a0_path)):
                raise RuntimeError("V2AYokedPos 需要同种子的 V2A1 events/npz 与 A0 npz")
            with open(ev_path, encoding="utf-8") as ef:
                evs = json.load(ef)
            msg_evs = [e for e in evs if "msg_t_recv" in e]
            zv = _np2.load(v2_path)
            za = _np2.load(a0_path)
            x_v2, x_a0 = zv["x"], za["x"]
            lane_a0 = za["lane"]
            orig = {int(e["veh_id"]) for e in msg_evs}
            n_veh = x_a0.shape[1]
            import random as _rnd3
            _r3 = _rnd3.Random(seed + 31337)
            used, plan = set(), {}
            tol = 15.0          # 位置匹配容差（m）
            k_extra = int(os.environ.get("AAD_YOKED_EXTRA", "0"))   # 每个时刻追加候选数（剂量匹配用）
            for e in msg_evs:
                vid, t0 = int(e["veh_id"]), float(e["t_start"])
                f = min(int(round(t0 / 0.05)), x_v2.shape[0] - 1)
                x_target = float(x_v2[f, vid])
                lane_t = int(zv["lane"][f, vid])
                cand = [int(v) for v in range(1, n_veh)
                        if v not in orig and v not in used
                        and int(lane_a0[f, v]) == 0          # 只从源道（lane 0）出车
                        and abs(float(x_a0[f, v]) - x_target) <= tol]
                if not cand:
                    cand = [int(v) for v in range(1, n_veh)
                            if v not in orig and v not in used and int(lane_a0[f, v]) == 0]
                if not cand:
                    continue
                pick = _r3.choice(cand)
                used.add(pick)
                plan[pick] = t0
                # 剂量匹配：同一时刻再追加 k 个候选，把执行条数补到 V2A1 的水平
                for _ in range(k_extra):
                    rest = [v for v in cand if v not in used]
                    if not rest:
                        break
                    extra = _r3.choice(rest)
                    used.add(extra)
                    plan[extra] = t0
            spec["lc_plan"] = plan
            print(f"  [YokedPos] seed {seed}: 匹配 {len(plan)}/{len(msg_evs)} 次换道位置")
        # 换道回放（Y2 / Pd2）：按 V2A1 的换道清单原样强制换道，不发消息。
        # 同一辆车若有多条事件，保留最早时刻并计冲突；越界/不在源道的判定交给仿真器（它会报）。
        if arm_name in ("V2AReplayAll", "V2AReplayMsg"):
            ev_path = os.path.join(out_dir, f"V2A1_{seed}_events.json")
            if not os.path.exists(ev_path):
                raise RuntimeError(f"{arm_name} 需要同种子 V2A1 的换道事件表，请先跑 V2A1")
            with open(ev_path, encoding="utf-8") as ef:
                evs = json.load(ef)
            use_msg_only = (arm_name == "V2AReplayMsg")
            sel = [e for e in evs if (not use_msg_only) or ("msg_t_recv" in e)]
            plan_r, dup_r = {}, 0
            for e in sel:
                vid_r, t0_r = int(e["veh_id"]), float(e["t_start"])
                if vid_r in plan_r:
                    dup_r += 1
                    plan_r[vid_r] = min(plan_r[vid_r], t0_r)
                else:
                    plan_r[vid_r] = t0_r
            spec["lc_plan"] = plan_r
            print(f"  [Replay] seed {seed} {arm_name}: 源事件 {len(evs)}，采用 {len(sel)}，"
                  f"计划 {len(plan_r)}（同车冲突 {dup_r}）")
            print(f"  [Replay] {arm_name} 计划已注入 lc_trigger；注意换道有 ~3 s 过渡期")
        # 匹配随机换人（严格版，Y1 / 1.2.7）
        if arm_name == "V2AYokedMatch":
            import numpy as _npM
            ev_path = os.path.join(out_dir, f"V2A1_{seed}_events.json")
            a0_path = os.path.join(out_dir, f"A0_{seed}.npz")
            if not (os.path.exists(ev_path) and os.path.exists(a0_path)):
                raise RuntimeError("V2AYokedMatch 需要同种子的 V2A1 events 与 A0 npz")
            with open(ev_path, encoding="utf-8") as ef:
                evs = json.load(ef)
            msg_evs = [e for e in evs if "msg_t_recv" in e]
            _L = float(BASE["L"]); _DT = 0.05
            za = _npM.load(a0_path)
            X, LN = za["x"], za["lane"]
            n_veh = X.shape[1]
            orig = {int(e["veh_id"]) for e in msg_evs}
            import random as _rndM
            _rm = _rndM.Random(seed + 20261211)      # 独立 RNG，不碰主仿真流
            used, plan = set(), {}
            n_match = n_empty = 0
            TOL = 15.0
            for e in msg_evs:
                t0 = float(e["t_start"]); x0 = float(e["x_start"]); xsrc = float(e["msg_x_src"])
                d0 = (xsrc - x0) % _L                  # 真消息换道点在源车上游的距离
                f = int(round(t0 / _DT)); f = max(0, min(f, X.shape[0] - 1))
                cand = []
                for v in range(1, n_veh):
                    if v in orig or v in used:
                        continue
                    if int(LN[f, v]) != 0:
                        continue
                    d = (xsrc - float(X[f, v])) % _L
                    diff = (d - d0 + _L / 2.0) % _L - _L / 2.0   # 环上最短差
                    if abs(diff) <= TOL:
                        cand.append(v)
                if not cand:
                    n_empty += 1                        # 显式记未匹配，**不降级**
                    continue
                pick = _rm.choice(sorted(cand))
                used.add(pick); plan[pick] = t0; n_match += 1
            spec["lc_plan"] = plan
            with open(os.path.join(out_dir, f"YokedMatch_{seed}_plan.json"), "w", encoding="utf-8") as pf:
                json.dump(dict(seed=seed, n_events=len(msg_evs), n_matched=n_match,
                               n_unmatched_empty=n_empty, plan={str(k): v for k, v in plan.items()}),
                          pf, ensure_ascii=False)
            print(f"  [YokedMatch] seed {seed}: 事件 {len(msg_evs)}，匹配 {n_match}，"
                  f"候选为空 {n_empty}（未匹配，未降级）")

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
        # ---- 1.5.0 创新记录/回放（默认关闭，不影响任何既有结果）----
        # AAD_INNOV_REC=目录 → 记录本种子每步每车抽到的随机数
        # AAD_INNOV_PLAY=目录 → 回放该目录里 <seed> 的创新（用于 B0 复用 A0 的噪声）
        _rec_dir = os.environ.get("AAD_INNOV_REC", "")
        _play_dir = os.environ.get("AAD_INNOV_PLAY", "")
        _HF = None
        if _play_dir:
            import hdm_fast as _HF
            _ip = os.path.join(_play_dir, f"innov_{seed}.npz")
            if not os.path.exists(_ip):
                raise RuntimeError(f"缺创新文件：{_ip}（先跑 A0 并开 AAD_INNOV_REC）")
            with np.load(_ip) as _z:
                _HF.innov_start("play", source=_z["z"])
        elif _rec_dir:
            import hdm_fast as _HF
            _HF.innov_start("record")

        out, res = R.run_one(run_arm, seed, **kw)

        if _HF is not None:
            _buf = _HF.innov_stop()
            if _rec_dir and _buf is not None:
                os.makedirs(_rec_dir, exist_ok=True)
                np.savez_compressed(os.path.join(_rec_dir, f"innov_{seed}.npz"), z=_buf)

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
        except Exception as _e1:  # noqa: BLE001
            # 2026-12-12：事件日志是归因证据链的原料，写不出去必须显式告警（旧版静默 pass）
            print(f"  [WARN] {tag}_v2log.json 写失败：{type(_e1).__name__}: {_e1}", flush=True)
        try:
            with open(os.path.join(out_dir, f"{tag}_events.json"), "w", encoding="utf-8") as ef:
                json.dump(ev, ef, ensure_ascii=False, default=float)
        except Exception as _e2:  # noqa: BLE001
            print(f"  [WARN] {tag}_events.json 写失败：{type(_e2).__name__}: {_e2}", flush=True)
        row = dict(arm=arm_name, seed=seed, run_arm=run_arm,
                   edi_far=out.get("edi_far"), edi_near=out.get("edi_near"),
                   edi_fixed_anchor=out.get("edi_fixed_anchor"),
                   lane_changes=lane_ch,
                   n_lc_events=len(res.get("lc_events") or []),
                   contact=out.get("contact_frames"),
                   min_gap=out.get("min_gap"),
                   adoption=res.get("adoption_summary"),
                   # 2026-12-10：记录配置，否则结果无法自证是哪个场景跑的
                   cfg=dict(hw=float(BASE["hw"]), hw_side=float(BASE["hw_side"]),
                            warm=float(BASE["warm"]), obs=float(BASE["obs"]),
                            hold=float(BASE.get("hold", 0.0)),
                            lc_ttc_min=float(BASE["lc_ttc_min"]),
                            n_veh=int(np.asarray(res["hist_x"]).shape[1])),
                   # 2026-12-12 审查整改：把「结果自证」补全——IDM 参数、环境开关、代码版本。
                   # 没有这些字段，事后无法判断一批结果是哪个内核版本、哪套参数跑出来的。
                   idm=dict(v0=_P.v0, T=_P.T, s0=_P.s0, a=_P.a, b=_P.b,
                            Tprime=_P.Tprime, bmax=_P.bmax, L=_P.L, dt=_P.dt),
                   env=dict(AAD_FAST=os.environ.get("AAD_FAST", ""),
                            AAD_IDM_T=os.environ.get("AAD_IDM_T", ""),
                            AAD_IDM_V0=os.environ.get("AAD_IDM_V0", ""),
                            AAD_IDM_S0=os.environ.get("AAD_IDM_S0", "")),
                   code=dict(commit=_git_commit(), python=sys.version.split()[0]),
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
    ap = argparse.ArgumentParser(allow_abbrev=False)   # 2026-12-12：禁止前缀缩写，避免 --sd 之类被误认
    ap.add_argument("--seeds", required=True)
    ap.add_argument("--arms", default="A1,A0,Aw,Ap,B1,B0")
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--lane-close-x", type=float, default=None,
                    help="Y4.1-B（1.7.3）：封道点绝对坐标；给定即启用车道收窄")
    ap.add_argument("--lane-close-n", type=int, default=1,
                    help="被封车道数（编号 < n 的车道在 x_close 处终止），默认 1")
    ap.add_argument("--open-road", action="store_true", default=False,
                    help="Y4.1-B（1.7.1）：关掉周期环绕，按开放直道跑（指标同时去环形）")
    ap.add_argument("--hw", type=float, default=None,
                    help="源车道车头间距（m），默认 45。**必须显式声明，否则 --hw 会被 argparse "
                         "前缀缩写静默当成 --hw-side，跑错配置且不报错**")
    ap.add_argument("--hw-side", type=float, default=None, help="旁车道车头间距（m），默认 80")
    ap.add_argument("--tau-comm", type=float, default=None, help="消息通信时延（s），默认 0")
    ap.add_argument("--ttc-min", type=float, default=None, help="换道最小 TTC（s），默认 4（只改内核门，MOBIL 门固定 4）")
    ap.add_argument("--warm", type=float, default=None, help="预热时长（s），默认 20")
    ap.add_argument("--tadv-sigma", type=float, default=None,
                    help="每车 ETA 阈值异质性标准差（s），默认 0=全体同一阈值（S10）")
    ap.add_argument("--penetration", type=float, default=None,
                    help="装车率 0-1，默认 1=全部装车（S11 渗透率）")
    args = ap.parse_args()
    # 2026-12-10：allow_abbrev 默认 True 会让 --hw 静默匹配 --hw-side，必须显式检查
    if args.lane_close_x is not None:
        # Y4.1-B（1.7.3）：封道。必须走环境变量（worker 是独立进程）
        os.environ["AAD_LANE_CLOSE_X"] = str(args.lane_close_x)
        os.environ["AAD_LANE_CLOSE_N"] = str(args.lane_close_n)
        BASE["lane_close_x"] = float(args.lane_close_x)
        BASE["lane_close_n"] = int(args.lane_close_n)
    if args.open_road:
        # Y4.1-B（1.7.1）：开放直道——关环绕，指标去环形。
        # 🔴 必须走环境变量：worker 是独立进程（spawn），改 BASE 传不过去（实测两次结果逐位相同）。
        os.environ["AAD_OPEN_ROAD"] = "1"
        BASE["open_road"] = True
    if args.hw is not None:
        os.environ["AAD_HW"] = str(args.hw)
    if args.hw_side is not None:
        os.environ["AAD_HW_SIDE"] = str(args.hw_side)
    if args.tau_comm is not None:
        os.environ["AAD_TAU_COMM"] = str(args.tau_comm)
    if args.ttc_min is not None:
        os.environ["AAD_TTC_MIN"] = str(args.ttc_min)
    if args.warm is not None:
        os.environ["AAD_WARM"] = str(args.warm)
    if args.tadv_sigma is not None:
        os.environ["AAD_TADV_SIGMA"] = str(args.tadv_sigma)
    if args.penetration is not None:
        os.environ["AAD_PEN"] = str(args.penetration)

    seeds = _parse_seeds(args.seeds)
    # 2026-12-12：重复种子会让同一配置覆盖写同名 npz，事后无法分辨。
    _dup = sorted({x for x in seeds if seeds.count(x) > 1})
    if _dup:
        raise SystemExit(f"种子列表有重复：{_dup}（同一配置会覆盖写 npz，禁止）")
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
