#!/usr/bin/env bash
# AAD 2.4.2 独立验证跑批（协议锁 v2.0 冻结后执行）
# 种子 203-234，四格 128 单元，四路并行。日志只记进度，不记数值（解盲纪律）。
set -u
cd /d/shen/TJU/AAD/code/scripts/hdm || exit 1
PY=/d/miniconda/python.exe
OUT=/d/shen/TJU/AAD/code/outputs/replay/aad-verify-1202
mkdir -p "$OUT"
$PY verify_run.py 203 210 > "$OUT/run_a.log" 2>&1 &
$PY verify_run.py 211 218 > "$OUT/run_b.log" 2>&1 &
$PY verify_run.py 219 226 > "$OUT/run_c.log" 2>&1 &
$PY verify_run.py 227 234 > "$OUT/run_d.log" 2>&1 &
wait
echo ALL_DONE
