#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.7.8 / Y4.1-D 第二轮（甲-2）：SUMO 里按 ETA 挑车，复现消息驱动换道。

与 1.7.7 的区别：1.7.7 是「窗口内全员强制换道」（剂量远超主批），本轮改成
**按自研内核的真实决策规则挑车**，只换被挑中的，每车一次。

自研内核逻辑（run_070a_v7_smoke.py:776-855，已逐行核实）：
    _est = x_src + w_tail × (t − t_evt)          w_tail = −3.18（负 → 队尾上游退）
    _D   = _est − x[vid]                          ≤0 跳过
    _eta = _D / max(v[vid] − w_tail, 1e-3)
    if _eta ≤ 2.0            → 兜底减速 a = max(−(v−3)²/(2·max(_D−5,1)), −1.7)
    elif _eta ≤ 20.0         → 授予一次换道许可（tau_react=0 → 立即）
    每车只触发一次（v2_triggered 去重）

接收范围（run_076_periodic.py:26,191）：R_MSG = 1500 m，且 only_src_lane=True
（只有 0 号道 = 源道的车收信）。

指标：EDI 同自研内核口径（锚点 t=20 s 源车位置，窗口 (400,1500] m，
      dt·Σ min(max(DRAC−3.4,0),5.6)，DRAC = closing²/(2·gap)）。

用法：
  python sumo_probe_178.py --out <json> --seeds 1001-1005 --hw 45
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as st
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np

CODE_ROOT = Path(__file__).resolve().parents[2]
SRC = CODE_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from riskprop.stage_0_5_sumo import _sumo_binary, _netconvert_binary  # noqa: E402

# ---- 自研内核参数（逐项核实过，见模块 docstring）----
DT = 1.0
DRAC_TH = 3.4
CAP = 5.6
D_LO, D_HI = 400.0, 1500.0
WARM_S = 20.0            # 事件时刻 t_evt = 20 s
OBS_S = 300.0
CAR_LEN = 5.0
BLOCK_X = 700.0
SEG = 1000.0
N_SEG = 15
N_LANES = 3

W_TAIL = -3.18           # 激波速度（负）
T_ADV = 20.0             # ETA 阈值
FB_ETA = 2.0             # 兜底阈值
TAU_REACT = 0.0          # 反应延迟（主批 = 0）
R_MSG = 1500.0           # 接收半径
V_QUEUE = 3.0            # 排队速度
MSG_TTL = 120.0


def build_long_network(work: Path) -> Path:
    work.mkdir(parents=True, exist_ok=True)
    nodes = [f'  <node id="n{i}" x="{i * SEG:.1f}" y="0.0" type="priority"/>' for i in range(N_SEG + 1)]
    edges = [f'  <edge id="e{i}" from="n{i}" to="n{i+1}" priority="2" '
             f'numLanes="{N_LANES}" speed="27.78"/>' for i in range(N_SEG)]
    npath, epath = work / "nodes.nod.xml", work / "edges.edg.xml"
    npath.write_text("<nodes>\n" + "\n".join(nodes) + "\n</nodes>\n", encoding="utf-8")
    epath.write_text("<edges>\n" + "\n".join(edges) + "\n</edges>\n", encoding="utf-8")
    net = work / "longline.net.xml"
    r = subprocess.run([_netconvert_binary(), "-n", str(npath), "-e", str(epath),
                        "-o", str(net), "--no-turnarounds", "true"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"netconvert failed: {r.stderr.strip()}")
    return net


def write_routes(path: Path, hw_m: float):
    lines = ['<routes>']
    vt = ('accel="2.6" decel="4.5" emergencyDecel="9.0" sigma="0.0" tau="1.0" '
          f'length="{CAR_LEN}" minGap="2.0" maxSpeed="30.0" carFollowModel="IDM"')
    lines.append(f'  <vType id="car" {vt}/>')
    lines.append(f'  <vType id="blocked" {vt}/>')
    for i in range(N_SEG):
        lines.append(f'  <route id="r{i}" edges="{" ".join(f"e{j}" for j in range(i, N_SEG))}"/>')
    vid = 0
    gpos = 0.0
    while gpos < (N_SEG - 1) * SEG:
        ei = int(gpos // SEG)
        local = gpos - ei * SEG
        if local > SEG - 20:
            ei += 1
            local = 5.0
        if ei >= N_SEG - 1:
            break
        for ln in range(N_LANES):
            lines.append(f'  <vehicle id="v{vid}" type="car" route="r{ei}" depart="0" '
                         f'departLane="{ln}" departPos="{local:.2f}" departSpeed="20.0"/>')
            vid += 1
        gpos += hw_m
    veh_per_hour = int(3600.0 * 22.0 / hw_m)
    for ln in range(N_LANES):
        lines.append(f'  <flow id="f{ln}" type="car" route="r0" begin="0" end="{OBS_S + 30:.0f}" '
                     f'departLane="{ln}" departSpeed="20.0" vehsPerHour="{veh_per_hour}" departPos="0"/>')
    lines.append(f'  <vehicle id="blocker" type="blocked" route="r0" depart="0" departLane="0" '
                 f'departPos="{BLOCK_X:.2f}" departSpeed="0.0">'
                 f'<stop lane="e0_0" endPos="{BLOCK_X:.2f}" duration="{OBS_S + 60:.1f}"/>'
                 f'</vehicle>')
    lines.append('</routes>')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_treat_script(path: Path):
    """处理臂：按 ETA 挑车，每车只换一次，与自研内核同规则。"""
    path.write_text(f'''import sys
sys.path.insert(0, r"{SRC}")
from riskprop.stage_0_5_sumo import _ensure_traci_importable, _sumo_binary
_ensure_traci_importable()
import traci

W_TAIL, T_ADV, FB_ETA, TAU, R_MSG, V_Q, TTL = {W_TAIL}, {T_ADV}, {FB_ETA}, {TAU_REACT}, {R_MSG}, {V_QUEUE}, {MSG_TTL}
WARM, OBS = {WARM_S}, {OBS_S}
BLOCK_X = {BLOCK_X}

traci.start([_sumo_binary(), "-c", sys.argv[1], "--no-warnings", "true"])
triggered = set()
n_lc = 0
n_fb = 0
while traci.simulation.getTime() < OBS:
    traci.simulationStep()
    t = traci.simulation.getTime()
    if t < WARM:
        continue
    try:
        x_src = traci.vehicle.getLanePosition("blocker")
    except Exception:
        x_src = BLOCK_X
    for vid in traci.vehicle.getIDList():
        if vid == "blocker" or vid in triggered:
            continue
        try:
            ln = traci.vehicle.getLaneIndex(vid)
            if ln != 0:                       # only_src_lane=True
                continue
            x = traci.vehicle.getLanePosition(vid)
            v = traci.vehicle.getSpeed(vid)
        except Exception:
            continue
        d_up = x_src - x
        if not (0.0 < d_up <= R_MSG):         # 接收半径
            continue
        est = x_src + W_TAIL * (t - WARM)
        D = est - x
        if D <= 0.0:
            continue
        eta = D / max(v - W_TAIL, 1e-3)
        if eta <= FB_ETA:
            a = -((v - V_Q) ** 2) / (2.0 * max(D - 5.0, 1.0))
            a = max(a, -0.5 * 3.4)
            try:
                traci.vehicle.slowDown(vid, max(0.0, v + a * 1.0), 1.0)
            except Exception:
                pass
            triggered.add(vid)
            n_fb += 1
        elif eta <= T_ADV:
            try:
                traci.vehicle.changeLane(vid, 1, 3.0)
            except Exception:
                pass
            triggered.add(vid)
            n_lc += 1
print(f"TRIGGERED lc={{n_lc}} fb={{n_fb}}")
traci.close()
''', encoding="utf-8")


def parse_fcd(path: Path):
    out = {}
    tree = ET.parse(str(path))
    for ts in tree.getroot():
        if ts.tag != "timestep":
            continue
        t = float(ts.get("time"))
        for veh in ts:
            vid = veh.get("id")
            if vid is None:
                continue
            try:
                out.setdefault(vid, []).append((
                    t, float(veh.get("x")), float(veh.get("speed")),
                    int(veh.get("lane", "0_0").split("_")[-1]),
                ))
            except (TypeError, ValueError):
                continue
    return out


def count_lane_changes(tracks):
    """统计换道次数：相邻帧 lane 变化即算一次。"""
    n = 0
    for vid, recs in tracks.items():
        prev = None
        for (t, x, v, ln) in recs:
            if prev is not None and ln != prev:
                n += 1
            prev = ln
    return n


def edi_from_tracks(tracks, anchor_x, t0=WARM_S):
    by_t = {}
    for vid, recs in tracks.items():
        if vid == "blocker":
            continue
        for (t, x, v, ln) in recs:
            if t < t0 - 1e-9:
                continue
            by_t.setdefault(t, []).append((x, v, ln))
    tot = 0.0
    for t in sorted(by_t):
        lanes = {}
        for (x, v, ln) in by_t[t]:
            lanes.setdefault(ln, []).append((x, v))
        for ln, arr in lanes.items():
            arr.sort()
            for i in range(len(arr) - 1):
                x, v = arr[i]
                d = anchor_x - x
                if not (D_LO < d <= D_HI):
                    continue
                xn, vn = arr[i + 1]
                g = (xn - x) - CAR_LEN
                dv = v - vn
                if g <= 0 or dv <= 0:
                    continue
                drac = dv * dv / (2.0 * g)
                if drac > DRAC_TH:
                    tot += min(drac - DRAC_TH, CAP) * DT
    return tot


def run_case(net: Path, work: Path, seed: int, treat: bool, hw_m: float, treat_py: Path):
    work.mkdir(parents=True, exist_ok=True)
    rou = work / "route.rou.xml"
    write_routes(rou, hw_m)
    fcd = work / "fcd.xml"
    cfg = work / "run.sumocfg"
    cfg.write_text(
        f'<configuration><input><net-file value="{net.resolve()}"/>'
        f'<route-files value="{rou.resolve()}"/></input>'
        f'<time><begin value="0"/><end value="{OBS_S}"/></time>'
        f'<step-length value="{DT}"/>'
        f'<processing><time-to-teleport value="-1"/></processing>'
        f'<random_number><seed value="{seed}"/></random_number>'
        f'<output><fcd-output value="{fcd.resolve()}"/>'
        f'<device.fcd.period value="{DT}"/></output>'
        f'<report><no-step-log value="true"/><duration-log.statistics value="false"/></report>'
        f'</configuration>\n', encoding="utf-8")

    if treat:
        r = subprocess.run([sys.executable, str(treat_py), str(cfg.resolve())],
                           capture_output=True, text=True, cwd=str(work))
    else:
        r = subprocess.run([_sumo_binary(), "-c", str(cfg.resolve()), "--no-warnings", "true",
                            "--collision.action", "warn"], capture_output=True, text=True,
                           cwd=str(work))
    if r.returncode != 0:
        raise RuntimeError(f"SUMO 失败 seed={seed} treat={treat}: {r.stderr[-600:]}")
    tracks = parse_fcd(fcd)
    return tracks, r.stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="1001-1005")
    ap.add_argument("--hw", nargs="+", type=float, default=[45.0])
    ap.add_argument("--work", default=None)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    root = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix="sumo178_"))
    root.mkdir(parents=True, exist_ok=True)
    net = build_long_network(root)
    treat_py = root / "treat_eta.py"
    write_treat_script(treat_py)
    print(f"路网 {net}；输出 {a.out}", flush=True)
    print(f"参数：w_tail={W_TAIL} t_adv={T_ADV} fb={FB_ETA} tau={TAU_REACT} R_msg={R_MSG}", flush=True)

    rows = []
    for hw in a.hw:
        print(f"\n=== hw={hw} ===", flush=True)
        for seed in seeds:
            res = {}
            for arm, treat in (("A0", False), ("V2A1", True)):
                w = root / f"{arm}_{hw}_{seed}"
                tracks, out = run_case(net, w, seed, treat, hw, treat_py)
                anc = BLOCK_X
                for (t, x, v, ln) in tracks.get("blocker", []):
                    if abs(t - WARM_S) < 0.6:
                        anc = x
                        break
                e = edi_from_tracks(tracks, anc)
                lc = count_lane_changes(tracks)
                res[arm] = dict(edi=e, lane_changes=lc, anchor=anc, n_veh=len(tracks))
                trig = ""
                if treat:
                    for line in out.splitlines():
                        if line.startswith("TRIGGERED"):
                            trig = "  " + line.strip()
                print(f"  {arm} s{seed}: EDI={e:.2f} 换道={lc}{trig}", flush=True)
            ratio = res["V2A1"]["edi"] / res["A0"]["edi"] if res["A0"]["edi"] > 1e-9 else float("nan")
            dose = (res["V2A1"]["lane_changes"] / res["A0"]["lane_changes"]
                    if res["A0"]["lane_changes"] > 0 else float("nan"))
            rows.append(dict(hw=hw, seed=seed, A0=res["A0"], V2A1=res["V2A1"],
                             ratio=ratio, dose=dose))
            print(f"  → 比值 {ratio:.4f}  剂量比 {dose:.2f}", flush=True)

    print("\n=== 汇总 ===")
    out = {"hw": {}, "rows": rows, "params": dict(w_tail=W_TAIL, t_adv=T_ADV, fb_eta=FB_ETA,
                                                  tau_react=TAU_REACT, r_msg=R_MSG, v_queue=V_QUEUE),
           "note": "按 ETA≤20s 挑车，只换被挑中的，每车一次（甲-2）"}
    for hw in a.hw:
        sub = [r for r in rows if r["hw"] == hw]
        rs = [r["ratio"] for r in sub if np.isfinite(r["ratio"])]
        ds = [r["dose"] for r in sub if np.isfinite(r["dose"])]
        if not rs:
            print(f"hw={hw}: 无有效比值")
            continue
        n_gt1 = sum(1 for x in rs if x > 1)
        med_dose = float(st.median(ds)) if ds else float("nan")
        out["hw"][str(hw)] = dict(median=float(st.median(rs)), ratios=rs, n_gt1=n_gt1,
                                  n=len(rs), dose_median=med_dose, doses=ds)
        print(f"hw={hw}: 比值中位 {st.median(rs):.4f}  >1: {n_gt1}/{len(rs)}")
        print(f"  逐种子比值 {[round(x,3) for x in rs]}")
        print(f"  剂量比中位 {med_dose:.2f}  {'✅' if 1.5 <= med_dose <= 3.0 else '❌'} (判据 [1.5,3.0])")
        print(f"  Y2 方向 {'✅' if n_gt1 >= max(4, len(rs) - 1) else '❌'}")

    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}\n工作目录（可删）: {root}")


if __name__ == "__main__":
    main()
