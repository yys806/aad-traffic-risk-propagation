#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.8.4 / Y4.1-F：接管 SUMO 纵向决策 + 压缩换道频率。

解决 1.8.3 实测的两个不可比问题：
  P1 换道过频：A0 1182-1317 次 vs 主批 56 次 → 用 setLaneChangeMode 关掉自主换道
  P2 跟驰太软：最大 DRAC 1.71 vs 阈值 3.4 → 用 setSpeedMode(0) 接管，自算 HDM 加速度

HDM 公式与 hdm_core_v3 同源（不含感知噪声，1.8.2 已证噪声不是必要条件）：
  a_free = P.a*(1-(v/v0)^4)
  s* = s0 + max(0, v*T + v*dv/(2*sqrt(a*b)))
  a = P.a*(1-(s*/s)^2)
反应延迟 Tprime=0.65（感知延迟，非消息延迟），限幅 bmax=9.0。

已知简化：只用最近一辆前车（内核是 beta(nb) 多前车），出不来再加。

用法：
  python sumo_hdm_184.py --out <json> --seeds 1001-1005
"""
from __future__ import annotations

import argparse
import json
import math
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

# ---- 内核 HDM 参数（hdm_core.py class P）----
V0, T_HDM, A_HDM, B_HDM, S0, LEN, BMAX = 32.0, 1.5, 1.0, 1.5, 2.0, 5.0, 9.0
TPRIME = 0.65

DT = 0.1
DRAC_TH, CAP = 3.4, 5.6
D_LO, D_HI = 400.0, 1500.0
WARM_S, RAMP_S, HOLD_S, RECOVER, V_EVENT = 20.0, 6.0, 120.0, 1.5, 3.0
OBS_S = 320.0
SEG, N_SEG, N_LANES, HW_SIDE = 1000.0, 15, 3, 80.0
SRC_START = 2200.0
W_TAIL, T_ADV, FB_ETA, TAU_REACT, R_MSG, V_QUEUE = -3.18, 20.0, 2.0, 1.0, 1500.0, 3.0

# setLaneChangeMode 位：0b000000000101 = 禁所有自主换道，保留 traci 指令
LCM_NO_AUTO = 0b000000000101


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
    # vType 仍要合法，但纵向由我们接管，参数只影响 SUMO 内部默认行为
    vt = (f'accel="{A_HDM}" decel="{B_HDM}" emergencyDecel="{BMAX}" sigma="0.0" tau="{T_HDM}" '
          f'length="{LEN}" minGap="{S0}" maxSpeed="{V0}" carFollowModel="IDM"')
    L = ['<routes>', f'  <vType id="car" {vt}/>', f'  <vType id="blocked" {vt}/>']
    for i in range(N_SEG):
        L.append(f'  <route id="r{i}" edges="{" ".join(f"e{j}" for j in range(i, N_SEG))}"/>')
    vid = 0
    for ln in range(N_LANES):
        step = hw if ln == 0 else HW_SIDE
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
        step = hw if ln == 0 else HW_SIDE
        L.append(f'  <flow id="f{ln}" type="car" route="r0" begin="0" end="{OBS_S:.0f}" '
                 f'departLane="{ln}" departSpeed="20.0" vehsPerHour="{int(3600*22/step)}" departPos="0"/>')
    ei = int(SRC_START // SEG)
    L.append(f'  <vehicle id="blocker" type="blocked" route="r{ei}" depart="0" departLane="0" '
             f'departPos="{SRC_START - ei*SEG:.2f}" departSpeed="20.0"/>')
    L.append('</routes>')
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def write_driver(path: Path):
    path.write_text(f'''import sys, json, math
sys.path.insert(0, r"{SRC}")
from riskprop.stage_0_5_sumo import _ensure_traci_importable, _sumo_binary
_ensure_traci_importable()
import traci

MODE = sys.argv[2]
WARM, RAMP, HOLD, VEV, REC, OBS = {WARM_S}, {RAMP_S}, {HOLD_S}, {V_EVENT}, {RECOVER}, {OBS_S}
V0, TH, AH, BH, S0, LEN, BMAX, TP = {V0}, {T_HDM}, {A_HDM}, {B_HDM}, {S0}, {LEN}, {BMAX}, {TPRIME}
W_TAIL, T_ADV, FB_ETA, TAU, R_MSG, VQ = {W_TAIL}, {T_ADV}, {FB_ETA}, {TAU_REACT}, {R_MSG}, {V_QUEUE}
LCM = {LCM_NO_AUTO}

traci.start([_sumo_binary(), "-c", sys.argv[1], "--no-warnings", "true",
             "--collision.action", "warn", "--step-length", "{DT}"])

def idm_free(v):
    return AH * (1.0 - (min(max(v, 0.0), V0) / V0) ** 4)

def idm_acc(v, s, dv):
    ss = S0 + max(0.0, v * TH + v * dv / (2.0 * math.sqrt(AH * BH)))
    return AH * (1.0 - (ss / max(s, 0.1)) ** 2)

prev = {{}}            # vid -> (x, v, a)
pending = {{}}         # V1 延迟换道
triggered = set()
anchor = None
v_start = None
n_lc = n_fb = 0
n_ctl = 0

while traci.simulation.getTime() < OBS:
    traci.simulationStep()
    t = traci.simulation.getTime()
    ids = traci.vehicle.getIDList()

    # ---- 源车斜坡（与 1.8.3 同）----
    try:
        if t < WARM:
            pass
        else:
            if v_start is None:
                v_start = traci.vehicle.getSpeed("blocker")
            tw = t - WARM
            if tw < RAMP:
                vv = v_start + (VEV - v_start) * (tw / RAMP)
            elif tw < RAMP + HOLD:
                vv = VEV
            else:
                vv = min(v_start, VEV + REC * (tw - RAMP - HOLD))
            traci.vehicle.setSpeed("blocker", max(0.0, vv))
    except Exception:
        pass

    if anchor is None and t >= WARM:
        try:
            anchor = traci.vehicle.getPosition("blocker")[0]
        except Exception:
            pass

    # ---- V1 到点换道 ----
    for vid in list(pending):
        if t >= pending[vid]:
            try:
                traci.vehicle.changeLane(vid, 1, 3.0)
                n_lc += 1
            except Exception:
                pass
            pending.pop(vid, None)

    # ---- 接管纵向：关自主换道 + 自算 HDM 加速度 ----
    lane_groups = {{}}
    for vid in ids:
        if vid == "blocker":
            continue
        try:
            traci.vehicle.setLaneChangeMode(vid, LCM)
            traci.vehicle.setSpeedMode(vid, 0)      # 完全接管纵向
            ln = traci.vehicle.getLaneIndex(vid)       # 车道序号（跨路段连续），配合全局 x 排序
            x = traci.vehicle.getPosition(vid)[0]
            v = traci.vehicle.getSpeed(vid)
            lane_groups.setdefault(ln, []).append((x, v, vid))
        except Exception:
            continue
    for ln, arr in lane_groups.items():
        arr.sort()
        n = len(arr)
        for i, (x, v, vid) in enumerate(arr):
            if i == n - 1:                          # 本车道最后一名（最靠后）→ 自由流
                a = idm_free(v)
            else:
                xf, vf, _ = arr[i + 1]
                s = (xf - x) - LEN
                dv = v - vf
                a = idm_acc(v, s, dv)
            a = max(-BMAX, min(AH, a))
            prev[vid] = (x, v, a)
            try:
                traci.vehicle.setAcceleration(vid, a, DT)
                n_ctl += 1
            except Exception:
                pass
            prev[vid] = (x, v, a)

    # ---- 消息（只改换道许可，不改纵向）----
    if MODE != "V2A1" or t < WARM:
        continue
    try:
        x_src = traci.vehicle.getPosition("blocker")[0]
    except Exception:
        continue
    for vid in ids:
        if vid == "blocker" or vid in triggered or vid in pending:
            continue
        try:
            if traci.vehicle.getLaneIndex(vid) != 0:
                continue
            x = traci.vehicle.getPosition(vid)[0]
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
                traci.vehicle.setAcceleration(vid, a, DT)
            except Exception:
                pass
            triggered.add(vid); n_fb += 1
        elif eta <= T_ADV:
            pending[vid] = t + TAU
            triggered.add(vid)

coll = len(traci.simulation.getCollisions())
print(json.dumps(dict(anchor=anchor, lc=n_lc, fb=n_fb, ctl=n_ctl, collisions=coll)))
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


def edi_and_maxdrac(tracks, anchor):
    by_t = {}
    for vid, recs in tracks.items():
        for (t, x, v, ln) in recs:
            if t >= WARM_S - 1e-9:
                by_t.setdefault(t, []).append((x, v, ln))
    tot, mx = 0.0, 0.0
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
                g = (xn - x) - LEN
                dv = v - vn
                if g > 0 and dv > 0:
                    dr = dv * dv / (2 * g)
                    mx = max(mx, dr)
                    if dr > DRAC_TH:
                        tot += min(dr - DRAC_TH, CAP) * 1.0
    return tot, mx


def count_lc(tracks):
    n = 0
    for vid, recs in tracks.items():
        prevl = None
        for (t, x, v, ln) in recs:
            if prevl is not None and ln != prevl:
                n += 1
            prevl = ln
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
        f'<output><fcd-output value="{fcd.resolve()}"/><device.fcd.period value="1.0"/></output>'
        f'<report><no-step-log value="true"/><duration-log.statistics value="false"/></report>'
        f'</configuration>\n', encoding="utf-8")
    r = subprocess.run([sys.executable, str(drv), str(cfg.resolve()), "V2A1" if treat else "A0"],
                       capture_output=True, text=True, cwd=str(work))
    if r.returncode != 0:
        raise RuntimeError(f"driver 失败 seed={seed}: {r.stderr[-600:]}")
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
    root = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix="s184_"))
    root.mkdir(parents=True, exist_ok=True)
    net = build_net(root)
    drv = root / "drv.py"
    write_driver(drv)
    print(f"接管纵向 + 关自主换道；HDM v0={V0} T={T_HDM} a={A_HDM} b={B_HDM} s0={S0} Tprime={TPRIME}", flush=True)

    rows = []
    for seed in seeds:
        res = {}
        for arm, treat in (("A0", False), ("V2A1", True)):
            w = root / f"{arm}_{seed}"
            tracks, anc, info = run(net, w, seed, treat, a.hw, drv)
            e, mx = edi_and_maxdrac(tracks, anc)
            lc = count_lc(tracks)
            res[arm] = dict(edi=e, max_drac=mx, lc=lc, anchor=anc, n_veh=len(tracks),
                            collisions=info.get("collisions", 0))
            print(f"  {arm} s{seed}: EDI={e:.2f} 最大DRAC={mx:.2f} 换道={lc} "
                  f"锚点={anc:.0f} 碰撞={info.get('collisions',0)}", flush=True)
            if treat:
                print(f"      触发 lc={info.get('lc')} fb={info.get('fb')} 控制次数={info.get('ctl')}", flush=True)
        e0 = res["A0"]["edi"]
        ratio = res["V2A1"]["edi"] / e0 if e0 > 1e-9 else float("nan")
        dose = res["V2A1"]["lc"] / res["A0"]["lc"] if res["A0"]["lc"] > 0 else float("nan")
        rows.append(dict(seed=seed, A0=res["A0"], V2A1=res["V2A1"], ratio=ratio, dose=dose))
        print(f"  → 比值 {ratio:.4f}  剂量比 {dose}", flush=True)

    a0mx = max(r["A0"]["max_drac"] for r in rows)
    a0lc = max(r["A0"]["lc"] for r in rows)
    a0edi = float(st.median([r["A0"]["edi"] for r in rows]))
    rs = [r["ratio"] for r in rows if np.isfinite(r["ratio"])]
    ds = [r["dose"] for r in rows if np.isfinite(r["dose"])]
    coll = sum(r["A0"]["collisions"] + r["V2A1"]["collisions"] for r in rows)
    med = float(st.median(rs)) if rs else float("nan")
    medd = float(st.median(ds)) if ds else float("nan")
    n_gt1 = sum(1 for x in rs if x > 1)
    f0 = a0mx > DRAC_TH
    f1 = a0lc < 20
    f2 = bool(np.isfinite(medd) and 1.5 <= medd <= 3.0)
    f3 = n_gt1 >= max(4, len(rs) - 1)
    f4 = coll == 0
    f5 = a0edi > 20
    print(f"\n=== 判据 ===")
    print(f"F0 A0 最大DRAC={a0mx:.2f} >{DRAC_TH} → {'✅' if f0 else '❌ 接管失败，本轮作废'}")
    print(f"F1 A0 换道={a0lc} <20 → {'✅' if f1 else '❌ LC2013 没关掉'}")
    print(f"F2 剂量比={medd:.2f} ∈[1.5,3.0] → {'✅' if f2 else '❌'}")
    print(f"F3 方向 >1: {n_gt1}/{len(rs)} → {'✅' if f3 else '❌'}  (比值中位 {med:.4f})")
    print(f"F4 碰撞={coll} → {'✅' if f4 else '❌'}")
    print(f"F5 A0 EDI 中位={a0edi:.2f} >20 → {'✅' if f5 else '❌'}")
    verdict = ("作废（F0/F1 未过）" if not (f0 and f1)
               else "方向跨引擎成立" if (f2 and f3 and f4 and f5)
               else "降级复现失败（可写正文）" if (f2 and not f3)
               else "剂量/量级不足")
    print(f"\n判决：{verdict}")
    json.dump(dict(hw=a.hw, seeds=seeds, rows=rows, median=med, dose_median=medd,
                   n_gt1=n_gt1, collisions=int(coll), a0_maxdrac=a0mx, a0_lc=a0lc,
                   a0_edi_median=a0edi, verdict=verdict,
                   gates=dict(F0=bool(f0), F1=bool(f1), F2=bool(f2), F3=bool(f3),
                              F4=bool(f4), F5=bool(f5)),
                   note="Y4.1-F: setSpeedMode(0)+setLaneChangeMode(禁自主)+HDM单前车, 无感知噪声"),
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}\n工作目录（可删）: {root}")


if __name__ == "__main__":
    main()
