#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""换道归因：把「收过消息的车的全部换道」与「许可有效期内的换道」分开

背景（2026-12-12 审查发现）：
    `run_076_periodic.py:243` 里
        n_lc_from_msg = 统计 lc_event 中带 "msg_t_recv" 的条数
    而 `msg_t_recv` 只表示**该车曾采纳过消息**，不表示这次换道用了那个许可。
    实测种子 240：V2A1 共 111 次换道，45 条带 msg_t_recv，但只有 23 条的
    `lc_delay_after_allow` 落在 [0, TTL_ctrl=120 s] 内（延迟中位 78.75 s，最长 274.85 s）。
    20 个种子合计因此得到 996 > 采纳数 659 的荒谬结果。

    本脚本只读事件表，重算三档：
        A. n_lc_by_recipient   曾采纳消息的车的全部换道（= 旧 n_lc_from_msg，仅留作对照）
        B. n_lc_after_allow    t_start >= t_allow 的换道
        C. n_lc_permit_live    0 <= t_start - t_allow <= TTL_ctrl 的换道（**推荐口径**）

用法：
    python lc_attribution.py --dir <含 V2A1_*_events.json 的目录> --seeds 240-259 [--ttl 120] [--out x.json]
"""
import argparse
import glob
import json
import os

import numpy as np


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--seeds", default="240-259")
    ap.add_argument("--ttl", type=float, default=120.0, help="许可有效期 TTL_ctrl（s）")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    lo, hi = a.seeds.split("-")
    seeds = list(range(int(lo), int(hi) + 1))

    tot = dict(n_lc=0, A_recipient=0, B_after_allow=0, C_permit_live=0, n_seeds=0)
    per_seed = []
    for s in seeds:
        p = os.path.join(a.dir, f"V2A1_{s}_events.json")
        if not os.path.exists(p):
            print(f"[跳过] seed {s}")
            continue
        ev = json.load(open(p, encoding="utf-8"))
        n_lc = len(ev)
        rec = [e for e in ev if "msg_t_recv" in e]
        after = [e for e in rec if float(e.get("t_start", 0)) >= float(e.get("msg_t_allow", 0))]
        live = [e for e in after if float(e["t_start"]) - float(e["msg_t_allow"]) <= a.ttl]
        row = dict(seed=s, n_lc=n_lc, A_recipient=len(rec), B_after_allow=len(after), C_permit_live=len(live))
        per_seed.append(row)
        for k in ("n_lc", "A_recipient", "B_after_allow", "C_permit_live"):
            tot[k] += row[k]
        tot["n_seeds"] += 1
        print(f"  seed {s}: 总换道 {n_lc:4d} | A {len(rec):4d} | B {len(after):4d} | C {len(live):4d}")

    print(f"\n=== {tot['n_seeds']} 个种子合计 ===")
    print(f"总换道            {tot['n_lc']}")
    print(f"A 曾采纳车的换道   {tot['A_recipient']}   ← 旧 n_lc_from_msg 的口径")
    print(f"B 许可之后         {tot['B_after_allow']}")
    print(f"C 许可有效期内     {tot['C_permit_live']}   ← 推荐口径（TTL={a.ttl:.0f}s）")
    if per_seed:
        c = np.array([r["C_permit_live"] for r in per_seed], dtype=float)
        print(f"C 逐种子：中位 {np.median(c):.0f}，最小 {c.min():.0f}，最大 {c.max():.0f}")
    if a.out:
        json.dump(dict(total=tot, per_seed=per_seed, ttl=a.ttl),
                  open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"写出 {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())