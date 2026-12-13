#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.7.7 / Y4.1-D：SUMO 跨引擎方向速测（快版，零 traci 逐车查询）。

为什么重写：旧版每帧对每辆车调 4 次 traci（≈1000 车 × 300 帧 = 30 万次 IPC），
单次跑 6 分钟。本版改成 **SUMO 自己写 FCD 轨迹文件，Python 只解析一次**，
预计快 1–2 个数量级，且 CPU 占用低得多。

设计（预注册见 record/1.7.7）：
  路网  15 km 三车道长直道（自建，保证 300 s 内不空）
  阻塞  0 号道 x=700 m 一辆车永久停住
  两臂  A0  = 不发消息（LC2013 自主换道）
        V2A1 = 阻塞车上游车辆经 TraCI 强制换到旁道（降级复现，见预注册 §3.2）
  指标  EDI 同自研内核口径：锚点 t=20 s，窗口 (400,1500] m，dt·Σ min(max(DRAC−3.4,0),5.6)
  DRAC  closing²/(2·gap)

⚠️ 降级复现：SUMO 无「消息」概念，只能强制换道，丢掉「谁在何时换」的判定
   （1.6.9 已证「时机闸」是决定性的）。方向成立可加分；不成立不能直接判自研内核错。

用法：
  python sumo_probe_177_fast.py --out <json> --seeds 1001-1005 --hw 45 60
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

DT = 1.0            # SUMO 默认步长 = 1 s
DRAC_TH = 3.4
CAP = 5.6
D_LO, D_HI = 400.0, 1500.0
WARM_S = 20.0
OBS_S = 300.0
CAR_LEN = 5.0
BLOCK_X = 700.0
SEG = 1000.0
N_SEG = 15
N_LANES = 3
TREAT_END = WARM_S + 60.0   # 处理臂换道窗口（与旧版一致）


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
    """处理臂的 traci 脚本：只在换道窗口内工作，其余时间空转，开销极小。"""
    path.write_text(f'''import sys, os
sys.path.insert(0, r"{SRC}")
from riskprop.stage_0_5_sumo import _ensure_traci_importable, _sumo_binary
_ensure_traci_importable()
import traci
cfg = sys.argv[1]
traci.start([_sumo_binary(), "-c", cfg, "--no-warnings", "true"])
n = 0
while traci.simulation.getTime() < {OBS_S}:
    traci.simulationStep()
    t = traci.simulation.getTime()
    if {WARM_S} <= t <= {TREAT_END}:
        for vid in traci.vehicle.getIDList():
            if vid == "blocker":
                continue
            try:
                x = traci.vehicle.getLanePosition(vid)
                ln = traci.vehicle.getLaneIndex(vid)
            except Exception:
                continue
            d = {BLOCK_X} - x
            if 400.0 < d <= 1500.0 and ln == 0:
                try:
                    traci.vehicle.changeLane(vid, 1, 3.0)
                except Exception:
                    pass
traci.close()
''', encoding="utf-8")


def parse_fcd(path: Path):
    """解析 FCD：返回 {vid: [(t, x, v, lane), ...]}。

    🔴 用完整解析而非 iterparse：iterparse 的 el.clear() 会让子元素属性变成 None，
    曾导致 V2A1 的 EDI 全算成 0（2026-12-13 踩坑）。
    """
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


def edi_from_tracks(tracks, anchor_x, t0=WARM_S):
    """按自研内核口径算 EDI：只看窗内、净距>0、closing>0 的车-帧。"""
    # 按时间组织：t -> [(vid, x, v, lane)]
    by_t = {}
    for vid, recs in tracks.items():
        if vid == "blocker":
            continue
        for (t, x, v, ln) in recs:
            if t < t0 - 1e-9:
                continue
            by_t.setdefault(t, []).append((x, v, ln, vid))
    tot = 0.0
    for t in sorted(by_t):
        rows = by_t[t]
        # 按车道分组，排序后取前车
        lanes = {}
        for (x, v, ln, vid) in rows:
            lanes.setdefault(ln, []).append((x, v, vid))
        for ln, arr in lanes.items():
            arr.sort()
            for i in range(len(arr) - 1):
                x, v, vid = arr[i]
                d = anchor_x - x
                if not (D_LO < d <= D_HI):
                    continue
                xn, vn, _ = arr[i + 1]
                g = (xn - x) - CAR_LEN
                dv = v - vn
                if g <= 0 or dv <= 0:
                    continue
                drac = dv * dv / (2.0 * g)
                if drac > DRAC_TH:
                    tot += min(drac - DRAC_TH, CAP) * DT
    return tot


def run_case(net: Path, work: Path, seed: int, treat: bool, hw_m: float,
             treat_py: Path | None):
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
        raise RuntimeError(f"SUMO 失败 seed={seed} treat={treat}: {r.stderr[-800:]}")
    return parse_fcd(fcd), r.stdout + r.stderr


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="1001-1005")
    ap.add_argument("--hw", nargs="+", type=float, default=[45.0, 60.0])
    ap.add_argument("--work", default=None)
    ap.add_argument("--jobs", type=int, default=2)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    root = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix="sumo177f_"))
    root.mkdir(parents=True, exist_ok=True)
    net = build_long_network(root)
    treat_py = root / "treat.py"
    write_treat_script(treat_py)
    print(f"路网 {net}（15 km × 3 车道）；输出 {a.out}", flush=True)

    rows = []
    for hw in a.hw:
        print(f"\n=== hw={hw} ===", flush=True)
        for seed in seeds:
            res = {}
            for arm, treat in (("A0", False), ("V2A1", True)):
                w = root / f"{arm}_{hw}_{seed}"
                tracks, log = run_case(net, w, seed, treat, hw, treat_py)
                # 锚点 = 阻塞车 t=20 的位置
                anc = BLOCK_X
                for (t, x, v, ln) in tracks.get("blocker", []):
                    if abs(t - WARM_S) < 0.6:
                        anc = x
                        break
                e = edi_from_tracks(tracks, anc)
                coll = log.count("collision") if "collision" in log.lower() else 0
                res[arm] = dict(edi=e, coll=coll, anchor=anc, n_veh=len(tracks))
                print(f"  {arm} s{seed}: EDI={e:.2f} 车数={len(tracks)} 锚点={anc:.1f}", flush=True)
            ratio = res["V2A1"]["edi"] / res["A0"]["edi"] if res["A0"]["edi"] > 1e-9 else float("nan")
            rows.append(dict(hw=hw, seed=seed, A0=res["A0"], V2A1=res["V2A1"], ratio=ratio))
            print(f"  → 比值 {ratio:.4f}", flush=True)

    print("\n=== 汇总 ===")
    out = {"hw": {}, "rows": rows, "note": "SUMO 降级复现（无消息语义，强制换道）"}
    for hw in a.hw:
        sub = [r for r in rows if r["hw"] == hw]
        rs = [r["ratio"] for r in sub if np.isfinite(r["ratio"])]
        coll = sum(r["A0"]["coll"] + r["V2A1"]["coll"] for r in sub)
        if not rs:
            print(f"hw={hw}: 无有效比值")
            continue
        n_gt1 = sum(1 for x in rs if x > 1)
        out["hw"][str(hw)] = dict(median=float(st.median(rs)), ratios=rs,
                                  n_gt1=n_gt1, n=len(rs), collisions=int(coll))
        print(f"hw={hw}: 中位 {st.median(rs):.4f}  >1: {n_gt1}/{len(rs)}  碰撞 {coll}")
        print(f"  逐种子 {[round(x,3) for x in rs]}")
        print(f"  X1 {'✅' if n_gt1 >= max(4, len(rs)-1) else '❌'}   X3 {'✅' if coll == 0 else '❌'}")

    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}\n工作目录（可删）: {root}")


if __name__ == "__main__":
    main()
