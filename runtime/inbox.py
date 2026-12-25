# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.inbox —— 收到过的图片留档（QQ / 飞书共用）。

为什么要它：图片只随当轮消息给模型看，下一轮就没了，用户得重发。
这里把每张收到的图存到 agent_inbox/images/ 并建索引，之后可以用 find_images /
view_image 找回；标签由主模型异步补，索引坏掉时按文件名重建（标签会丢）。

函数体逐行一致，仅一处镜像侧适配：目录锚点由 PROJECT_ROOT 改为 DATA_ROOT
（运行数据统一落数据根目录，目录名统一 agent_ 前缀）。
"""
import hashlib
import json
import os
import threading
import time

from .config import DATA_ROOT
from .logging_sec import log_msg

INBOX_DIR = os.path.join(DATA_ROOT, "agent_inbox")
IMAGE_DIR = os.path.join(INBOX_DIR, "images")
FILE_DIR = os.path.join(INBOX_DIR, "files")
INDEX_PATH = os.path.join(INBOX_DIR, "index.json")

MAX_IMAGE_BYTES = 10 * 1024 * 1024    # 单张上限，超过的只当轮看、不留档

_LOCK = threading.Lock()


def _ensure_dirs():
    for d in (INBOX_DIR, IMAGE_DIR, FILE_DIR):
        os.makedirs(d, exist_ok=True)


def _load_index() -> list:
    try:
        if not os.path.exists(INDEX_PATH):
            return []
        with open(INDEX_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        log_msg(f"[收件箱] 索引读取失败，尝试按文件重建: {e}")
        try:
            os.replace(INDEX_PATH, INDEX_PATH + time.strftime(".corrupt.%Y%m%d_%H%M%S"))
        except Exception:
            pass
        return _rebuild_index()


def _rebuild_index() -> list:
    entries = []
    try:
        names = sorted(os.listdir(IMAGE_DIR))
    except Exception:
        return entries
    for name in names:
        if not name.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
            continue
        full = os.path.join(IMAGE_DIR, name)
        try:
            size = os.path.getsize(full)
            mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(full)))
        except OSError:
            continue
        entries.append({"id": os.path.splitext(name)[0], "file": name,
                        "created_at": mtime, "channel": "", "sender": "", "chat": "",
                        "name": "", "w": 0, "h": 0, "bytes": size, "tags": [], "note": ""})
    if entries:
        _save_index(entries)
        log_msg(f"[收件箱] 索引按目录重建：{len(entries)} 条（标签已丢）")
    return entries


def _save_index(entries: list) -> bool:
    _ensure_dirs()
    tmp = INDEX_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=1)
        os.replace(tmp, INDEX_PATH)
        return True
    except Exception as e:
        log_msg(f"[收件箱] 索引写入失败: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def _ext_of(raw: bytes) -> str:
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    if raw.startswith(b"GIF8"):
        return ".gif"
    return ".jpg"


def save_image(raw: bytes, channel: str = "", sender: str = "", chat: str = "",
               name: str = "") -> tuple:
    """存一张收到的图，返回 (索引条目, 错误说明)。条目里的 tags 由后台补。"""
    if not raw:
        return None, "空内容"
    if len(raw) > MAX_IMAGE_BYTES:
        return None, f"图太大（{len(raw)}B > {MAX_IMAGE_BYTES}B），只看不留档"
    _ensure_dirs()
    ext = _ext_of(raw)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    img_id = f"{stamp}_{hashlib.sha1(raw).hexdigest()[:6]}"
    fname = img_id + ext
    path = os.path.join(IMAGE_DIR, fname)
    try:
        with open(path, "wb") as f:
            f.write(raw)
    except Exception as e:
        return None, f"写文件失败: {e}"
    w = h = 0
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
    except Exception:
        pass
    entry = {
        "id": img_id, "file": fname,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "channel": channel, "sender": sender, "chat": chat, "name": name,
        "w": w, "h": h, "bytes": len(raw), "tags": [], "note": "",
    }
    with _LOCK:
        entries = _load_index()
        entries.append(entry)
        _save_index(entries)
    log_msg(f"[收件箱] 存图 {img_id} {w}x{h} {len(raw)}B channel={channel}")
    threading.Thread(target=_tag_bg, args=(img_id, raw), daemon=True).start()
    return entry, ""


def _tag_bg(img_id: str, raw: bytes):
    """后台用主模型看图写标签（失败就不写，不影响回复）。"""
    try:
        _ensure_dirs()
        from .vision import tags_with_main, preprocess_image_bytes
        b64, ct = preprocess_image_bytes(raw)
        if not b64:
            return
        tags = tags_with_main(b64, "这是用户发来的一张图", ct or "image/jpeg")
        if not tags:
            return
        with _LOCK:
            entries = _load_index()
            for e in entries:
                if e.get("id") == img_id:
                    e["tags"] = tags
                    break
            _save_index(entries)
        log_msg(f"[收件箱] 标签补齐 {img_id} -> {'/'.join(tags)}")
    except Exception as e:
        log_msg(f"[收件箱] 标签生成失败 {img_id}: {e}")


def find_images(query: str = "", page: int = 1, size: int = 10) -> tuple:
    """按关键词翻收到的图，返回 (条目列表, 总数)。关键词命中标签/备注/来源/id，空格分词 AND。"""
    entries = list(reversed(_load_index()))     # 新的在前
    toks = [t for t in str(query or "").replace("，", " ").split() if t]
    if toks:
        def hit(e):
            blob = " ".join([
                str(e.get("id", "")), str(e.get("note", "")), str(e.get("name", "")),
                str(e.get("channel", "")), str(e.get("sender", "")),
                " ".join(e.get("tags") or []),
            ]).lower()
            return all(t.lower() in blob for t in toks)
        entries = [e for e in entries if hit(e)]
    total = len(entries)
    try:
        page = max(1, int(page))
        size = max(1, min(50, int(size)))
    except Exception:
        page, size = 1, 10
    start = (page - 1) * size
    return entries[start:start + size], total


def _fmt(e: dict) -> str:
    ts = e.get("created_at", "")
    tags = "/".join(e.get("tags") or []) or "（暂无标签）"
    src = e.get("channel") or "未知来源"
    wh = f"{e.get('w')}x{e.get('h')}" if e.get("w") else "尺寸未知"
    return f"{e.get('id')}｜{ts}｜{src}｜{wh}｜{tags}"


def resolve_image(image_id: str = "", ref: str = "") -> dict:
    """按编号（可前缀）或 ref（最近/第N张/关键词）找一条收件记录，找不到返回 {}。"""
    entries = list(reversed(_load_index()))
    aid = (image_id or "").strip()
    if aid:
        for e in entries:
            if str(e.get("id", "")).startswith(aid):
                return e
    r = (ref or "").strip()
    if not r:
        return {}
    if any(k in r for k in ("最近", "最新", "刚才", "上一张")):
        return entries[0] if entries else {}
    import re
    m = re.search(r"第\s*(\d+)\s*张", r)
    if m:
        idx = int(m.group(1)) - 1
        return entries[idx] if 0 <= idx < len(entries) else {}
    kw = re.sub(r"^(关于|找|查|看看|那张|这张|图片|图)", "", r).strip(" 的")
    if kw:
        hits, _ = find_images(kw, 1, 1)
        if hits:
            return hits[0]
    return {}


def list_images_text(query: str = "", page: int = 1, size: int = 10) -> str:
    items, total = find_images(query, page, size)
    if total == 0:
        return "收件箱里没有匹配的图片。" if query else "收件箱还是空的。"
    head = f"【收到的图】共 {total} 张，第 {page} 页（每页 {size}）"
    body = "\n".join(_fmt(e) for e in items)
    tail = "\n要细看就 view_image(id=…)，也可以用 ref=\"最近那张\"。"
    return head + "\n" + body + tail


def view_image_data(image_id: str = "", ref: str = "") -> tuple:
    """回看一张收到的图，返回 (文字说明, 图片base64)。图给主模型直接看。"""
    e = resolve_image(image_id, ref)
    if not e:
        return "收件箱里没找到这张图。可以用 find_images 先翻一下。", ""
    path = os.path.join(IMAGE_DIR, e.get("file", ""))
    if not os.path.isfile(path):
        return f"记录还在（{e.get('id')}），但文件不见了：{e.get('file')}", ""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception as ex:
        return f"读图失败：{ex}", ""
    from .vision import preprocess_image_bytes
    b64, _ct = preprocess_image_bytes(raw)
    text = ("【这张图】" + _fmt(e) + "\n（图本身也给你看了，直接看，不要说没看到。）")
    return text, b64


def save_incoming_file(name: str, raw: bytes) -> str:
    """把收到的文件落到 agent_inbox/files/，返回路径；超限/失败返回空串。"""
    if not raw or len(raw) > MAX_IMAGE_BYTES * 2:
        return ""
    _ensure_dirs()
    safe = "".join(c for c in os.path.basename(name or "") if c not in '\\/:*?"<>|\r\n')[:80] or "upload.bin"
    path = os.path.join(FILE_DIR, f"{time.strftime('%Y%m%d_%H%M%S')}_{safe}")
    try:
        with open(path, "wb") as f:
            f.write(raw)
        return path
    except Exception as e:
        log_msg(f"[收件箱] 存文件失败 {name}: {e}")
        return ""
