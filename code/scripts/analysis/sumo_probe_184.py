#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.8.4b / Y4.1-F 快速探针：关自主换道 + 扫 SUMO 原生 IDM 参数，看能否出超阈 DRAC。

背景：1.8.3 实测 A0 换道 1317 次（主批 56），把车流搅散；且 IDM 最大 DRAC 只 1.71。
本探针只做两件事（不做逐帧接管，避免 traci 通信过载）：
  1. setLaneChangeMode 关掉所有自主换道（只保留 traci 指令）
  2. 扫 tau / minGap / decel，看最大 DRAC 能否 > 3.4

用法：python sumo_probe_184.py --seeds 1001
"""
from __future__ import annotations

import argparse
import json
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

DRAC_TH, CAP = 3.4, 5.6
D_LO, D_HI = 400.0, 1500.0
WARM_S, RAMP_S, HOLD_S, RECOVER, V_EVENT = 20.0, 6.0, 120.0, 1.5, 3.0
OBS_S, DT = 320.0, 1.0
SEG, N_SEG, N_LANES, HW_SIDE, HW = 1000.0, 15, 3, 80.0, 45.0
SRC_START, LEN = 2200.0, 5.0
LCM = 0b000000000101

PROFILES = {
    "P0_tau1.0_gap2":  dict(tau=1.0, minGap=2.0, accel=2.6, decel=4.5),
    "P1_tau0.5_gap2":  dict(tau=0.5, minGap=2.0, accel=2.6, decel=4.5),
    "P2_tau0.3_gap2":  dict(tau=0.3, minGap=2.0, accel=2.6, decel=4.5),
    "P3_tau0.5_gap1":  dict(tau=0.5, minGap=1.0, accel=3.0, decel=6.0),
    "P4_krauss_tau0.5": dict(tau=0.5, minGap=2.0, accel=2.6, decel=4.5, model="Krauss"),
}


def build_net(work):
    work.mkdir(parents=True, exist_ok=True)
    nodes = [f'  <node id="n{i}" x="{i*SEG:.1f}" y="0.0" type="priority"/>' for i in range(N_SEG + 1)]
    edges = [f'  <edge id="e{i}" from="n{i}" to="n{i+1}" priority="2" numLanes="{N_LANES}" speed="27.78"/>'
             for i in range(N_SEG)]
    n, e = work / "n.nod.xml", work / "e.edg.xml"
    n.write_text("<nodes>\n" + "\n".join(nodes) + "\n</nodes>\n", encoding="utf-8")
    e.write_text("<edges>\n" + "\n".join(edges) + "\n</edges>\n", encoding="utf-8")
    net = work / "line.net.xml"
    r = subprocess.run([_netconvert_binary(), "-n", str(n), "-e", str(e), "-o", str(net),
                        "--no-turnarounds", "true"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-400:])
    return net


def write_routes(path, prof):
    model = prof.get("model", "IDM")
    vt = (f'accel="{prof["accel"]}" decel="{prof["decel"]}" emergencyDecel="9.0" sigma="0.0" '
          f'tau="{prof["tau"]}" length="{LEN}" minGap="{prof["minGap"]}" maxSpeed="32.0" '
          f'carFollowModel="{model}"')
    L = ['<routes>', f'  <vType id="car" {vt}/>', f'  <vType id="blocked" {vt}/>']
    for i in range(N_SEG):
        L.append(f'  <route id="r{i}" edges="{" ".join(f"e{j}" for j in range(i, N_SEG))}"/>')
    vid = 0
    for ln in range(N_LANES):
        step = HW if ln == 0 else HW_SIDE
        g = 0.0
        while g < (N_SEG - 1) * SEG:
            if ln == 0 and abs(g - SRC_START) < step * 0.5:
                g += step
                continue
            ei, loc = int(g // SEG), g - int(g // SEG) * SEG
            if loc > SEG - 20:
                ei += 1
                loc = 5.0
            if ei >= N_SEG - 1:
                break
            L.append(f'  <vehicle id="v{vid}" type="car" route="r{ei}" depart="0" '
                     f'departLane="{ln}" departPos="{loc:.2f}" departSpeed="20.0"/>')
            vid += 1
            g += step
    for ln in range(N_LANES):
        step = HW if ln == 0 else HW_SIDE
        L.append(f'  <flow id="f{ln}" type="car" route="r0" begin="0" end="{OBS_S:.0f}" '
                 f'departLane="{ln}" departSpeed="20.0" vehsPerHour="{int(3600*22/step)}" departPos="0"/>')
    ei = int(SRC_START // SEG)
    L.append(f'  <vehicle id="blocker" type="blocked" route="r{ei}" depart="0" departLane="0" '
             f'departPos="{SRC_START - ei*SEG:.2f}" departSpeed="20.0"/>')
    L.append('</routes>')
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def write_driver(path):
    path.write_text(f'''import sys, json
sys.path.insert(0, r"{SRC}")
from riskprop.stage_0_5_sumo import _ensure_traci_importable, _sumo_binary
_ensure_traci_importable()
import traci
WARM, RAMP, HOLD, VEV, REC, OBS = {WARM_S}, {RAMP_S}, {HOLD_S}, {V_EVENT}, {RECOVER}, {OBS_S}
LCM = {LCM}
traci.start([_sumo_binary(), "-c", sys.argv[1], "--no-warnings", "true", "--collision.action", "warn"])
anchor = None; v_start = None; nlc = 0
prev_lane = {{}}
while traci.simulation.getTime() < OBS:
    traci.simulationStep()
    t = traci.simulation.getTime()
    try:
        if t >= WARM:
            if v_start is None: v_start = traci.vehicle.getSpeed("blocker")
            tw = t - WARM
            if tw < RAMP: vv = v_start + (VEV - v_start) * (tw / RAMP)
            elif tw < RAMP + HOLD: vv = VEV
            else: vv = min(v_start, VEV + REC * (tw - RAMP - HOLD))
            traci.vehicle.setSpeed("blocker", max(0.0, vv))
    except Exception: pass
    if anchor is None and t >= WARM:
        try: anchor = traci.vehicle.getPosition("blocker")[0]
        except Exception: pass
    for vid in traci.vehicle.getIDList():
        try:
            # 🔴 blocker 也必须锁车道，否则它 4 秒内自己换到 2 号道（实测 e2_0→e2_2）
            traci.vehicle.setLaneChangeMode(vid, LCM)
            if vid == "blocker": continue
            ln = traci.vehicle.getLaneIndex(vid)   # 只比车道序号，跨路段不算换道
            if vid in prev_lane and prev_lane[vid] != ln: nlc += 1
            prev_lane[vid] = ln
        except Exception: pass
print(json.dumps(dict(anchor=anchor, lc=nlc, collisions=len(traci.simulation.getCollisions()))))
traci.close()
''', encoding="utf-8")


def parse_fcd(p):
    out = {}
    for ts in ET.parse(str(p)).getroot():
        if ts.tag != "timestep":
            continue
        t = float(ts.get("time"))
        for v in ts:
            vid = v.get("id")
            if vid is None:
                continue
            try:
                out.setdefault(vid, []).append((t, float(v.get("x")), float(v.get("speed")),
                                                v.get("lane", "0_0")))
            except (TypeError, ValueError):
                continue
    return out


def edi_max(tracks, anchor):
    by_t = {}
    for vid, recs in tracks.items():
        for (t, x, v, lane) in recs:
            if t >= WARM_S - 1e-9:
                by_t.setdefault(t, []).append((x, v, lane.split("_")[1]))
    tot, mx, where = 0.0, 0.0, None
    for t in sorted(by_t):
        lanes = {}
        for (x, v, li) in by_t[t]:
            lanes.setdefault(li, []).append((x, v))
        for li, arr in lanes.items():
            arr.sort()
            for i in range(len(arr) - 1):
                x, v = arr[i]
                d = anchor - x
                if not (D_LO < d <= D_HI):
                    continue
                xn, vn = arr[i + 1]
                g = (xn - x) - LEN
                dv = v - vn
                if g > 0 and dv > 0:
                    dr = dv * dv / (2 * g)
                    if dr > mx:
                        mx, where = dr, (round(d, 0), round(g, 1), round(dv, 1), round(t, 0))
                    if dr > DRAC_TH:
                        tot += min(dr - DRAC_TH, CAP) * DT
    return tot, mx, where


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="1001")
    ap.add_argument("--work", default=None)
    a = ap.parse_args()
    seeds = [int(x) for x in a.seeds.split(",") if x.strip()] if "-" not in a.seeds else list(
        range(int(a.seeds.split("-")[0]), int(a.seeds.split("-")[1]) + 1))
    root = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix="p184_"))
    root.mkdir(parents=True, exist_ok=True)
    net = build_net(root)
    drv = root / "drv.py"
    write_driver(drv)
    out = {}
    for name, prof in PROFILES.items():
        for seed in seeds[:1]:
            w = root / f"{name}_{seed}"
            w.mkdir(parents=True, exist_ok=True)
            rou = w / "r.rou.xml"
            write_routes(rou, prof)
            fcd = w / "fcd.xml"
            cfg = w / "c.sumocfg"
            cfg.write_text(
                f'<configuration><input><net-file value="{net.resolve()}"/><route-files value="{rou.resolve()}"/></input>'
                f'<time><begin value="0"/><end value="{OBS_S:.0f}"/></time><step-length value="{DT}"/>'
                f'<processing><time-to-teleport value="-1"/></processing>'
                f'<random_number><seed value="{seed}"/></random_number>'
                f'<output><fcd-output value="{fcd.resolve()}"/><device.fcd.period value="{DT}"/></output>'
                f'<report><no-step-log value="true"/><duration-log.statistics value="false"/></report>'
                f'</configuration>\n', encoding="utf-8")
            r = subprocess.run([sys.executable, str(drv), str(cfg.resolve())],
                               capture_output=True, text=True, cwd=str(w))
            if r.returncode != 0:
                print(f"  {name}: FAILED {r.stderr[-200:]}", flush=True)
                continue
            info = {}
            for line in r.stdout.splitlines():
                if line.strip().startswith("{"):
                    try: info = json.loads(line)
                    except Exception: pass
            tracks = parse_fcd(fcd)
            anc = info.get("anchor") or (SRC_START + 400.0)
            e, mx, where = edi_max(tracks, anc)
            out[name] = dict(edi=e, max_drac=mx, where=where, lc=info.get("lc"),
                             collisions=info.get("collisions"), n_veh=len(tracks))
            mark = " ← 出超阈！" if mx > DRAC_TH else ""
            print(f"  {name:20s}: EDI={e:8.2f} 最大DRAC={mx:7.2f} 换道={info.get('lc'):5d} "
                  f"碰撞={info.get('collisions')}{mark}", flush=True)
    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    hits = [k for k, v in out.items() if v["max_drac"] > DRAC_TH]
    print(f"\n能出超阈({DRAC_TH})的档: {hits or '无'}")
    print(f"写出 {a.out}\n工作目录: {root}")


if __name__ == "__main__":
    main()
