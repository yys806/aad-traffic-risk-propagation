#!/usr/bin/env bash
# AAD 2.4.5 换道并发速率小样本扫描
set -u
cd /d/shen/TJU/AAD/code/scripts/hdm || exit 1
PY=/d/miniconda/python.exe
OUT=/d/shen/TJU/AAD/code/outputs/replay/aad-rate-1202
mkdir -p "$OUT"
$PY scan_rate.py 2 1 171 176 > "$OUT/w2_m1.log" 2>&1 &
$PY scan_rate.py 3 1 171 176 > "$OUT/w3_m1.log" 2>&1 &
$PY scan_rate.py 5 2 171 176 > "$OUT/w5_m2.log" 2>&1 &
wait
echo ALL_DONE
