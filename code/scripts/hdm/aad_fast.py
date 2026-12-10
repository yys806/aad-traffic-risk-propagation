"""AAD 仿真内核加速开关（perf/numpy-vec）。

默认走新路径（逐位等价的加速实现）；设环境变量 AAD_FAST=0 退回原实现。
所有加速路径都必须与原实现逐位一致，原实现保留不删。
"""
import os

FAST = os.environ.get("AAD_FAST", "1").strip() != "0"
