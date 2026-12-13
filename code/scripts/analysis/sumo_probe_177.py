#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.7.7 / Y4.1-D：SUMO 跨引擎方向速测（5 种子，非全量）。

问题：自研内核测出「发预警 → 区域 EDI 升 73%」，换 SUMO 还成立吗？

设计（预注册见 record/1.7.7）：
  路网  三车道直道 1200 m（复用 riskprop.stage_0_5_sumo.build_candidate_network）
  阻塞  0 号道 x=700 m 一辆车永久停住
  两臂  A0 = 不发消息（LC2013 自主换道）
        V2A1 = 阻塞车上游车辆经 traci 强制换到旁道（降级复现，见预注册 §3.2）
  指标  EDI 同自研内核口径：锚点 t=20 s，窗口 (400,1500] m，dt·Σ min(max(DRAC−3.4,0),5.6)
  DRAC  closing²/(2·gap)，gap 用 getLeader 的净距

⚠️ 降级复现：SUMO 无「消息」概念，只能用 changeLane 强制换道，
   丢掉「谁在何时换」的判定（1.6.9 已证「时机闸」是决定性的）。
   方向成立可加分；方向不成立不能直接判自研内核的结论错。

用法：
  python sumo_probe_177.py --out D:/hermes-yan/projects/AAD/results/sumo_probe_1.7.7.json \
      --seeds 1001-1005 --hw 45 60
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics as st
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

CODE_ROOT = Path(__file__).resolve().parents[2]   # scripts/analysis/x.py → code/
SRC = CODE_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from riskprop.stage_0_5_sumo import (  # noqa: E402
    _ensure_traci_importable, _sumo_binary, _netconvert_binary, build_candidate_network,
)

# ---- 与自研内核口径一致，但注意时间步长不同 ----
DT = 1.0            # 🔴 SUMO 默认步长 = 1 s（自研内核是 0.05 s，这里必须改）
DRAC_TH = 3.4
CAP = 5.6          # 超额上限（min(max(DRAC-th,0),cap)）
D_LO, D_HI = 400.0, 1500.0
WARM_S = 20.0
OBS_S = 300.0
CAR_LEN = 5.0
BLOCK_X = 700.0    # 阻塞车位置
ROAD_LEN = 1200.0


def build_long_network(work: Path, total_len: float = 15000.0, seg: float = 1000.0,
                       n_lanes: int = 3, speed: float = 27.78) -> Path:
    """自建长直道（默认 15 km），保证 300 s 观测期内车辆不会全部驶出。"""
    work.mkdir(parents=True, exist_ok=True)
    n_seg = int(total_len // seg)
    nodes, edges = [], []
    for i in range(n_seg + 1):
        nodes.append(f'  <node id="n{i}" x="{i * seg:.1f}" y="0.0" type="priority"/>')
    for i in range(n_seg):
        edges.append(
            f'  <edge id="e{i}" from="n{i}" to="n{i+1}" priority="2" '
            f'numLanes="{n_lanes}" speed="{speed}"/>'
        )
    npath = work / "nodes.nod.xml"
    epath = work / "edges.edg.xml"
    npath.write_text("<nodes>\n" + "\n".join(nodes) + "\n</nodes>\n", encoding="utf-8")
    epath.write_text("<edges>\n" + "\n".join(edges) + "\n</edges>\n", encoding="utf-8")
    net = work / "longline.net.xml"
    r = subprocess.run([_netconvert_binary(), "-n", str(npath), "-e", str(epath),
                        "-o", str(net), "--no-turnarounds", "true"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"netconvert failed: {r.stderr.strip()}")
    return net


def write_long_routes(path: Path, hw_m: float, n_lanes: int = 3, total_len: float = 15000.0,
                      n_seg: int = 15, seg_len: float = 1000.0, vtype: str = "car"):
    """长直道上按 hw 铺满车 + 持续注入。

    🔴 departPos 是**边内**坐标（不是全局），所以每辆车必须按所在边分别算位置，
    并在 route 里从该边开始（用 `departEdge` 不方便，改成分段 route）。
    """
    lines = ['<routes>']
    vt = (f'accel="2.6" decel="4.5" emergencyDecel="9.0" sigma="0.0" tau="1.0" '
          f'length="{CAR_LEN}" minGap="2.0" maxSpeed="30.0" carFollowModel="IDM"')
    lines.append(f'  <vType id="{vtype}" {vt}/>')
    lines.append(f'  <vType id="blocked" {vt}/>')
    # 为每个起点边建一条 route（从该边到末尾）
    for i in range(n_seg):
        edges = " ".join(f"e{j}" for j in range(i, n_seg))
        lines.append(f'  <route id="r{i}" edges="{edges}"/>')
    # 初始铺车：全局坐标 → 拆成 (边号, 边内位置)
    vid = 0
    gpos = 0.0
    while gpos < total_len - seg_len:      # 留最后一段给驶出
        ei = int(gpos // seg_len)
        local = gpos - ei * seg_len
        if local > seg_len - 20:           # 太靠边尾，挪到下一条边
            ei += 1
            local = 5.0
        if ei >= n_seg - 1:
            break
        for ln in range(n_lanes):
            lines.append(
                f'  <vehicle id="v{vid}" type="{vtype}" route="r{ei}" depart="0" '
                f'departLane="{ln}" departPos="{local:.2f}" departSpeed="20.0"/>'
            )
            vid += 1
        gpos += hw_m
    # 持续注入（从 0 号边起点）
    veh_per_hour = int(3600.0 * 22.0 / hw_m)
    for ln in range(n_lanes):
        lines.append(
            f'  <flow id="f{ln}" type="{vtype}" route="r0" begin="0" end="{OBS_S + 30:.0f}" '
            f'departLane="{ln}" departSpeed="20.0" vehsPerHour="{veh_per_hour}" departPos="0"/>'
        )
    # 阻塞车：停在 e0 的 700 m 处（0 号道）
    lines.append(
        f'  <vehicle id="blocker" type="blocked" route="r0" depart="0" '
        f'departLane="0" departPos="{BLOCK_X:.2f}" departSpeed="0.0">'
        f'<stop lane="e0_0" endPos="{BLOCK_X:.2f}" duration="{OBS_S + 60:.1f}"/>'
        f'</vehicle>'
    )
    lines.append('</routes>')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_flow(hw_m: float, n_lanes: int = 3, lanes_span=(0.0, 1200.0)):
    """按车头时距铺车：每车道从 x=0 起按 hw 间隔铺到 1200 m。"""
    cars = []
    span = lanes_span[1] - lanes_span[0]
    n = int(span // hw_m)
    for ln in range(n_lanes):
        for k in range(n):
            x = lanes_span[0] + k * hw_m
            cars.append(dict(lane=ln, pos=x))
    return cars


def write_routes(path: Path, cars, hw_m, vtype="car"):
    """生成 .rou.xml：车辆按位置倒序出发（前面的先出）。"""
    lines = ['<routes>']
    # 主线路径：main_0 → main_1 → main_2（阻塞在 main_1 的 x=700，即 main_0 末 + 300 m）
    lines.append('  <route id="mainline" edges="main_0 main_1 main_2"/>')
    lines.append(
        f'  <vType id="{vtype}" accel="2.6" decel="4.5" emergencyDecel="9.0" '
        f'sigma="0.0" tau="1.0" length="{CAR_LEN}" minGap="2.0" maxSpeed="30.0"'
        f' carFollowModel="IDM"/>'
    )
    lines.append(
        f'  <vType id="blocked" accel="2.6" decel="4.5" emergencyDecel="9.0" '
        f'sigma="0.0" tau="1.0" length="{CAR_LEN}" minGap="2.0" maxSpeed="30.0"'
        f' carFollowModel="IDM"/>'
    )
    for i, c in enumerate(sorted(cars, key=lambda z: z["pos"])):
        lines.append(
            f'  <vehicle id="v{i}" type="{vtype}" route="mainline" depart="0" '
            f'departLane="{c["lane"]}" departPos="{c["pos"]:.2f}" departSpeed="20.0"/>'
        )
    # 阻塞车：main_1 是第 2 条边，起点在 400 m；BLOCK_X=700 → main_1 内 300 m
    lines.append(
        f'  <vehicle id="blocker" type="blocked" route="mainline" depart="0" '
        f'departLane="0" departPos="{BLOCK_X:.2f}" departSpeed="0.0">'
        f'<stop lane="main_1_0" endPos="{BLOCK_X - 400.0:.2f}" duration="{OBS_S + 60:.1f}"/>'
        f'</vehicle>'
    )
    lines.append('</routes>')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_one(net: Path, rou: Path, work: Path, seed: int, treat: bool,
            hw_m: float, obs_s: float = OBS_S):
    """跑一次，返回逐帧 (t, x, v, lane) 与 DRAC。"""
    _ensure_traci_importable()
    import traci

    cfg = work / "run.sumocfg"
    cfg.write_text(
        f'<configuration><input><net-file value="{net.resolve()}"/>'
        f'<route-files value="{rou.resolve()}"/></input>'
        f'<time><begin value="0"/><end value="{obs_s}"/></time>'
        f'<processing><time-to-teleport value="-1"/></processing>'
        f'<step-length value="{DT}"/>'
        f'<random_number><seed value="{seed}"/></random_number>'
        f'<report><no-step-log value="true"/><duration-log.statistics value="false"/></report>'
        f'</configuration>\n', encoding="utf-8")

    cmd = [_sumo_binary(), "-c", str(cfg.resolve()), "--no-warnings", "true",
           "--collision.action", "warn", "--lanechange.duration", "3.0"]
    _old = os.getcwd()
    os.chdir(str(work))
    try:
        traci.start(cmd)
    finally:
        os.chdir(_old)
    frames = []
    collided = 0
    try:
        # 🔴 SUMO 的 step 单位是秒（不是 0.05 s），所以按秒计数
        t_max = int(round(obs_s))
        for _ in range(t_max + 1):
            traci.simulationStep()
            t = traci.simulation.getTime()
            if t > obs_s + 1e-9:
                break
            ids = traci.vehicle.getIDList()
            rec = []
            for vid in ids:
                try:
                    x = traci.vehicle.getLanePosition(vid)
                    v = traci.vehicle.getSpeed(vid)
                    ln = traci.vehicle.getLaneIndex(vid)
                    lead = traci.vehicle.getLeader(vid, 200.0)
                    gap = dv = float("nan")
                    if lead is not None and lead[1] >= 0:
                        gap = lead[1]
                        try:
                            dv = v - traci.vehicle.getSpeed(lead[0])
                        except Exception:
                            dv = float("nan")
                    rec.append((vid, x, v, ln, gap, dv))
                except Exception:
                    continue      # 车辆在查询中途离开路网，跳过
            frames.append((t, rec))
            # 处理臂：预热后，阻塞车上游 (400,1500] 的车强制换到旁道
            if treat and t >= WARM_S and t <= WARM_S + 60.0:
                bx = BLOCK_X
                for vid in ids:
                    if vid == "blocker":
                        continue
                    x = traci.vehicle.getLanePosition(vid)
                    ln = traci.vehicle.getLaneIndex(vid)
                    d = (bx - x)
                    if 400.0 < d <= 1500.0 and ln == 0:
                        tgt = 1 if ln < 2 else ln - 1
                        try:
                            traci.vehicle.changeLane(vid, tgt, 3.0)
                        except Exception:
                            pass
        collided = len(traci.simulation.getCollisions())
    finally:
        traci.close()

    return frames, collided


def edi_from_frames(frames, anchor_x, t0=WARM_S):
    """按自研内核口径算 EDI。anchor_x = t0 时刻阻塞车位置。"""
    tot = 0.0
    for t, rec in frames:
        if t < t0 - 1e-9:
            continue
        for (vid, x, v, ln, gap, dv) in rec:
            if vid == "blocker":
                continue
            d = anchor_x - x
            if not (D_LO < d <= D_HI):
                continue
            if not (np.isfinite(gap) and np.isfinite(dv)):
                continue
            g = gap - CAR_LEN
            if g <= 0 or dv <= 0:
                continue
            drac = dv * dv / (2.0 * g)
            if drac > DRAC_TH:
                tot += min(drac - DRAC_TH, CAP) * DT
    return tot


def anchor_of(frames, t0=WARM_S):
    for t, rec in frames:
        if abs(t - t0) < DT / 2 + 1e-9:
            for (vid, x, v, ln, gap, dv) in rec:
                if vid == "blocker":
                    return x
    # 兜底：取最接近 t0 的帧
    best = min(frames, key=lambda fr: abs(fr[0] - t0))
    for (vid, x, v, ln, gap, dv) in best[1]:
        if vid == "blocker":
            return x
    return BLOCK_X


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", default="1001-1005")
    ap.add_argument("--hw", nargs="+", type=float, default=[45.0, 60.0])
    ap.add_argument("--work", default=None)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    root = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix="sumo177_"))
    root.mkdir(parents=True, exist_ok=True)

    net = build_long_network(root)
    print(f"路网: {net}（15 km 长直道，3 车道）", flush=True)

    rows = []
    for hw in a.hw:
        print(f"\n=== hw={hw} m ===", flush=True)
        for seed in seeds:
            res = {}
            for arm, treat in (("A0", False), ("V2A1", True)):
                w = root / f"{arm}_{hw}_{seed}"
                w.mkdir(exist_ok=True)
                rou = w / "route.rou.xml"
                write_long_routes(rou, hw)
                frames, coll = run_one(net, rou, w, seed, treat, hw)
                anc = anchor_of(frames)
                e = edi_from_frames(frames, anc)
                res[arm] = dict(edi=e, coll=coll, anchor=anc, n_frames=len(frames))
                print(f"  {arm} seed={seed}: EDI={e:.3f} 碰撞={coll} 锚点={anc:.1f}", flush=True)
            ratio = res["V2A1"]["edi"] / res["A0"]["edi"] if res["A0"]["edi"] > 1e-9 else float("nan")
            rows.append(dict(hw=hw, seed=seed, A0=res["A0"], V2A1=res["V2A1"], ratio=ratio))
            print(f"  → 比值 {ratio:.4f}", flush=True)

    print("\n=== 汇总 ===")
    out = {"hw": {}, "rows": rows}
    for hw in a.hw:
        sub = [r for r in rows if r["hw"] == hw]
        rs = [r["ratio"] for r in sub if np.isfinite(r["ratio"])]
        coll = sum(r["A0"]["coll"] + r["V2A1"]["coll"] for r in sub)
        if not rs:
            print(f"hw={hw}: 无有效比值"); continue
        n_gt1 = sum(1 for x in rs if x > 1)
        out["hw"][str(hw)] = dict(median=float(st.median(rs)), ratios=rs,
                                  n_gt1=n_gt1, n=len(rs), collisions=int(coll))
        print(f"hw={hw}: 中位 {st.median(rs):.4f}  >1: {n_gt1}/{len(rs)}  碰撞 {coll}")
        print(f"  逐种子 {[round(x,3) for x in rs]}")
        print(f"  X1 方向 {'✅' if n_gt1 >= 4 else '❌'}   X3 零接触 {'✅' if coll == 0 else '❌'}")

    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"\n写出 {a.out}")
    print(f"工作目录（可删）: {root}")


if __name__ == "__main__":
    main()
