#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""EDI 口径唯一实现（AAD 主结局与全部分解共用）

背景（2026-12-12 审查发现）：
    主程序 `hdm/run_076_periodic.py::zone_edi` 的定义是
        EDI = dt * Σ min(max(DRAC - drac_th, 0), cap)        # cap = 5.6（原始 DRAC 尺度）
    但 5 个分析脚本写成 `clip(DRAC - th, 0, cap - th)` = clip(..., 0, 2.2)，
    即超额截顶 2.2 而不是 5.6。两套口径给出的源道 EDI 合计
    （1877.7/3195.8 vs 1925.5/3320.1）不同，因此那些分解不是主指标的分解。

本模块把口径固定为一处，任何新脚本只许调用这里，不许自己写 clip。

用法：
    from edi_metrics import edi_excess, zone_edi_sum
    ex = edi_excess(drac)                 # 超额，单位同 DRAC（m/s^2）
    edi = dt * ex.sum()

自测：
    python edi_metrics.py
"""
from __future__ import annotations

import numpy as np

DRAC_TH = 3.4      # 触发阈值（m/s^2）
DRAC_CAP = 5.6     # **超额**上限（不是原始 DRAC 上限）。超额 = DRAC - DRAC_TH，截在 [0, 5.6]；
                   # 因此原始 DRAC 在 3.4 + 5.6 = 9.0 处饱和。与 DRAC_TH 的差 2.2 是另一回事，别混。
DT = 0.05


def edi_excess(drac, threshold: float = DRAC_TH, cap: float = DRAC_CAP):
    """返回逐元素「超额」，已按 [0, cap] 截顶。

    与主程序 `run_076_periodic.zone_edi` 完全一致：
        min(max(DRAC - threshold, 0), cap)
    即 **cap 作用在超额上**，原始 DRAC 在 threshold + cap = 9.0 处饱和。
    （旧 5 个分析脚本误写成 clip(..., 0, cap - threshold)，超额被压到 2.2。）
    """
    d = np.asarray(drac, dtype=np.float64)
    return np.where(np.isfinite(d), np.clip(d - threshold, 0.0, cap), 0.0)


def edi_sum(drac, dt: float = DT, threshold: float = DRAC_TH, cap: float = DRAC_CAP) -> float:
    """对一组 DRAC 求 EDI（不含任何窗口筛选）。"""
    return float(edi_excess(drac, threshold, cap).sum()) * dt


def zone_mask(x, x_src: float, L: float, lo: float = 400.0, hi: float = 1500.0):
    """目标区掩码：源车上游 (lo, hi] 米（按行驶方向，环形用模运算）。

    与 `run_076_periodic.zone_edi(mode="fixed", near_skip=lo)` 的判定一致：
        d = (x_src - x) mod L,  lo < d <= hi
    """
    x = np.asarray(x, dtype=np.float64)
    d = (x_src - x) % L
    return (d > lo) & (d <= hi)


def zone_edi_sum(x, drac, x_src: float, L: float, lo: float = 400.0, hi: float = 1500.0,
                 dt: float = DT, threshold: float = DRAC_TH, cap: float = DRAC_CAP) -> float:
    """目标区 EDI（主结局口径）：只对区内且净距>0 的帧求和（净距筛选由调用方保证）。"""
    m = zone_mask(x, x_src, L, lo, hi)
    return edi_sum(np.asarray(drac)[m], dt, threshold, cap)


def _selftest() -> int:
    """最小测试：7.0 与 9.0 两例能直接抓住旧的 2.2 截顶错误。"""
    cases = [(3.0, 0.0), (3.4, 0.0), (4.4, 1.0), (5.6, 2.2), (7.0, 3.6), (9.0, 5.6), (12.0, 5.6)]
    bad = 0
    for drac, want in cases:
        got = float(edi_excess(drac))
        ok = abs(got - want) < 1e-12
        print(f"  DRAC={drac:5.1f}  超额={got:.4f}  期望={want:.4f}  {'OK' if ok else 'FAIL'}")
        bad += (not ok)
    # 窗口自测：环长 1000，源车在 500；d=(500-x)%1000
    #   x=100 → d=400（不在 (400,1500]）；x=0 → d=500（在）；x=600 → d=900（在）
    m = zone_mask(np.array([100.0, 0.0, 600.0]), 500.0, 1000.0)
    print(f"  窗口自测 mask={m.tolist()} 期望 [False, True, True]")
    bad += (m.tolist() != [False, True, True])
    print("自测通过" if bad == 0 else f"自测失败 {bad} 项")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(_selftest())
