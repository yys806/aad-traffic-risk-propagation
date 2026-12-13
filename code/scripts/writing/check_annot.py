#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AAD 批注双源核对器（确定性版）

  1) 列 PDF 某一页的批注（左栏从上到下，再右栏）
     python check_annot.py pdf --page 6
     python check_annot.py pdf --page 6 --col 右

  2) 列提取稿里某几段（含子段）的条目
     python check_annot.py md --from 29 --to 33

为什么不做「给一句话自动找批注」：PDF 排版断词、带连字符和 ff/fi 连字，
自动定位会把相邻段落一起框进来；分页分栏列全反而是确定的。

每次改稿前两步都跑：PDF 为准、MD 作索引，条数与内容逐条对齐。
"""
import argparse, re, sys

PDF = r"D:\shen\OB\科研\TJU\AAD\历史Paper\paper\20261105_AAD_From_Ali.pdf"
MD = r"D:\shen\OB\科研\TJU\AAD\历史Paper\paper\20261105_AAD_From_Ali-批注汇总.md"

LIG = {"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi",
       "\ufb04": "ffl", "\ufb05": "st", "\ufb06": "st"}


def norm(t):
    for k, v in LIG.items():
        t = t.replace(k, v)
    return t


def do_pdf(page_no, col=None):
    import pymupdf as fitz
    doc = fitz.open(PDF)
    pg = doc[page_no - 1]
    W = pg.rect.width
    rows = []
    for a in pg.annots():
        r = a.rect
        side = "左" if r.x0 < W / 2 else "右"
        if col and side != col:
            continue
        quads = a.vertices
        txts = []
        if quads:
            for i in range(0, len(quads), 4):
                q = quads[i:i + 4]
                xs = [p[0] for p in q]
                ys = [p[1] for p in q]
                t = (pg.get_textbox(fitz.Rect(min(xs), min(ys), max(xs), max(ys))) or "").strip()
                if t:
                    txts.append(norm(t.replace("\n", " ")))
        rows.append((side, round(r.y0, 1), a.type[1],
                     " | ".join(txts),
                     norm((a.info.get("content") or "").strip().replace("\n", " "))))
    rows.sort(key=lambda x: (0 if x[0] == "左" else 1, x[1]))
    print(f"=== PDF 第 {page_no} 页：{len(rows)} 条 ===")
    for i, (side, y, typ, sel, cm) in enumerate(rows, 1):
        print(f"\n[{i}] {side} y={y} {typ}")
        print(f"    选中: {sel[:150]}")
        print(f"    批注: {cm}")


def do_md(n_from, n_to):
    text = open(MD, encoding="utf-8").read()
    blocks = re.split(r"\n(?=#### 第 )", text)
    picked = []
    for b in blocks:
        m = re.match(r"#### 第 (\d+) 段", b.strip())
        if not m:
            continue
        n = int(m.group(1))
        if n_from <= n <= n_to:
            picked.append((n, b))
    if not picked:
        print(f"[!] 没找到第 {n_from}-{n_to} 段")
        sys.exit(1)
    total = 0
    for n, b in picked:
        entries = re.findall(r"- 批注：\s*(.+)", b)
        strikes = re.findall(r"\*\*删除线\*\*：(.+)", b)
        total += len(entries)
        print(f"\n=== MD 第 {n} 段（批注 {len(entries)}，删除线 {len(strikes)}）===")
        for i, e in enumerate(entries, 1):
            print(f"  [{i}] {e[:170]}")
        for i, s in enumerate(strikes, 1):
            print(f"  [删{i}] {s[:170]}")
    print(f"\n合计：{len(picked)} 段，批注 {total} 条")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    p1 = sub.add_parser("pdf")
    p1.add_argument("--page", type=int, required=True)
    p1.add_argument("--col", choices=["左", "右"], default=None)
    p2 = sub.add_parser("md")
    p2.add_argument("--from", dest="n_from", type=int, required=True)
    p2.add_argument("--to", dest="n_to", type=int, required=True)
    a = ap.parse_args()
    if a.mode == "pdf":
        do_pdf(a.page, a.col)
    else:
        do_md(a.n_from, a.n_to)


if __name__ == "__main__":
    main()
