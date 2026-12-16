#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD 2.4.5 换道并发速率扫描（小样本）
用法：python scan_rate.py anchor | <window> <max> <s0> <s1>
"""
from __future__ import annotations

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]

import json, os, sys, time
sys.path.insert(0, r"D:/shen/TJU/AAD/code/scripts/hdm")
import numpy as np  # noqa: E402
import controller_v7 as C  # noqa: E402
import run_076_periodic as R  # noqa: E402
from mobil import MobilParams  # noqa: E402

_o = C.ControllerConfig
class P(_o):
    def __init__(self, **kw):
        kw["tau_act"] = 0.0; kw["T_act"] = R.DT; super().__init__(**kw)
C.ControllerConfig = P
C.ControllerV7.apply_safety = lambda self, vid, control, lead=None: C.SafetyResult(
    u_safe=float(control.u_cmd), status="OK", avoidable=True, min_predicted_gap=float("nan"), reason=None)
MP = MobilParams(a_th=0.2, min_gap_safe=30.0, b_safe=0.01, ttc_min_lc=4.0)
L = 6000.0
OUT = str(_repo / "code/outputs/replay/aad-rate-1202")
BASE = str(_repo / "dataset/runs/aad-stage1-1201/base16")
os.makedirs(OUT, exist_ok=True)

def run(win, mx, seed, dump=None):
    kw = dict(obs=140.0, L=L, hw=45.0, hw_side=80.0, hold=600.0,
              lane_change=True, lc_skip_mobil=False, mobil_params=MP)
    out, res = R.run_one("11b", seed, controller=True, msg_mode="lanechange",
                         hook_kw={"tau_react": 1.0}, lc_rate_window=win, lc_rate_max=mx, **kw)
    if dump:
        np.savez_compressed(dump, x=np.asarray(res["hist_x"], dtype=np.float32),
                            v=np.asarray(res["hist_v"], dtype=np.float32),
                            lane=np.asarray(res["hist_lane"], dtype=np.int8),
                            drac=np.asarray(res["drac"], dtype=np.float32))
    return out, res

def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "anchor":
        out, res = run(0.0, 0, 171, dump=os.path.join(OUT, "anchor_s171.npz"))
        a = np.load(os.path.join(OUT, "anchor_s171.npz")); b = np.load(os.path.join(BASE, "s171_11b.npz"))
        same = all(np.array_equal(a[k], b[k]) for k in ("x", "v", "lane", "drac"))
        print("anchor: edi_far=", out.get("edi_far"), "n_lc=", len(res.get("lc_events") or []),
              "blocked=", res.get("lc_rate_blocked"), "逐位一致:", same)
        return 0
    win, mx, s0, s1 = float(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    do_dump = len(sys.argv) > 5 and sys.argv[5] == "dump"
    jl = os.path.join(OUT, "rate.jsonl")
    for seed in range(s0, s1 + 1):
        t0 = time.time()
        try:
            dump = os.path.join(OUT, f"s{seed}_w{win:g}_m{mx}.npz") if do_dump else None
            out, res = run(win, mx, seed, dump=dump)
            rec = dict(window=win, max_rate=mx, seed=seed, arm="11b",
                       edi=out.get("edi_fixed_anchor"), edi_far=out.get("edi_far"),
                       edi_near=out.get("edi_near"), contact=out.get("contact_frames"),
                       n_lc=len(res.get("lc_events") or []),
                       blocked=res.get("lc_rate_blocked"),
                       pending=res.get("lc_trigger_pending"),
                       min_gap=out.get("min_gap"), secs=round(time.time()-t0, 1))
        except Exception as e:  # noqa: BLE001
            rec = dict(window=win, max_rate=mx, seed=seed, arm="11b",
                       error=f"{type(e).__name__}: {e}", secs=round(time.time()-t0, 1))
        with open(jl, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n"); f.flush()
        print(f"w={win:g} max={mx} s{seed}: far={rec.get('edi_far')} n_lc={rec.get('n_lc')} "
              f"blocked={rec.get('blocked')} ({rec['secs']}s)", flush=True)
    print("DONE", flush=True)
    return 0

if __name__ == "__main__":
    sys.exit(main())
