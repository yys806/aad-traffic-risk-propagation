"""基线闸门：任何控制器改动后必须先跑这个，不过关不许跑事件组。

固化 0.7.5 的根因结论（jerk 限幅被误施加于基线车 = 车队失稳主因）。

判据（改自协议锁 v1.2 的前置条件）：
  在 hw=45 m（时距 2.04 s，原锁值）、N=100、obs=180 s 下，
  `(0,0)` 无事件无消息臂必须：
    1. 最小净距 > 0（不穿模）
    2. 不可避撞步数 = 0
    3. max_drac < 9 m/s²（物理饱和界内）

为什么盯这几条：
  · 真实车流在 2 s 以上时距下不会自己追尾。在这里撞的模型就是无效的。
  · 若基线自己撞车，所有风险指标（DRAC）会被碰撞污染成物理不可能值（实测出现过 185 m/s²）。

用法：
  python test_baseline_gate.py            # 快速（1 种子 180 s，约 5 分钟）
  AAD_GATE_FULL=1 python test_baseline_gate.py   # 完整（3 种子 360 s）
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_070a_v7_smoke as M

HW = 45.0
N = 100

FULL = os.environ.get("AAD_GATE_FULL") == "1"
SEEDS = [0, 1, 2] if FULL else [0]
OBS = 360.0 if FULL else 180.0


def run_one(seed):
    M.N_VEH = N
    M.OBSERVE = OBS
    M.HW = HW
    M.SEED = seed
    r = M.run_arm("(0,0)", event=False, msg_kind=None, verbose=False)
    mg = np.asarray(r["res"]["min_gap"], dtype=float)[1:]
    drac = np.asarray(r["res"]["max_drac"], dtype=float)[1:]
    return dict(
        seed=seed,
        min_gap=float(np.nanmin(mg)),
        max_drac=float(np.nanmax(drac)),
        infeasible=int(r["hook"].infeasible_steps),
    )


def main():
    print(f"基线闸门：hw={HW:.0f} m, N={N}, obs={OBS:.0f}s, "
          f"种子={SEEDS}{'（完整）' if FULL else '（快速）'}")
    fails = []
    for seed in SEEDS:
        res = run_one(seed)
        ok_gap = res["min_gap"] > 0.0
        ok_inf = res["infeasible"] == 0
        ok_drac = res["max_drac"] < 9.0
        ok = ok_gap and ok_inf and ok_drac
        print(f"  seed={res['seed']}  最小净距={res['min_gap']:8.2f}  "
              f"max_drac={res['max_drac']:7.2f}  不可避撞={res['infeasible']:3d}  "
              f"→ {'通过' if ok else '失败'}"
              + ("" if ok_gap else "  [净距非正：穿模]")
              + ("" if ok_inf else "  [存在不可避撞步]")
              + ("" if ok_drac else "  [DRAC 超物理界]"))
        if not ok:
            fails.append(res)

    print()
    if fails:
        print("❌ 基线闸门未过。常见原因排查顺序：")
        print("   1. SafetyLayer 的 jerk 限幅是否又被无条件施加了？")
        print("      正确做法：comfort=bool(control.active)，只对有消息的车限幅。")
        print("      证据：关掉 jerk 后净距从 −2.68 转 +2.23；调执行延迟无效。")
        print("   2. 执行器是否仍在所有车上统一施加？（这是对的，不要动）")
        print("   3. 初始状态是否处于动力学平衡？")
        return 1
    print("✅ 基线闸门通过：无事件无消息的车队不穿模、无不可避撞、DRAC 在物理界内")
    return 0


if __name__ == "__main__":
    sys.exit(main())
