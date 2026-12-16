#!/usr/bin/env bash
# AAD 2.4.4 换道间隙小样本快扫（摸悬崖，不跑全量）
set -u
cd /d/shen/TJU/AAD/code/scripts/hdm || exit 1
PY=/d/miniconda/python.exe
OUT=/d/shen/TJU/AAD/code/outputs/replay/aad-gap-1202
mkdir -p "$OUT"
$PY scan_gap.py 30 4 171 176 > "$OUT/s30_t4.log" 2>&1 &
$PY scan_gap.py 35 4 171 176 > "$OUT/s35_t4.log" 2>&1 &
$PY scan_gap.py 40 4 171 176 > "$OUT/s40_t4.log" 2>&1 &
$PY scan_gap.py 25 5 171 176 > "$OUT/s25_t5.log" 2>&1 &
wait
echo ALL_DONE
