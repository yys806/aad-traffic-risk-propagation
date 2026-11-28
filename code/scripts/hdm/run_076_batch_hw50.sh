#!/usr/bin/env bash
# 0.7.6 工作点（hw=50，关换道）批量：基线 + 事件两臂 × 10 种子
set -u
PY=D:/miniconda/python.exe
DIR=D:/shen/TJU/AAD/code/scripts/hdm
OUT=D:/shen/TJU/AAD/code/outputs/analysis/0.7.6_hw50_10
mkdir -p "$OUT"
cd "$DIR" || exit 1

run_one() {
  local arm=$1 s=$2
  local j="$OUT/arm${arm}_s${s}.json"
  if [ -s "$j" ]; then echo "skip $arm s$s"; return 0; fi
  "$PY" run_076_periodic.py --arm "$arm" --seed "$s" --obs 140 --L 6000 --hw 50 --no-lc \
      --json "$j" > "$OUT/arm${arm}_s${s}.log" 2>&1
  echo "done $arm s$s rc=$?"
}

for arm in 00 10; do
  for s in 0 1 2 3 4 5 6 7 8 9; do
    run_one "$arm" "$s" &
    while [ "$(jobs -rp | wc -l)" -ge 2 ]; do wait -n; done
  done
done
wait
echo ALLDONE