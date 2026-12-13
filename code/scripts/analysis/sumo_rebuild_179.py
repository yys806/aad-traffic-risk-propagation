#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.7.9 / Y4.1-D 第三轮（丁）：SUMO 场景标定（场景重建版）。

🔴 2026-12-13 重大修正（三处，均已在源码核实）：
  1. **源车不是从 t=0 就静止**。自研内核 `run_076_periodic.py:29` 是
     `V_TARGET_EVENT = 3.0`——源车**先正常行驶，到 t=20 s 骤降到 3 m/s 并保持**
     （hold=120 s）。此前我把阻塞车设成从 t=0 永久静止，车流早就适应了，
     IDM 平滑减速 → 根本没有急刹 → EDI 全 0。**这才是 A0 量级差一个量级的真因。**
  2. **分车道密度**：源道按 hw（密），旁道按 hw_side=80（疏）
     （`run_076_periodic.py:107-129`）。此前三车道都设 45。
  3. **阻塞车必须作为前车参与 DRAC 配对**（此前被整个跳过，最猛的急刹漏算）。

指标：EDI 同自研内核口径（锚点 = 源车 t=20 s 的位置，窗口 (400,1500] m，
      dt·Σ min(max(DRAC−3.4,0),5.6)，DRAC = closing²/(2·gap)）。

用法：
  python sumo_rebuild_179.py --out <json> --seeds 1001-1005
"""
from __future__ import annotations

import argparse
import json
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

DT = 1.0
DRAC_TH = 3.4
CAP = 5.6
D_LO, D_HI = 400.0, 1500.0
WARM_S = 20.0
OBS_S = 300.0
CAR_LEN = 5.0
SEG = 1000.0
N_SEG = 15
N_LANES = 3
V_EVENT = 3.0
HOLD_S = 120.0
BLOCK_START = 1800.0
HW_SIDE = 80.0

PROFILES = {
    "S0_现用":    dict(accel=2.6, decel=4.5, tau=1.0, minGap=2.0, maxSpeed=30.0),
    "S1_内核对齐": dict(accel=1.0, decel=1.5, tau=1.5, minGap=2.0, maxSpeed=32.0),
    "S2_中间档":  dict(accel=1.8, decel=3.0, tau=1.25, minGap=2.0, maxSpeed=31.0),
}
HW_SCAN = [45.0, 35.0, 28.0]
TARGET_LO, TARGET_HI = 70.0, 130.0
KERNEL_A0 = 96.35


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


def write_routes(path: Path, hw_m: float, prof: dict, hw_side: float = HW_SIDE):
    lines = ['<routes>']
    vt = (f'accel="{prof["accel"]}" decel="{prof["decel"]}" emergencyDecel="9.0" sigma="0.0" '
          f'tau="{prof["tau"]}" length="{CAR_LEN}" minGap="{prof["minGap"]}" '
          f'maxSpeed="{prof["maxSpeed"]}" carFollowModel="IDM"')
    lines.append(f'  <vType id="car" {vt}/>')
    lines.append(f'  <vType id="blocked" {vt}/>')
    for i in range(N_SEG):
        lines.append(f'  <route id="r{i}" edges="{" ".join(f"e{j}" for j in range(i, N_SEG))}"/>')
    vid = 0
    for ln in range(N_LANES):
        step = hw_m if ln == 0 else hw_side
        gpos = 0.0
        while gpos < (N_SEG - 1) * SEG:
            if ln == 0 and abs(gpos - BLOCK_START) < step * 0.5:
                gpos += step
                continue
            ei = int(gpos // SEG)
            local = gpos - ei * SEG
            if local > SEG - 20:
                ei += 1
                local = 5.0
            if ei >= N_SEG - 1:
                break
            lines.append(f'  <vehicle id="v{vid}" type="car" route="r{ei}" depart="0" '
                         f'departLane="{ln}" departPos="{local:.2f}" departSpeed="20.0"/>')
            vid += 1
            gpos += step
    for ln in range(N_LANES):
        step = hw_m if ln == 0 else hw_side
        vph = int(3600.0 * 22.0 / step)
        lines.append(f'  <flow id="f{ln}" type="car" route="r0" begin="0" end="{OBS_S + 30:.0f}" '
                     f'departLane="{ln}" departSpeed="20.0" vehsPerHour="{vph}" departPos="0"/>')
    b_ei = int(BLOCK_START // SEG)
    b_local = BLOCK_START - b_ei * SEG
    lines.append(f'  <vehicle id="blocker" type="blocked" route="r{b_ei}" depart="0" '
                 f'departLane="0" departPos="{b_local:.2f}" departSpeed="20.0"/>')
    lines.append('</routes>')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_driver(path: Path):
    path.write_text(f'''import sys
sys.path.insert(0, r"{SRC}")
from riskprop.stage_0_5_sumo import _ensure_traci_importable, _sumo_binary
_ensure_traci_importable()
import traci

MODE = sys.argv[2]
W_TAIL, T_ADV, FB_ETA, R_MSG, V_Q = -3.18, 20.0, 2.0, 1500.0, 3.0
WARM, OBS, V_EVENT, HOLD = {WARM_S}, {OBS_S}, {V_EVENT}, {HOLD_S}

traci.start([_sumo_binary(), "-c", sys.argv[1], "--no-warnings", "true",
             "--collision.action", "warn"])
triggered = set()
n_lc = n_fb = 0
anchor = None
while traci.simulation.getTime() < OBS:
    traci.simulationStep()
    t = traci.simulation.getTime()
    if WARM <= t <= WARM + HOLD:
        try:
            traci.vehicle.setSpeed("blocker", V_EVENT)
        except Exception:
            pass
    if anchor is None and abs(t - WARM) < 0.5:
        try:
            anchor = traci.vehicle.getLanePosition("blocker")
        except Exception:
            pass
    if MODE != "V2A1" or t < WARM:
        continue
    try:
        x_src = traci.vehicle.getLanePosition("blocker")
    except Exception:
        continue
    for vid in traci.vehicle.getIDList():
        if vid == "blocker" or vid in triggered:
            continue
        try:
            if traci.vehicle.getLaneIndex(vid) != 0:
                continue
            x = traci.vehicle.getLanePosition(vid)
            v = traci.vehicle.getSpeed(vid)
        except Exception:
            continue
        d_up = x_src - x
        if not (0.0 < d_up <= R_MSG):
            continue
        est = x_src + W_TAIL * (t - WARM)
        D = est - x
        if D <= 0.0:
            continue
        eta = D / max(v - W_TAIL, 1e-3)
        if eta <= FB_ETA:
            a = -((v - V_Q) ** 2) / (2.0 * max(D - 5.0, 1.0))
            a = max(a, -1.7)
            try:
                traci.vehicle.slowDown(vid, max(0.0, v + a * 1.0), 1.0)
            except Exception:
                pass
            triggered.add(vid); n_fb += 1
        elif eta <= T_ADV:
            try:
                traci.vehicle.changeLane(vid, 1, 3.0)
            except Exception:
                pass
            triggered.add(vid); n_lc += 1
print(f"ANCHOR={{anchor}} TRIGGERED lc={{n_lc}} fb={{n_fb}}")
traci.close()
''', encoding="utf-8")


def parse_fcd(path: Path):
    out = {}
    for ts in ET.parse(str(path)).getroot():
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


def edi_from_tracks(tracks, anchor_x, t0=WARM_S):
    """阻塞车必须作为前车参与配对（它自己在 d=0，天然在窗口外）。"""
    by_t = {}
    for vid, recs in tracks.items():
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


def run_case(net: Path, work: Path, seed: int, hw_m: float, prof: dict,
             driver_py: Path, mode: str = "A0", hw_side: float = HW_SIDE):
    work.mkdir(parents=True, exist_ok=True)
    rou = work / "route.rou.xml"
    write_routes(rou, hw_m, prof, hw_side)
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
    r = subprocess.run([sys.executable, str(driver_py), str(cfg.resolve()), mode],
                       capture_output=True, text=True, cwd=str(work))
    if r.returncode != 0:
        raise RuntimeError(f"driver 失败 seed={seed}: {r.stderr[-600:]}")
    tracks = parse_fcd(fcd)
    # 🔴 锚点必须用 FCD 的全局 x：getLanePosition 返回**边内**坐标（曾在 hw=28 时得到 -1073741824）
    anchor = None
    for (t, x, v, ln) in tracks.get("blocker", []):
        if abs(t - WARM_S) < 0.6:
            anchor = x
            break
    if anchor is None:
        blk = tracks.get("blocker", [])
        anchor = blk[0][1] + 400.0 if blk else BLOCK_START + 400.0
    return tracks, anchor, r.stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="1001-1005")
    ap.add_argument("--work", default=None)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    root = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix="sumo179_"))
    root.mkdir(parents=True, exist_ok=True)
    net = build_long_network(root)
    driver = root / "driver.py"
    write_driver(driver)
    print(f"路网 {net}；目标 A0 EDI ∈ [{TARGET_LO},{TARGET_HI}]（内核 {KERNEL_A0}）", flush=True)
    print("场景：源车先正常行驶，t=20 s 骤降到 3 m/s 并保持 120 s（对齐 V_TARGET_EVENT）", flush=True)

    out = {"target": [TARGET_LO, TARGET_HI], "kernel_a0": KERNEL_A0,
           "cells": {}, "rows": []}
    for name, prof in PROFILES.items():
        for hw in HW_SCAN:
            key = f"{name}_hw{hw:.0f}"
            w = root / key
            tracks, anc, log = run_case(net, w, seeds[0], hw, prof, driver, "A0")
            e = edi_from_tracks(tracks, anc if anc is not None else BLOCK_START + 400.0)
            coll = log.lower().count("collision")
            out["cells"][key] = dict(profile=name, hw=hw, edi=e, collisions=coll,
                                     anchor=anc, n_veh=len(tracks))
            out["rows"].append(dict(profile=name, hw=hw, seed=seeds[0], edi=e,
                                    collisions=coll, anchor=anc, n_veh=len(tracks)))
            mark = " ← 落区间" if TARGET_LO <= e <= TARGET_HI else ""
            print(f"  {name:12s} hw={hw:4.0f}: EDI={e:8.2f} 锚点={anc if anc else 0:.0f} "
                  f"车数={len(tracks):4d}{mark}", flush=True)

    hits = [k for k, v in out["cells"].items() if TARGET_LO <= v["edi"] <= TARGET_HI]
    print(f"\n=== 落在 [{TARGET_LO},{TARGET_HI}] 的格: {hits or '无'} ===", flush=True)
    out["confirm"] = {}
    for key in hits:
        prof = PROFILES[out["cells"][key]["profile"]]
        hw = out["cells"][key]["hw"]
        edis = []
        for seed in seeds:
            w = root / f"{key}_s{seed}"
            tracks, anc, log = run_case(net, w, seed, hw, prof, driver, "A0")
            e = edi_from_tracks(tracks, anc if anc is not None else BLOCK_START + 400.0)
            coll = log.lower().count("collision")
            edis.append(e)
            out["rows"].append(dict(profile=out["cells"][key]["profile"], hw=hw, seed=seed,
                                    edi=e, collisions=coll, anchor=anc, n_veh=len(tracks)))
            print(f"  [确认] {key} s{seed}: EDI={e:.2f}", flush=True)
        med = float(st.median(edis))
        cv = float(st.pstdev(edis) / abs(med)) if med > 1e-9 else float("nan")
        coll_sum = sum(r["collisions"] for r in out["rows"]
                       if r["profile"] == out["cells"][key]["profile"] and r["hw"] == hw)
        z1 = TARGET_LO <= med <= TARGET_HI
        z2 = coll_sum == 0
        z3 = bool(np.isfinite(cv) and cv <= 0.6)
        out["confirm"][key] = dict(median=med, edis=edis, cv=cv, collisions=int(coll_sum),
                                   z1=bool(z1), z2=bool(z2), z3=bool(z3),
                                   ok=bool(z1 and z2 and z3))
        print(f"  中位 {med:.2f} CV {cv:.2f} 碰撞 {coll_sum} → "
              f"Z1 {'✅' if z1 else '❌'} Z2 {'✅' if z2 else '❌'} Z3 {'✅' if z3 else '❌'}",
              flush=True)

    winners = [k for k, v in out["confirm"].items() if v["ok"]]
    out["winner"] = winners
    print("\n=== 判定 ===")
    if winners:
        for k in winners:
            print(f"✅ 标定成功 {k}: EDI 中位 {out['confirm'][k]['median']:.2f} "
                  f"CV {out['confirm'][k]['cv']:.2f}")
    else:
        print("❌ 标定失败：没有格同时过 Z1+Z2+Z3")
        allc = [(v["edi"], k) for k, v in out["cells"].items()]
        for e, k in sorted(allc, key=lambda z: abs(z[0] - KERNEL_A0))[:3]:
            print(f"     最接近 {k}: EDI {e:.2f}（距 {KERNEL_A0} 差 {abs(e-KERNEL_A0):.1f}）")

    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}\n工作目录（可删）: {root}")


if __name__ == "__main__":
    main()
