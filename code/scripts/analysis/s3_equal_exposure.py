#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S3 等暴露检验（E1b）：按驻留时长分层，看个体降幅是否还在。

做法（与 analyze_tonight.py 同口径）：
1. 目标区队列 = 基线 k0 时刻位于源车上游 400–1500 m 的那批车（vid 在两臂中相同）。
2. 对每辆车算：在目标区的驻留时间（帧数×dt）与目标区 EDI。
3. 用**基线驻留时长**分四层；每层算处理/基线的 EDI 比。
4. 若各层比值都 <0.80，说明个体降幅不是「躲开拥堵、暴露变短」造成的。

数据源：v2s1（240–259）与 v2s2（321–340），只取 A0 与 V2A1。
"""

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]

import json
import os
import sys
import numpy as np

sys.path.insert(0, r"D:/shen/TJU/AAD/dataset/runs/aad-tonight-1202")
from analyze_tonight import ZONE, K0, L, DT, excess  # noqa: E402

BASES = [str(_repo / "code/outputs/replay/aad-stage1-agent/v2fixed_batch")]
OUT = str(_repo / "code/outputs/replay/aad-stage1-agent/s3_equal_exposure_fixed.json")


def load(base, seed, arm):
    p = os.path.join(base, f"{arm}_{seed}.npz")
    if not os.path.exists(p):
        return None
    z = np.load(p)
    return dict(x=z["x"].astype(np.float32), v=z["v"].astype(np.float32),
                drac=z["drac"].astype(np.float32))


def car_stats(dat, idx, t0x):
    """每辆目标区队列车：在目标区的驻留时长（s）与全程 EDI。"""
    n = len(idx)
    dwell = np.zeros(n)
    edi = np.zeros(n)
    for k in range(K0, dat["x"].shape[0]):
        ds = (t0x - dat["x"][k][idx]) % L
        inz = (ds > ZONE[0]) & (ds <= ZONE[1]) & (idx != 0)
        dwell += inz.astype(float) * DT
        g = excess(dat["drac"][k][idx])
        g = np.where(np.isfinite(g), g, 0.0)
        edi += g * DT   # 全程累计（与 lag_total 同口径），inz 只用于算驻留时长
    return dwell, edi


def main():
    rows = []
    for base in BASES:
        seeds = sorted({int(f.split("_")[1].split(".")[0]) for f in os.listdir(base)
                        if f.startswith("A0_") and f.endswith(".npz")})
        for _i, s in enumerate(seeds):
            print(f"[进度] {os.path.basename(base)} 种子 {s} ({_i+1}/{len(seeds)})", flush=True)
            b, h = load(base, s, "A0"), load(base, s, "V2A1")
            if b is None or h is None:
                continue
            t0x = float(b["x"][K0, 0])
            ds0 = (t0x - b["x"][K0]) % L
            idx = np.where((ds0 > ZONE[0]) & (ds0 <= ZONE[1]) & (np.arange(ds0.size) != 0))[0]
            if idx.size < 10:
                continue
            db, eb = car_stats(b, idx, t0x)
            dh, eh = car_stats(h, idx, t0x)
            for i, vid in enumerate(idx):
                rows.append(dict(seed=s, vid=int(vid),
                                 dwell_base=float(db[i]), dwell_msg=float(dh[i]),
                                 edi_base=float(eb[i]), edi_msg=float(eh[i])))
    arr = {k: np.array([r[k] for r in rows]) for k in
           ("dwell_base", "dwell_msg", "edi_base", "edi_msg")}

    # 按基线驻留时长分四层
    q = np.quantile(arr["dwell_base"], [0.25, 0.5, 0.75])
    layer = np.digitize(arr["dwell_base"], q)
    out = {"n_car": len(rows), "layers": []}
    for li in range(4):
        m = layer == li
        eb, eh = arr["edi_base"][m], arr["edi_msg"][m]
        tb = eb.sum()
        th = eh.sum()
        out["layers"].append(dict(layer=li, n=int(m.sum()),
                                  dwell_med=round(float(np.median(arr["dwell_base"][m])), 1),
                                  ratio=(th / tb) if tb > 0 else None,
                                  edi_base=round(float(tb), 1),
                                  edi_msg=round(float(th), 1)))

    # 等暴露子样本：两臂驻留时长差 ≤ 5 s
    eq = np.abs(arr["dwell_base"] - arr["dwell_msg"]) <= 5.0
    tb, th = arr["edi_base"][eq].sum(), arr["edi_msg"][eq].sum()
    out["equal_exposure"] = dict(n=int(eq.sum()),
                                 ratio=(th / tb) if tb > 0 else None,
                                 edi_base=round(float(tb), 1),
                                 edi_msg=round(float(th), 1))

    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    print("saved", OUT)


if __name__ == "__main__":
    main()
