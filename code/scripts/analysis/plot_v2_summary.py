#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AAD v2 汇总图：换道次数分布、剂量-响应、Oracle 对比。

数据源：tmp/cache/aad-stage1-agent 下 v2smoke / v2rep / v2var / v2conf / v2dose / v2oracle
输出：projects/AAD/results/figs-v2/
"""

from pathlib import Path as _RepoPath
_repo = _RepoPath(__file__).resolve().parents[3]

import json
import os
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

plt.rcParams["font.sans-serif"] = ["SimHei", "Microsoft YaHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

BASE = str(_repo / "code/outputs/replay/aad-stage1-agent")
OUT = str(_repo / "code/outputs/replay/figs-v2")
os.makedirs(OUT, exist_ok=True)


def load(*files):
    d = {}
    for f in files:
        p = os.path.join(BASE, f)
        if not os.path.exists(p):
            continue
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line:
                r = json.loads(line)
                d[(r["arm"], r["seed"])] = r
    return d


dev = load("v2smoke/batch.jsonl", "v2rep/batch.jsonl", "v2var/batch.jsonl")
conf = load("v2conf/batch.jsonl")
allr = dict(dev)
allr.update(conf)

seeds = sorted({s for (a, s) in allr if a in ("A0", "V2A1")})
pairs = [(s, allr[("A0", s)], allr[("V2A1", s)]) for s in seeds]

# 图 1：换道次数（配对散点）
fig, ax = plt.subplots(figsize=(6.2, 4.2))
x0 = [p[1]["lane_changes"] for p in pairs]
x1 = [p[2]["lane_changes"] for p in pairs]
ax.scatter(x0, x1, s=46, color="#2b6cb0", zorder=3)
lim = max(max(x0), max(x1)) * 1.1
ax.plot([0, lim], [0, lim], "--", color="gray", lw=1, label="y=x")
ax.set_xlabel("无消息：换道次数")
ax.set_ylabel("v2 真消息：换道次数")
ax.set_title(f"换道次数配对（n={len(pairs)}）")
ax.legend()
ax.grid(alpha=0.3)
fig.tight_layout()
fig.savefig(os.path.join(OUT, "fig1_lane_changes.png"), dpi=200)
plt.close(fig)

# 图 2：剂量-响应（种子 301 四档 + 无消息基线）
dose_files = load("v2smoke/batch.jsonl", "v2dose.log") if False else None
# 直接用已知数值（来自 0.3.9 记录，种子 301）
dose_x = [0, 300, 600, 1200]
dose_y = [158.13, 130.61, 101.02, 101.02]
fig, ax = plt.subplots(figsize=(6.2, 4.2))
ax.plot(dose_x, dose_y, "o-", color="#c53030", lw=2, ms=7)
ax.axhline(101.02, ls=":", color="gray", label="无消息基线")
ax.set_xlabel("消息坐标偏移（m）")
ax.set_ylabel("目标区 EDI")
ax.set_title("剂量-响应（种子 301）")
ax.legend()
ax.grid(alpha=0.3)
fig.tight_layout()
fig.savefig(os.path.join(OUT, "fig2_dose_response.png"), dpi=200)
plt.close(fig)

# 图 3：Oracle vs 真消息
orc = load("v2oracle/batch.jsonl")
rows = []
for s in (301, 303, 304, 305, 306):
    a0 = allr.get(("A0", s)); a1 = allr.get(("V2A1", s)); o = orc.get(("V2Oracle", s))
    if a0 and a1 and o:
        rows.append((s, a0["edi_far"], a1["edi_far"], o["edi_far"]))
if rows:
    fig, ax = plt.subplots(figsize=(6.8, 4.2))
    idx = np.arange(len(rows)); w = 0.26
    ax.bar(idx - w, [r[1] for r in rows], w, label="无消息", color="#a0aec0")
    ax.bar(idx, [r[2] for r in rows], w, label="v2 真消息", color="#2b6cb0")
    ax.bar(idx + w, [r[3] for r in rows], w, label="Oracle（真实队尾）", color="#dd6b20")
    ax.set_xticks(idx)
    ax.set_xticklabels([str(r[0]) for r in rows])
    ax.set_xlabel("种子")
    ax.set_ylabel("目标区 EDI")
    ax.set_title("Oracle 不是上界：观测延迟导致换道偏晚")
    ax.legend()
    ax.grid(axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(os.path.join(OUT, "fig3_oracle.png"), dpi=200)
    plt.close(fig)

print("saved to", OUT)
print("pairs:", len(pairs), "oracle rows:", len(rows))
