#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD 2.4.4 换道间隙扫描（小样本快扫，摸悬崖）

目的：按 Gemini/GPT 建议，先用少量种子扫 lc_gap_min / lc_ttc_min，看换道成功率的悬崖在哪，
      再决定是否值得跑全量。只跑 11b 臂（10 臂不受 lc_gap_min 影响，可复用既有数据）。

用法：
  python scan_gap.py anchor          # 等价性锚点：默认参数跑 s171，与 base16 逐位对比
  python scan_gap.py <gap> <ttc> <s0> <s1>
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]


import json
import os
import sys
import time

sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import numpy as np  # noqa: E402
import controller_v7 as C  # noqa: E402
import run_076_periodic as R  # noqa: E402
from mobil import MobilParams  # noqa: E402

_o = C.ControllerConfig


class P(_o):
    def __init__(self, **kw):
        kw["tau_act"] = 0.0
        kw["T_act"] = R.DT
        super().__init__(**kw)


C.ControllerConfig = P
C.ControllerV7.apply_safety = lambda self, vid, control, lead=None: C.SafetyResult(
    u_safe=float(control.u_cmd), status="OK", avoidable=True,
    min_predicted_gap=float("nan"), reason=None)

MP = MobilParams(a_th=0.2, min_gap_safe=30.0, b_safe=0.01, ttc_min_lc=4.0)
L = 6000.0
OUT = str(_repo / "code/outputs/replay/aad-gap-1202")
BASE = str(_repo / "dataset/runs/aad-stage1-1201/base16")
os.makedirs(OUT, exist_ok=True)


def run(gap, ttc, seed, dump=None):
    kw = dict(obs=140.0, L=L, hw=45.0, hw_side=80.0, hold=600.0,
              lane_change=True, lc_skip_mobil=False, mobil_params=MP)
    out, res = R.run_one("11b", seed, controller=True, msg_mode="lanechange",
                         hook_kw={"tau_react": 1.0},
                         lc_gap_min=gap, lc_ttc_min=ttc, **kw)
    if dump:
        np.savez_compressed(dump,
                            x=np.asarray(res["hist_x"], dtype=np.float32),
                            v=np.asarray(res["hist_v"], dtype=np.float32),
                            lane=np.asarray(res["hist_lane"], dtype=np.int8),
                            drac=np.asarray(res["drac"], dtype=np.float32))
    return out, res


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "anchor":
        t0 = time.time()
        out, res = run(25.0, 4.0, 171, dump=os.path.join(OUT, "anchor_s171_11b.npz"))
        print("anchor 完成", round(time.time() - t0, 1), "s  edi_far=", out.get("edi_far"),
              "n_lc=", len(res.get("lc_events") or []))
        # 与 base16 对比
        a = np.load(os.path.join(OUT, "anchor_s171_11b.npz"))
        b = np.load(os.path.join(BASE, "s171_11b.npz"))
        same = all(np.array_equal(a[k], b[k]) for k in ("x", "v", "lane", "drac"))
        print("与 base16 逐位一致:", same)
        return 0

    gap, ttc, s0, s1 = float(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    jl = os.path.join(OUT, "gap.jsonl")
    for seed in range(s0, s1 + 1):
        t0 = time.time()
        try:
            out, res = run(gap, ttc, seed)
            rec = dict(gap=gap, ttc=ttc, seed=seed, arm="11b",
                       edi=out.get("edi_fixed_anchor"), edi_far=out.get("edi_far"),
                       edi_near=out.get("edi_near"), contact=out.get("contact_frames"),
                       n_lc=len(res.get("lc_events") or []),
                       min_gap=out.get("min_gap"), max_drac=out.get("max_drac"),
                       secs=round(time.time() - t0, 1))
        except Exception as e:  # noqa: BLE001
            rec = dict(gap=gap, ttc=ttc, seed=seed, arm="11b",
                       error=f"{type(e).__name__}: {e}", secs=round(time.time() - t0, 1))
        with open(jl, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
        print(f"gap={gap:g} ttc={ttc:g} s{seed}: far={rec.get('edi_far')} n_lc={rec.get('n_lc')} "
              f"contact={rec.get('contact')} ({rec['secs']}s)", flush=True)
    print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
