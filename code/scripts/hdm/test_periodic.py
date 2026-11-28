"""周期环绕（持续车流）单元测试。

要证明的四件事：
 1. 关闭环形时行为与旧版逐位相同（period=None 时头车无前车）
 2. 开启环形时，头车的前车是队尾车（跨接缝那一对）
 3. 跨接缝的净间距 = 中心距取模 − 车长，与真实几何一致
 4. 任意时刻所有车都恰好有一个前车（环上没有「自由流头车」）
"""
import sys
from pathlib import Path

import numpy as np

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import hdm_core_v3 as V3  # noqa: E402
from hdm_core_v3 import P  # noqa: E402


def _ring_state(n, hw, L, shift=0.0):
    """构造 n 辆车等间距铺在环路 [0, L) 上，整体前移 shift。"""
    x = shift - np.arange(n, dtype=float) * hw
    lane = np.zeros(n, dtype=int)
    return x, lane


def test_nonperiodic_head_has_no_leader():
    x, lane = _ring_state(10, 45.0, 1e9)
    idx = V3.build_lane_index(x, lane, n_lanes=1)
    head = int(np.argmax(x))
    assert idx.get_leader(head) is None


def test_periodic_head_leader_is_tail():
    n, hw, gap = 10, 45.0, 60.0
    L = (n - 1) * hw + gap
    x, lane = _ring_state(n, hw, L)
    idx = V3.build_lane_index(x, lane, n_lanes=1, period=L)
    head = int(np.argmax(x))
    tail = int(np.argmin(x))
    assert idx.get_leader(head) == tail, "环形下头车的前车必须是队尾车"


def test_periodic_gap_across_seam():
    n, hw, gap = 10, 45.0, 60.0
    L = (n - 1) * hw + gap
    x, lane = _ring_state(n, hw, L)
    idx = V3.build_lane_index(x, lane, n_lanes=1, period=L)
    head, tail = int(np.argmax(x)), int(np.argmin(x))
    assert idx.get_leader(head) == tail
    # 期望净距：环上从 head 往前走到 tail 的距离（60 m 空隙）减车长
    expect = (x[tail] - x[head]) % L - P.L
    got = V3._periodic_gap(x[tail] - x[head], L)
    assert abs(got - expect) < 1e-9
    assert abs(got - (gap - P.L)) < 1e-9


def test_periodic_every_vehicle_has_leader():
    n, hw, gap = 12, 45.0, 30.0
    L = (n - 1) * hw + gap
    for shift in (0.0, 1234.5, 5999.0, 12000.0):
        x, lane = _ring_state(n, hw, L, shift=shift)
        idx = V3.build_lane_index(x, lane, n_lanes=1, period=L)
        leaders = [idx.get_leader(i) for i in range(n)]
        assert all(l is not None for l in leaders), f"shift={shift} 存在无前车的车辆"
        assert len(set(leaders)) == n, f"shift={shift} 前车映射不是一一对应"


def test_periodic_leader_chain_is_monotone():
    """沿前车链走 n 步应回到自己（环上是一个完整循环）。"""
    n, hw, gap = 8, 45.0, 20.0
    L = (n - 1) * hw + gap
    x, lane = _ring_state(n, hw, L, shift=2500.0)
    idx = V3.build_lane_index(x, lane, n_lanes=1, period=L)
    cur = 0
    seen = []
    for _ in range(n):
        cur = idx.get_leader(cur)
        seen.append(cur)
    assert cur == 0, "前车链未闭合"
    assert len(set(seen)) == n


def test_periodic_gap_matches_geometry_after_crossing():
    """头车越过 L 之后，跨接缝间距仍应是真实的 60 m 空隙。"""
    n, hw, gap = 10, 45.0, 60.0
    L = (n - 1) * hw + gap
    x, lane = _ring_state(n, hw, L, shift=L + 100.0)  # 全队越过一圈再多 100 m
    idx = V3.build_lane_index(x, lane, n_lanes=1, period=L)
    head, tail = int(np.argmax(x)), int(np.argmin(x))
    assert idx.get_leader(head) == tail
    got = V3._periodic_gap(x[tail] - x[head], L)
    assert abs(got - (gap - P.L)) < 1e-9


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
    print("全部通过")