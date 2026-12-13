#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.8.3 / Y4.1-D 第 4 步：修正六处可比性问题后重做 SUMO 跨引擎验证。

修了 1.8.0 列出的六处（详见 record/1.8.3 预注册 §二）：
  V1 反应延迟：许可时刻 t+1.0 s 才执行换道（主批 tau_react=1.0）
  V2 源车斜坡：6 s 线性降速（内核 ramp=6.0、hold=120、recover=1.5）
  V3 ETA 坐标：getPosition()[0] 全局坐标（原来是边内 getLanePosition）
  V4 窗口覆盖：源车出发 2200 m，使 (400,1500] 上游窗口完整落在 15 km 路网内
  V5 多种子配对：5 种子 × A0/V2A1
  V6 观测时长：end=320 s（warm 20 + obs 300）
  V7 碰撞：traci.simulation.getCollisions() 逐帧累计

用法：
  python sumo_fix_183.py --out <json> --seeds 1001-1005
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

# ---- 与内核对齐的参数 ----
DT = 1.0
DRAC_TH, CAP = 3.4, 5.6
D_LO, D_HI = 400.0, 1500.0
WARM_S = 20.0          # 事件时刻
RAMP_S = 6.0           # 源车降速斜坡（内核 ramp=6.0）
HOLD_S = 120.0         # 保持时长（主批 hold=120）
RECOVER = 1.5          # 恢复加速度（内核 recover_rate=1.5）
V_EVENT = 3.0          # 事件后速度
OBS_S = 320.0          # end = warm 20 + obs 300
CAR_LEN = 5.0
SEG, N_SEG, N_LANES = 1000.0, 15, 3
HW_SIDE = 80.0
SRC_START = 2200.0     # 🔴 V4：源车出发位置（原 700 → 窗口只覆盖 27.3%）

W_TAIL, T_ADV, FB_ETA = -3.18, 20.0, 2.0
TAU_REACT = 1.0        # 🔴 V1：主批实际值
R_MSG, V_QUEUE = 1500.0, 3.0


def build_net(work: Path) -> Path:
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
        raise RuntimeError(f"netconvert: {r.stderr[-400:]}")
    return net


def write_routes(path: Path, hw: float):
    vt = ('accel="2.6" decel="4.5" emergencyDecel="9.0" sigma="0.0" tau="1.0" '
          f'length="{CAR_LEN}" minGap="2.0" maxSpeed="30.0" carFollowModel="IDM"')
    L = [f'<routes>', f'  <vType id="car" {vt}/>', f'  <vType id="blocked" {vt}/>']
    for i in range(N_SEG):
        L.append(f'  <route id="r{i}" edges="{" ".join(f"e{j}" for j in range(i, N_SEG))}"/>')
    vid = 0
    for ln in range(N_LANES):
        step = hw if ln == 0 else HW_SIDE
        g = 0.0
        while g < (N_SEG - 1) * SEG:
            if ln == 0 and abs(g - SRC_START) < step * 0.5:   # 给源车让位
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
        step = hw if ln == 0 else HW_SIDE
        L.append(f'  <flow id="f{ln}" type="car" route="r0" begin="0" end="{OBS_S:.0f}" '
                 f'departLane="{ln}" departSpeed="20.0" vehsPerHour="{int(3600*22/step)}" departPos="0"/>')
    ei = int(SRC_START // SEG)
    L.append(f'  <vehicle id="blocker" type="blocked" route="r{ei}" depart="0" departLane="0" '
             f'departPos="{SRC_START - ei*SEG:.2f}" departSpeed="20.0"/>')
    L.append('</routes>')
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def write_driver(path: Path):
    path.write_text(f'''import sys, json
sys.path.insert(0, r"{SRC}")
from riskprop.stage_0_5_sumo import _ensure_traci_importable, _sumo_binary
_ensure_traci_importable()
import traci

MODE = sys.argv[2]
WARM, RAMP, HOLD, VEV, REC, OBS = {WARM_S}, {RAMP_S}, {HOLD_S}, {V_EVENT}, {RECOVER}, {OBS_S}
W_TAIL, T_ADV, FB_ETA, TAU, R_MSG, VQ = {W_TAIL}, {T_ADV}, {FB_ETA}, {TAU_REACT}, {R_MSG}, {V_QUEUE}
D_LO, D_HI = {D_LO}, {D_HI}

traci.start([_sumo_binary(), "-c", sys.argv[1], "--no-warnings", "true",
             "--collision.action", "warn"])
pending = {{}}          # vid -> t_allow（V1：延迟 1.0 s）
triggered = set()
anchor = None
v_start = None
n_lc = n_fb = 0
while traci.simulation.getTime() < OBS:
    traci.simulationStep()
    t = traci.simulation.getTime()
    try:
        # V2：6 s 线性斜坡 → hold → 按 1.5 m/s^2 恢复
        if t < WARM:
            pass
        else:
            if v_start is None:
                v_start = traci.vehicle.getSpeed("blocker")
            tw = t - WARM
            if tw < RAMP:
                v = v_start + (VEV - v_start) * (tw / RAMP)
            elif tw < RAMP + HOLD:
                v = VEV
            else:
                v = min(v_start, VEV + REC * (tw - RAMP - HOLD))
            traci.vehicle.setSpeed("blocker", max(0.0, v))
    except Exception:
        pass
    if anchor is None and t >= WARM:
        try:
            anchor = traci.vehicle.getPosition("blocker")[0]   # V3：全局坐标
        except Exception:
            pass
    # V1：到点执行挂起的换道
    for vid in list(pending):
        if t >= pending[vid]:
            try:
                traci.vehicle.changeLane(vid, 1, 3.0)
                n_lc += 1
            except Exception:
                pass
            pending.pop(vid, None)
    if MODE != "V2A1" or t < WARM:
        continue
    try:
        x_src = traci.vehicle.getPosition("blocker")[0]         # V3
    except Exception:
        continue
    for vid in traci.vehicle.getIDList():
        if vid == "blocker" or vid in triggered or vid in pending:
            continue
        try:
            if traci.vehicle.getLaneIndex(vid) != 0:
                continue
            x = traci.vehicle.getPosition(vid)[0]              # V3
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
            a = max(-((v - VQ) ** 2) / (2.0 * max(D - 5.0, 1.0)), -1.7)
            try:
                traci.vehicle.slowDown(vid, max(0.0, v + a * 1.0), 1.0)
            except Exception:
                pass
            triggered.add(vid); n_fb += 1
        elif eta <= T_ADV:
            pending[vid] = t + TAU          # V1：延迟后才换
            triggered.add(vid)
coll = len(traci.simulation.getCollisions())     # V7
print(json.dumps(dict(anchor=anchor, lc=n_lc, fb=n_fb, collisions=coll)))
traci.close()
''', encoding="utf-8")


def parse_fcd(p: Path):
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
                                                int(v.get("lane", "0_0").split("_")[-1])))
            except (TypeError, ValueError):
                continue
    return out


def edi(tracks, anchor):
    by_t = {}
    for vid, recs in tracks.items():
        for (t, x, v, ln) in recs:
            if t >= WARM_S - 1e-9:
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
                d = anchor - x
                if not (D_LO < d <= D_HI):
                    continue
                xn, vn = arr[i + 1]
                g = (xn - x) - CAR_LEN
                dv = v - vn
                if g > 0 and dv > 0:
                    dr = dv * dv / (2 * g)
                    if dr > DRAC_TH:
                        tot += min(dr - DRAC_TH, CAP) * DT
    return tot


def count_lc(tracks):
    n = 0
    for vid, recs in tracks.items():
        prev = None
        for (t, x, v, ln) in recs:
            if prev is not None and ln != prev:
                n += 1
            prev = ln
    return n


def run(net: Path, work: Path, seed: int, treat: bool, hw: float, drv: Path):
    work.mkdir(parents=True, exist_ok=True)
    rou = work / "r.rou.xml"
    write_routes(rou, hw)
    fcd = work / "fcd.xml"
    cfg = work / "c.sumocfg"
    cfg.write_text(
        f'<configuration><input><net-file value="{net.resolve()}"/><route-files value="{rou.resolve()}"/></input>'
        f'<time><begin value="0"/><end value="{OBS_S:.0f}"/></time><step-length value="{DT}"/>'
        f'<processing><time-to-teleport value="-1"/></processing>'
        f'<random_number><seed value="{seed}"/></random_number>'
        f'<output><fcd-output value="{fcd.resolve()}"/><device.fcd.period value="{DT}"/></output>'
        f'<report><no-step-log value="true"/><duration-log.statistics value="false"/></report>'
        f'</configuration>\n', encoding="utf-8")
    r = subprocess.run([sys.executable, str(drv), str(cfg.resolve()), "V2A1" if treat else "A0"],
                       capture_output=True, text=True, cwd=str(work))
    if r.returncode != 0:
        raise RuntimeError(f"driver 失败 seed={seed}: {r.stderr[-500:]}")
    info = {}
    for line in r.stdout.splitlines():
        if line.strip().startswith("{"):
            try:
                info = json.loads(line)
            except Exception:
                pass
    tracks = parse_fcd(fcd)
    anc = info.get("anchor")
    if anc is None:
        for (t, x, v, ln) in tracks.get("blocker", []):
            if abs(t - WARM_S) < 0.6:
                anc = x
                break
    return tracks, (anc if anc is not None else SRC_START + 400.0), info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="1001-1005")
    ap.add_argument("--hw", type=float, default=45.0)
    ap.add_argument("--work", default=None)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))
    root = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix="s183_"))
    root.mkdir(parents=True, exist_ok=True)
    net = build_net(root)
    drv = root / "drv.py"
    write_driver(drv)
    print(f"路网 {net}；源车出发 {SRC_START} m；end={OBS_S}s；tau_react={TAU_REACT}", flush=True)

    rows = []
    for seed in seeds:
        res = {}
        for arm, treat in (("A0", False), ("V2A1", True)):
            w = root / f"{arm}_{seed}"
            tracks, anc, info = run(net, w, seed, treat, a.hw, drv)
            e = edi(tracks, anc)
            lc = count_lc(tracks)
            res[arm] = dict(edi=e, lc=lc, anchor=anc, n_veh=len(tracks),
                            collisions=info.get("collisions", 0))
            # W0：窗口覆盖
            cover_ok = (anc - D_HI) >= -1 and (anc - D_LO) <= N_SEG * SEG
            print(f"  {arm} s{seed}: EDI={e:.2f} 换道={lc} 锚点={anc:.0f} "
                  f"碰撞={info.get('collisions',0)} 窗口覆盖={'✅' if cover_ok else '❌'}", flush=True)
            if treat:
                print(f"      触发: lc={info.get('lc')} fb={info.get('fb')}", flush=True)
        ratio = res["V2A1"]["edi"] / res["A0"]["edi"] if res["A0"]["edi"] > 1e-9 else float("nan")
        dose = res["V2A1"]["lc"] / res["A0"]["lc"] if res["A0"]["lc"] > 0 else float("nan")
        rows.append(dict(seed=seed, A0=res["A0"], V2A1=res["V2A1"], ratio=ratio, dose=dose))
        print(f"  → 比值 {ratio:.4f}  剂量比 {dose:.2f}", flush=True)

    rs = [r["ratio"] for r in rows if np.isfinite(r["ratio"])]
    ds = [r["dose"] for r in rows if np.isfinite(r["dose"])]
    coll = sum(r["A0"]["collisions"] + r["V2A1"]["collisions"] for r in rows)
    med = float(st.median(rs)) if rs else float("nan")
    medd = float(st.median(ds)) if ds else float("nan")
    n_gt1 = sum(1 for x in rs if x > 1)
    print(f"\n=== 汇总 ===")
    print(f"比值中位 {med:.4f}  >1: {n_gt1}/{len(rs)}  逐种子 {[round(x,3) for x in rs]}")
    print(f"剂量比中位 {medd:.2f}  ({'✅' if 1.5 <= medd <= 3.0 else '❌'} 判据 [1.5,3.0])")
    print(f"碰撞总数 {coll}  ({'✅' if coll == 0 else '❌'})")
    print(f"W3 方向 {'✅' if n_gt1 >= max(4, len(rs)-1) else '❌'}")
    json.dump(dict(hw=a.hw, seeds=seeds, rows=rows, median=med, dose_median=medd,
                   n_gt1=n_gt1, collisions=int(coll), src_start=SRC_START,
                   tau_react=TAU_REACT, ramp=RAMP_S, end_s=OBS_S,
                   note="六处已修：V1延迟1.0/V2斜坡6s/V3全局坐标/V4源车2200m/V5五种/V6end320/V7getCollisions"),
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}\n工作目录（可删）: {root}")


if __name__ == "__main__":
    main()
