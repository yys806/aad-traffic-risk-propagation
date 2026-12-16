#!/bin/bash
# 0.7.4 多种子：seed 1..9，每个种子跑四臂（4 进程），串行推进
cd "D:/shen/TJU/AAD/code/scripts/hdm"
mkdir -p "../../outputs/replay/kt9"
for s in 1 2 3 4 5 6 7 8 9; do
  echo "===== seed $s 开始 $(date +%H:%M:%S) ====="
  AAD074_N=100 AAD074_OBS=360 AAD074_HW=75 AAD074_SEED=$s AAD074_WORKERS=4 \
    D:/miniconda/python.exe -u run_070b_full.py > "D:/shen/TJU/AAD/code/outputs/replay/kt9/seed${s}.log" 2>&1
  echo "===== seed $s 结束 $(date +%H:%M:%S) ====="
done
echo "ALL_DONE"
