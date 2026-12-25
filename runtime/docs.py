# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.docs —— 把用户发来的文档抽成纯文本，供对话直接读。

逻辑零改动，仅物理搬移（文件解析纯函数，无状态、无路径常量）。
支持：.docx（段落+表格）、.xlsx（逐表前 200 行）、.pdf（文本层，最多 50 页）、
.txt/.md/.csv/.json/.log（utf-8 → gb18030 依次尝试）。
扫描件 PDF 没有文本层，会明确报出来，不做 OCR。
"""
import os

MAX_CHARS = 6000          # 进对话的上限，超出截断（原文仍在磁盘上）
MAX_PDF_PAGES = 50
MAX_SHEET_ROWS = 200


def _read_text_file(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _docx_text(path: str) -> str:
    from docx import Document
    doc = Document(path)
    parts = [p.text for p in doc.paragraphs if p.text and p.text.strip()]
    for ti, table in enumerate(doc.tables, 1):
        rows = []
        for row in table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            if any(cells):
                rows.append(" | ".join(cells))
        if rows:
            parts.append(f"【表格 {ti}】\n" + "\n".join(rows))
    return "\n".join(parts)


def _xlsx_text(path: str) -> str:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    parts = []
    try:
        for ws in wb.worksheets:
            parts.append(f"【工作表：{ws.title}】")
            n = 0
            for row in ws.iter_rows(max_row=MAX_SHEET_ROWS, values_only=True):
                cells = ["" if v is None else str(v) for v in row]
                line = " | ".join(cells).strip(" |")
                if line:
                    parts.append(line)
                    n += 1
            if n == 0:
                parts.append("（空表）")
            elif n >= MAX_SHEET_ROWS:
                parts.append(f"（只取前 {MAX_SHEET_ROWS} 行）")
    finally:
        wb.close()
    return "\n".join(parts)


def _pdf_text(path: str) -> str:
    from pypdf import PdfReader
    reader = PdfReader(path)
    pages = reader.pages[:MAX_PDF_PAGES]
    parts = []
    for i, page in enumerate(pages, 1):
        try:
            t = page.extract_text() or ""
        except Exception:
            t = ""
        if t.strip():
            parts.append(f"【第 {i} 页】\n{t.strip()}")
    return "\n".join(parts)


def extract_text(path: str) -> tuple:
    """返回 (正文, 说明)。正文为空时说明里是原因；成功时说明是元信息。"""
    if not path or not os.path.isfile(path):
        return "", "文件不存在"
    name = os.path.basename(path)
    ext = os.path.splitext(name)[1].lower()
    size = os.path.getsize(path)
    try:
        if ext == ".docx":
            text = _docx_text(path)
        elif ext in (".xlsx", ".xlsm"):
            text = _xlsx_text(path)
        elif ext == ".xls":
            return "", f"{name}：旧版 .xls 暂不支持，另存为 .xlsx 再发"
        elif ext == ".pdf":
            text = _pdf_text(path)
        elif ext in (".txt", ".md", ".csv", ".json", ".log", ".py", ".html", ".htm"):
            text = _read_text_file(path)
        else:
            return "", f"{name}：暂不支持 {ext or '该'} 格式（支持 docx/xlsx/pdf/txt/md/csv）"
    except Exception as e:
        return "", f"{name}：解析失败（{e}）"
    text = (text or "").strip()
    if not text:
        if ext == ".pdf":
            return "", f"{name}：没抽到文字，可能是扫描件（暂不做 OCR）"
        return "", f"{name}：没抽到文字（可能是空文档或全是图片）"
    total = len(text)
    if total > MAX_CHARS:
        text = text[:MAX_CHARS] + f"\n…（已截断，原文共 {total} 字）"
    meta = f"文件：{name}（{size} B，抽出 {total} 字{'，已截断' if total > MAX_CHARS else ''}）"
    return text, meta


def build_prompt(text: str, meta: str, user_text: str = "") -> str:
    """把解析结果和用户的话拼成一条 prompt。"""
    head = user_text.strip() if user_text else "（我发了一个文件，你看一下）"
    return f"{head}\n\n[{meta}]\n<<<文件内容开始>>>\n{text}\n<<<文件内容结束>>>"
