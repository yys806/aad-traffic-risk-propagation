#!/usr/bin/env bash
# 0.7.6 持续车流批量：四臂 × 10 种子（无消息两臂先跑，用于基线闸门）
# 用法：bash run_076_batch.sh <arms> <seeds>
#   例：bash run_076_batch.sh "00 10" "0 1 2 3 4 5 6 7 8 9"
set -u
ARMS=${1:-"00 10"}
NOLC=${3:-"--no-lc"}
SEEDS=${2:-"0 1 2 3 4 5 6 7 8 9"}
PY=D:/miniconda/python.exe
DIR=D:/shen/TJU/AAD/code/scripts/hdm
OUT=D:/shen/TJU/AAD/code/outputs/analysis/0.7.6_periodic
mkdir -p "$OUT"
cd "$DIR" || exit 1

run_one() {
  local arm=$1 s=$2
  local j="$OUT/arm${arm}_s${s}.json"
  if [ -s "$j" ]; then echo "skip $arm s$s"; return 0; fi
  "$PY" run_076_periodic.py --arm "$arm" --seed "$s" --obs 140 --L 6000 --hw 45 $NOLC \
      --json "$j" > "$OUT/arm${arm}_s${s}.log" 2>&1
  local rc=$?
  echo "done $arm s$s rc=$rc"
}

for arm in $ARMS; do
  for s in $SEEDS; do
    run_one "$arm" "$s" &
    while [ "$(jobs -rp | wc -l)" -ge 2 ]; do wait -n; done
  done
done
wait
echo ALLDONE