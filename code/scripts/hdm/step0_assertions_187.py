#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AAD 1.8.7 / 收口第 8 项：七缺陷回归断言重跑。

原脚本 `step0_assertions.py` 已不在仓库（随临时目录清理）。本脚本按
`0.8.1--第0步-全环账揭示换道普遍有害.md` §五 的九条清单重写等价检查。

为什么必须重跑：2026-12-10 之后内核有改动（`1.8.2` 给 run_one 加了 `noise` 透传），
需要确认没破坏这九条。

用法：python step0_assertions_187.py
退出码：0 = 9/9 全过；1 = 有失败
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

HDM = Path(r"D:/shen/TJU/AAD/code/scripts/hdm")
SMOKE = HDM / "run_070a_v7_smoke.py"
PERIODIC = HDM / "run_076_periodic.py"
BATCH = HDM / "run_s1_batch.py"

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  {detail}")


def src(p):
    return p.read_text(encoding="utf-8")


def func_params(tree, cls_name, func_name):
    """取某方法的参数名列表（含默认值表达式）。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            for f in node.body:
                if isinstance(f, ast.FunctionDef) and f.name == func_name:
                    return f
    return None


def main():
    s_smoke = src(SMOKE)
    s_periodic = src(PERIODIC)
    s_batch = src(BATCH)
    t_smoke = ast.parse(s_smoke)

    # 缺陷 1a：w_tail 构造参数默认 = -3.18
    fn = None
    for node in ast.walk(t_smoke):
        if isinstance(node, ast.ClassDef):
            for f in node.body:
                if isinstance(f, ast.FunctionDef) and f.name == "__init__":
                    fn = f
                    break
    d_ok = False
    detail = "未找到 __init__"
    if fn is not None:
        args = fn.args.args
        defs = fn.args.defaults
        names = [a.arg for a in args]
        if "w_tail" in names:
            i = names.index("w_tail") - (len(names) - len(defs))
            if 0 <= i < len(defs):
                try:
                    v = ast.literal_eval(defs[i])
                    d_ok = abs(float(v) + 3.18) < 1e-9
                    detail = f"默认={v}"
                except Exception:
                    detail = f"默认非字面量：{ast.dump(defs[i])[:40]}"
            else:
                detail = "w_tail 无默认值"
        else:
            detail = "参数列表无 w_tail"
    check("缺陷1a w_tail 构造参数默认 = -3.18", d_ok, detail)

    # 缺陷 1b：__init__ 内无常量覆写
    ow = re.findall(r"self\.w_tail\s*=\s*(-?\d+\.?\d*)", s_smoke)
    bad = [x for x in ow if abs(float(x) + 3.18) < 1e-9]
    # 允许出现在注释里；检查非注释行
    real_bad = []
    for ln in s_smoke.splitlines():
        code = ln.split("#")[0]
        if re.search(r"self\.w_tail\s*=\s*-3\.18", code):
            real_bad.append(ln.strip())
    check("缺陷1b __init__ 内无常量覆写", not real_bad, f"命中 {len(real_bad)} 处" if real_bad else "无覆写")

    # 缺陷 2：_est 不含 v_src
    m = []
    for ln in s_smoke.splitlines():
        code = ln.split("#")[0]          # 只看非注释部分
        hit = re.search(r"_est\s*=\s*(.+)", code)
        if hit:
            m.append(hit.group(1).strip())
    has_vsrc = [x for x in m if "v_src" in x]
    check("缺陷2 _est 不含 v_src", not has_vsrc, f"命中 {len(has_vsrc)} 处" if has_vsrc else "无 v_src")

    # 缺陷 2b：_est = x_src + w_tail*Δt 形式存在
    form = [x for x in m if "w_tail" in x and "x_src" in x]
    check("缺陷2b _est = x_src + w_tail*dt 形式存在", bool(form),
          form[0].strip() if form else "未找到")

    # 缺陷 3：ttl 不再等于 hold
    check("缺陷3 ttl 不再等于 hold", not re.search(r"\bttl\s*=\s*hold\b", s_smoke),
          "无 ttl=hold" if not re.search(r"\bttl\s*=\s*hold\b", s_smoke) else "仍有 ttl=hold")

    # 缺陷 4：v2 许可用 t + tau_react
    ok4 = bool(re.search(r"t_allow\s*=\s*float\(t\)\s*\+\s*float\(self\.tau_react\)", s_smoke))
    check("缺陷4 v2 许可用 t + tau_react", ok4, "t_allow = t + tau_react" if ok4 else "未找到")

    # 缺陷 5：兜底(ETA≤2) 先于换道判定
    lines = s_smoke.splitlines()
    fb_pos = adv_pos = -1
    for i, ln in enumerate(lines):
        code = ln.split("#")[0]
        if fb_pos < 0 and re.search(r"_eta\s*<=\s*2\.0", code):
            fb_pos = i
        if adv_pos < 0 and re.search(r"elif\s+\(?\s*_want_lc", code):
            adv_pos = i
    ok5 = fb_pos > 0 and adv_pos > 0 and fb_pos < adv_pos
    check("缺陷5 兜底(ETA<=2) 先于换道判定", ok5,
          f"兜底@{fb_pos+1} 行 < 换道@{adv_pos+1} 行" if ok5 else f"order: fb={fb_pos+1}, lc={adv_pos+1}")

    # 缺陷 6：臂名无重复
    try:
        t_batch = ast.parse(s_batch)
        arms = []
        for node in ast.walk(t_batch):
            if isinstance(node, ast.Assign):
                for tg in node.targets:
                    if isinstance(tg, ast.Name) and tg.id == "ARMS":
                        if isinstance(node.value, ast.Dict):
                            arms = [k.value for k in node.value.keys
                                    if isinstance(k, ast.Constant)]
        dup = [a for a in set(arms) if arms.count(a) > 1]
        check("缺陷6 臂名无重复", not dup, f"{len(arms)} 个臂" + (f"，重复 {dup}" if dup else ""))
    except Exception as exc:  # noqa: BLE001
        check("缺陷6 臂名无重复", False, f"解析失败 {exc}")

    # 缺陷 7：兜底用 MSG_QUEUE_SPEED
    check("缺陷7 兜底用 MSG_QUEUE_SPEED", "MSG_QUEUE_SPEED" in s_smoke,
          "存在" if "MSG_QUEUE_SPEED" in s_smoke else "未找到")

    # 附加（1.8.2 改动后的新回归）：noise 透传存在且默认 True
    okn = bool(re.search(r"def run_one\(.*noise=True", s_periodic, re.S))
    okn2 = "noise=noise," in s_periodic
    check("附加 noise 透传（1.8.2 新增，默认 True）", okn and okn2,
          f"签名={okn} 透传={okn2}")

    n_pass = sum(1 for _, ok, _ in results if ok)
    print(f"\n合计 {n_pass}/{len(results)} 通过")
    if n_pass != len(results):
        print("失败项：")
        for n, ok, d in results:
            if not ok:
                print(f"  - {n}: {d}")
    return 0 if n_pass == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
