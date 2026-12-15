# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.vision —— 图像识别链路（S1 批，自 coc_pc_napcat.py 机械搬移）。

- 图片段提取：_ImgSeg / extract_image_segments
- 下载与预处理：download_image / preprocess_image_bytes / _looks_like_image 等
- 识别入口：本地 Ollama（recognize_image_ollama）、云端 OpenAI 兼容（recognize_image_cloud）、
  路由 recognize_image、线程池串行化异步入口 recognize_image_async
- VL_* / OLLAMA_BASE / IMG_HEADERS / NAPCAT_DIR 常量随批迁入 runtime/config.py（S1）

coc_pc_napcat.py 经 `from runtime.vision import ...` 回接。
纯机械搬移，逻辑零改动（拆分批红线）。
留在 coc：_refresh_img_url / _get_img_local / _try_get_file_via_ws
（依赖 call_api 的 pending_api/_api_echo_seq 及 napcat_ws/main_loop 主文件全局状态，
宁少搬不多搬）。
"""
import asyncio
import base64
import html
import io
import json
import os
import re
import threading
import time

import requests

import source_ledger          # 来源账本：视觉识别等外部接口的成败流水（source_ledger.jsonl）

from .config import (
    IMG_HEADERS, NAPCAT_DIR, OLLAMA_BASE, VL_API_KEY,
    VL_API_URL, VL_DOWNLOAD_RETRY, VL_JPEG_QUALITY, VL_MAX_B64_BYTES,
    VL_MAX_DOWNLOAD_BYTES, VL_MAX_LONG_EDGE, VL_MODEL, VL_NUM_CTX,
    VL_PROMPT, VL_PROVIDER, VL_RETRY, VL_SCHEMA_SYSTEM,
    VL_TIMEOUT, VL_TOTAL_BUDGET,
)          # VL_*/OLLAMA_BASE/IMG_HEADERS/NAPCAT_DIR
from .logging_sec import log_msg


class _ImgSeg:
    """图片段：带 url（QQ CDN）和 file_id（NapCat 本地缓存），两个都拿得到才好兜底。"""
    __slots__ = ("url", "file_id")
    def __init__(self, url="", file_id=""):
        self.url = url
        self.file_id = file_id


def extract_image_segments(event):
    """从 NapCat 消息事件中提取图片段列表，每项含 url 和 file_id。
    结构化段优先；结构化里没有时回退解析 CQ 码。"""
    results = []
    seen = set()

    def add(url, file_id):
        url = html.unescape(str(url or "")).strip()
        file_id = html.unescape(str(file_id or "")).strip()
        key = (url, file_id)
        if key in seen or (not url and not file_id):
            return
        seen.add(key)
        results.append(_ImgSeg(url=url, file_id=file_id))

    msg = event.get("message", [])
    if isinstance(msg, list):
        for seg in msg:
            if seg.get("type") == "image":
                data = seg.get("data", {}) or {}
                add(data.get("url", ""), data.get("file", ""))
    if not results:
        raw = event.get("raw_message", "")
        for m in re.finditer(r"\[CQ:image,([^\]]+)\]", raw):
            params = m.group(1)
            url_m = re.search(r"url=([^,\]]+)", params)
            file_m = re.search(r"file=([^,\]]+)", params)
            add(url_m.group(1) if url_m else "", file_m.group(1) if file_m else "")
    return results


def _looks_like_image(raw: bytes) -> bool:
    """按魔数判断是否为真实图片，挡掉QQ CDN返回的JSON/HTML错误页"""
    if not raw or len(raw) < 12:
        return False
    if raw.startswith(b"\xff\xd8\xff"):                 # JPEG
        return True
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):            # PNG
        return True
    if raw.startswith(b"GIF8"):                         # GIF
        return True
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":     # WEBP
        return True
    if raw[:4] in (b"II*\x00", b"MM\x00*"):             # TIFF
        return True
    if raw[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypavif"):  # HEIC/AVIF
        return True
    return False


def preprocess_image_bytes(raw: bytes):
    """阶段一·图像预处理：EXIF纠偏 → 去alpha → 缩放到长边1024 → 压JPEG → 体积硬限2MB
    返回 (base64字符串, content_type)；失败返回 ("", "")"""
    try:
        from PIL import Image, ImageOps
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)          # EXIF 纠偏：手机原图横竖摆正
        if img.mode != "RGB":
            img = img.convert("RGB")                # 统一 RGB，剔除透明通道
        img.thumbnail((VL_MAX_LONG_EDGE, VL_MAX_LONG_EDGE), Image.Resampling.LANCZOS)
        quality = VL_JPEG_QUALITY
        b64 = ""
        for _ in range(6):
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            data = buf.getvalue()
            b64 = base64.b64encode(data).decode("utf-8")
            if len(b64) <= VL_MAX_B64_BYTES:
                log_msg(f"[视觉预处理] {len(raw)}B → {len(data)}B(jpeg q{quality} {img.size[0]}x{img.size[1]}) b64={len(b64)}B")
                return b64, "image/jpeg"
            # 超限：先把长边再压到 768，再逐级降质
            if max(img.size) > 768:
                img.thumbnail((768, 768), Image.Resampling.LANCZOS)
            quality = max(50, quality - 15)
        log_msg(f"[视觉预处理] 压缩后仍超限(b64={len(b64)}B)，放弃该图")
        return "", ""
    except Exception as e:
        log_msg(f"[视觉预处理失败] {e}")
        return "", ""


def _read_local_image_bytes(path: str):
    """读本地图片，带体积上限。返回 (原始字节, 失败原因)"""
    try:
        size = os.path.getsize(path)
    except OSError as e:
        return b"", f"读取大小失败: {e}"
    if size > VL_MAX_DOWNLOAD_BYTES:
        return b"", f"文件过大({size}B > {VL_MAX_DOWNLOAD_BYTES}B)"
    try:
        return io.open(path, "rb").read(), ""
    except Exception as e:
        return b"", f"读取异常: {e}"


def _http_get_image_bytes(url: str, timeout: float = 30):
    """流式下载图片，带体积上限。
    返回 (status_code, content_type, 原始字节, 失败原因)；失败时原始字节为 b""。"""
    try:
        resp = requests.get(url, timeout=timeout, headers=IMG_HEADERS, stream=True)
    except Exception as e:
        return 0, "", b"", str(e)
    with resp:
        status = resp.status_code
        ctype = (resp.headers.get("Content-Type") or "").lower()
        try:
            cl = int(resp.headers.get("Content-Length") or 0)
        except Exception:
            cl = 0
        if cl > VL_MAX_DOWNLOAD_BYTES:
            return status, ctype, b"", f"响应过大 Content-Length={cl}"
        chunks = []
        total = 0
        try:
            for chunk in resp.iter_content(64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > VL_MAX_DOWNLOAD_BYTES:
                    return status, ctype, b"", f"响应超过 {VL_MAX_DOWNLOAD_BYTES}B 上限"
                chunks.append(chunk)
        except Exception as e:
            return status, ctype, b"", f"读取响应体异常: {e}"
        return status, ctype, b"".join(chunks), ""


def download_image(url: str, file_id: str = "", local_path: str = "", fresh_url: str = ""):
    """下载图片并做预处理，返回 (base64, 内容类型)；失败返回 ("", "")。
    优先级：local_path（直接读本地）> fresh_url（新鲜 rkey）> url（原 URL）> NapCat 本地缓存。
    WS 操作需由调用方在 async 上下文里先完成（避免 deadlock），本函数不再自己调 WS。"""
    last_err = ""
    # 路径0：直接读给定的本地路径（最优先）
    if local_path and os.path.isfile(local_path):
        raw, err = _read_local_image_bytes(local_path)
        if raw and _looks_like_image(raw):
            b64, ct = preprocess_image_bytes(raw)
            if b64:
                log_msg(f"[图片下载成功] 本地路径 {local_path} {len(raw)}B {ct}")
                source_ledger.record("vision", "vision:download", True,
                                     content=f"本地 {len(raw)}B {ct}")
                return b64, ct
            last_err = "本地文件预处理失败"
        elif err:
            last_err = f"本地路径 {local_path} {err}"
            log_msg(f"[本地路径] {last_err}")
        else:
            last_err = f"本地文件不是图片: {local_path}"

    # 路径1：直接 HTTP 下载 —— 优先用 fresh_url（带新鲜 rkey），退而用原 url
    try_urls = []
    if fresh_url and fresh_url != url:
        try_urls.append(("新鲜rkey", fresh_url))
    if url:
        try_urls.append(("原URL", url))
    if not try_urls:
        log_msg("[图片下载失败] 无可用 URL")
        return "", ""

    for label, try_url in try_urls:
        for attempt in range(1, VL_DOWNLOAD_RETRY + 1):
            status, ctype, raw, err = _http_get_image_bytes(try_url)
            if err:
                last_err = f"{label} {err}"
                log_msg(f"[图片下载失败] {label} 第{attempt}次 {last_err} url={try_url[:150]}")
                if attempt < VL_DOWNLOAD_RETRY:
                    time.sleep(0.5 * attempt)
                continue
            log_msg(f"[图片下载] {label} 第{attempt}/{VL_DOWNLOAD_RETRY}次 status={status} "
                    f"type={ctype} bytes={len(raw)}")
            if status >= 400:
                try:
                    err_body = raw.decode("utf-8", errors="replace")[:200]
                except Exception:
                    err_body = raw[:80]
                last_err = f"{label} HTTP {status}: {err_body!r}"
                log_msg(f"[图片下载失败] {label} 第{attempt}次 {last_err}")
                if ("invalid rkey" in err_body or b"invalid rkey" in raw
                        or "download url has expired" in err_body
                        or b'"retcode"' in raw[:80]
                        or "application/json" in ctype):
                    log_msg(f"[图片下载] {label} 判定为不可恢复，跳过重试")
                    break
                continue
            if not _looks_like_image(raw):
                last_err = f"{label} 返回非图片：{raw[:80]!r}"
                log_msg(f"[图片下载失败] {label} 第{attempt}次 {last_err}")
                continue
            b64, ct = preprocess_image_bytes(raw)
            if b64:
                log_msg(f"[图片下载成功] {label} {try_url[:60]} {len(raw)}B {ct}")
                source_ledger.record("vision", "vision:download", True,
                                     content=f"{label} {len(raw)}B {ct}")
                return b64, ct
            last_err = "预处理失败"

    # 路径2：NapCat 本地缓存兜底
    if file_id:
        local_path = _find_napcat_local_file(file_id)
        if local_path:
            raw, err = _read_local_image_bytes(local_path)
            if raw and _looks_like_image(raw):
                b64, ct = preprocess_image_bytes(raw)
                if b64:
                    log_msg(f"[图片下载成功] NapCat本地 {local_path} {len(raw)}B {ct}")
                    source_ledger.record("vision", "vision:download", True,
                                         content=f"本地 {len(raw)}B {ct}")
                    return b64, ct
                last_err = f"本地文件预处理失败: {local_path}"
            elif err:
                last_err = f"本地文件 {local_path} {err}"
                log_msg(f"[图片下载失败] {last_err}")
            else:
                last_err = f"本地文件不是图片: {local_path}"
        else:
            log_msg(f"[图片兜底] 未找到 NapCat 本地缓存 file_id={file_id}")
            # WS get_file 已禁用（在主循环里调会 deadlock），由调用方先在 async 上下文里处理
            pass

    log_msg(f"[图片下载失败] 所有路径都失败：{last_err}")
    print(f"[图片下载失败] {last_err}", flush=True)
    source_ledger.record("vision", "vision:download", False, error=last_err)
    return "", ""


def _find_napcat_local_file(file_id: str) -> str:
    """在 NapCat 常见缓存目录里找 file_id 对应的本地文件。找不到返回 ""."""
    if not file_id:
        return ""
    file_name = file_id.replace("\\", "/").split("/")[-1]
    roots = [
        NAPCAT_DIR,
        os.path.join(NAPCAT_DIR, "cache"),
        os.path.join(NAPCAT_DIR, "data"),
        os.path.join(NAPCAT_DIR, "OneBot11"),
    ]
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        roots.append(os.path.join(local_app, "NapCat"))
    for root in roots:
        if not root or not os.path.exists(root):
            continue
        candidate = os.path.join(root, file_name)
        if os.path.isfile(candidate):
            return candidate
        try:
            for d in os.listdir(root):
                sub = os.path.join(root, d, file_name)
                if os.path.isfile(sub):
                    return sub
        except Exception:
            pass
    return ""


def recognize_image(image_url: str, prompt: str = "", file_id: str = "",
               fresh_url: str = "", local_path: str = "") -> str:
    """识别图片：默认走本地Ollama，可切换云端OpenAI兼容接口。
    fresh_url（带新鲜rkey的CDN URL）和 local_path（NapCat本地缓存）是 async 调用方预先准备好的，
    由它们绕过 download_image 里的 WS deadlock 风险。"""
    prompt = prompt or VL_PROMPT
    if VL_PROVIDER == "ollama":
        return recognize_image_ollama(image_url, prompt, file_id, fresh_url, local_path)
    return recognize_image_cloud(image_url, prompt, file_id, fresh_url, local_path)


# 视觉识别整条链路（下载/预处理/Ollama 推理）是同步阻塞的，必须放进线程池执行；
# 线程锁保证同一时刻只有一张图在跑（本地 Ollama 并发会互相拖慢），
# 即使外层超时取消，锁也在真实线程结束时才释放，不会让多张图叠跑。
_vl_thread_lock = threading.Lock()


def _recognize_image_serialized(*args) -> str:
    with _vl_thread_lock:
        return recognize_image(*args)


async def recognize_image_async(image_url: str, prompt: str = "", file_id: str = "",
                                fresh_url: str = "", local_path: str = "") -> str:
    """异步版 recognize_image：线程池执行 + 串行化 + 总耗时预算，供消息处理协程直接 await。
    不再阻塞事件循环（此前同步调用会卡住所有消息收发）。"""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_recognize_image_serialized,
                              image_url, prompt, file_id, fresh_url, local_path),
            timeout=VL_TOTAL_BUDGET)
    except asyncio.TimeoutError:
        log_msg(f"[图片识别] 超过总预算 {VL_TOTAL_BUDGET}s，放弃该图")
        source_ledger.record("vision", "vision:timeout", False,
                             error=f"超过总预算 {VL_TOTAL_BUDGET}s")
        return _vl_error_marker(f"识别超过 {VL_TOTAL_BUDGET} 秒未完成")


def _clean_vl_output(text: str) -> str:
    """清洗视觉模型输出：去掉 Markdown 标题/列表/引用/强调等标记，只留纯文本描述"""
    if not text:
        return ""
    out = []
    for line in text.splitlines():
        s = line.strip()
        s = re.sub(r'^#{1,6}\s*', '', s)
        s = re.sub(r'^>\s*', '', s)
        s = re.sub(r'^[-*+]\s+', '', s)
        s = re.sub(r'^\d+[.、)]\s*', '', s)
        s = s.replace('**', '').replace('__', '').replace('`', '')
        out.append(s)
    text = "\n".join(out)
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    return text


def _parse_vl_json(text: str) -> dict:
    """阶段三：从模型输出里提取 JSON 对象；失败返回 {}"""
    if not text:
        return {}
    s = text.strip()
    s = re.sub(r"^```[a-zA-Z]*\s*", "", s)      # 去掉 ```json 代码块前缀
    s = re.sub(r"```\s*$", "", s).strip()
    m = re.search(r"\{[\s\S]*\}", s)            # 抓第一个 {...}
    if not m:
        return {}
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _format_vl_log(obj: dict, raw_text: str) -> str:
    """阶段三：把结构化结果封装成注入主模型的标准日志行 [视觉输入日志]: {...}"""
    if obj:
        payload = {
            "type": (obj.get("type") or "other"),
            "content": obj.get("subject") or "",
            "action": obj.get("action") or "",
            "text_in_image": obj.get("text_in_image") or "",
        }
        return "[视觉输入日志]: " + json.dumps(payload, ensure_ascii=False)
    # 解析失败：回退为清洗后的纯文本描述
    clean = _clean_vl_output(raw_text or "")
    if not clean:
        return ""
    return "[视觉输入日志]: " + json.dumps(
        {"type": "other", "content": clean, "action": "", "text_in_image": ""}, ensure_ascii=False)


def _vl_error_marker(msg: str) -> str:
    """视觉识别失败时返回给模型的明确报错文本（不再是空串，避免模型对着空白硬编）"""
    clean = _clean_vl_output(msg or "未知错误")
    return "[视觉输入日志]: " + json.dumps(
        {"type": "error", "content": f"视觉识别失败：{clean}", "action": "",
         "text_in_image": ""}, ensure_ascii=False)


def _vl_json_from_thinking(text: str) -> dict:
    """兜底：从思考链里找最后一个可用视觉 JSON（思考型模型常把答案写在 thinking 里）"""
    if not text:
        return {}
    hits = list(re.finditer(r"\{[^{}]*\}", text))
    for m in reversed(hits):
        try:
            obj = json.loads(m.group(0))
        except Exception:
            continue
        if isinstance(obj, dict) and any(
                k in obj for k in ("subject", "type", "action", "text_in_image")):
            return obj
    return {}


def _recognize_ollama_b64(b64: str, prompt: str) -> str:
    """对已预处理的 base64 图调用 Ollama，返回结构化日志行；失败返回带报错的结构化日志行
    （阶段二：强约束系统提示词 + 阶段三：JSON 结构化）
    思考型模型（qwen3-vl）会先输出长思考链；上下文不足时 content 为空，
    因此这里加大 num_ctx，并在空返回时先从 thinking 兜底提取，仍无则重试。"""
    user_content = (prompt or "").strip() or VL_PROMPT
    payload = {
        "model": VL_MODEL,
        "messages": [
            {"role": "system", "content": VL_SCHEMA_SYSTEM},
            {"role": "user", "content": user_content, "images": [b64]},
        ],
        "stream": False,
        "options": {"temperature": 0.2, "num_ctx": VL_NUM_CTX},
    }
    attempts = max(1, VL_RETRY)
    last_err = "未知错误"
    deadline = time.time() + VL_TOTAL_BUDGET
    for attempt in range(1, attempts + 1):
        remaining = deadline - time.time()
        if remaining <= 5:
            last_err = f"总耗时超过预算 {VL_TOTAL_BUDGET}s"
            log_msg(f"[图片识别] {last_err}，停止重试")
            break
        if attempt > 1:
            backoff = min(3.0, 1.5 * (attempt - 1))   # 递增退避，避免立刻打到同一失败点
            if deadline - time.time() > backoff + 5:
                time.sleep(backoff)
        try:
            t0 = time.time()
            resp = requests.post(f"{OLLAMA_BASE}/api/chat", json=payload,
                                 timeout=max(5, min(VL_TIMEOUT, remaining)))
        except Exception as e:
            last_err = f"请求异常：{e}"
            log_msg(f"[图片识别] 第{attempt}/{attempts}次{last_err}")
            source_ledger.record("vision", "vision:ollama:/api/chat", False, error=last_err)
            continue
        if resp.status_code != 200:
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
            log_msg(f"[图片识别] 第{attempt}/{attempts}次 {last_err}")
            source_ledger.record("vision", "vision:ollama:/api/chat", False,
                                 error=last_err, http_status=resp.status_code)
            continue
        data = resp.json()
        msg = data.get("message") or {}
        raw = (msg.get("content") or "").strip()
        thinking = msg.get("thinking") or ""
        if not raw and thinking:
            obj_fb = _vl_json_from_thinking(thinking)
            if obj_fb:
                raw = json.dumps(obj_fb, ensure_ascii=False)
                log_msg(f"[图片识别] content 为空，已从思考链兜底提取"
                        f"（第{attempt}/{attempts}次 耗时{time.time()-t0:.1f}s）")
        if raw:
            obj = _parse_vl_json(raw)
            result = _format_vl_log(obj, raw)
            log_msg(f"[图片识别] 成功 耗时{time.time()-t0:.1f}s 结构化={bool(obj)}"
                    f" 重试{attempt - 1}次 结果={result[:200]}")
            source_ledger.record("vision", "vision:ollama:/api/chat", True,
                                 content=result, http_status=resp.status_code)
            return result
        last_err = (f"模型返回为空(done_reason={data.get('done_reason')}, "
                    f"thinking={len(thinking)}字)")
        log_msg(f"[图片识别] 第{attempt}/{attempts}次{last_err}")
        source_ledger.record("vision", "vision:ollama:/api/chat", False,
                             error=last_err, http_status=resp.status_code)
    return _vl_error_marker(f"本地模型连续{attempts}次未返回内容，最后一次：{last_err}")


def recognize_image_ollama(image_url: str, prompt: str, file_id: str = "",
                                     fresh_url: str = "", local_path: str = "") -> str:
    """下载 + 预处理后调用本地 Ollama 视觉模型"""
    if not VL_MODEL or not OLLAMA_BASE:
        log_msg("[图片识别] 未配置视觉模型（VL_MODEL/OLLAMA_BASE 为空）")
        source_ledger.record("vision", "vision:ollama:/api/chat", False,
                             error="未配置视觉模型（VL_MODEL/OLLAMA_BASE 为空）")
        return _vl_error_marker("本地视觉模型未配置")
    b64, _ct = download_image(image_url, file_id=file_id,
                                 fresh_url=fresh_url, local_path=local_path)
    if not b64:
        return _vl_error_marker("图片下载或预处理失败，详见来源账本 vision:download 记录")
    return _recognize_ollama_b64(b64, prompt)


def recognize_image_cloud(image_url: str, prompt: str, file_id: str = "",
                                    fresh_url: str = "", local_path: str = "") -> str:
    """调用云端OpenAI兼容视觉接口（备用）"""
    if not VL_API_KEY or not VL_API_URL or not VL_MODEL:
        source_ledger.record("vision", "vision:cloud", False, error="云端视觉接口未配置")
        return _vl_error_marker("云端视觉接口未配置")
    b64, content_type = download_image(image_url, file_id=file_id,
                                                fresh_url=fresh_url, local_path=local_path)
    if not b64:
        return _vl_error_marker("图片下载或预处理失败，详见来源账本 vision:download 记录")
    try:
        headers = {
            "Authorization": f"Bearer {VL_API_KEY}",
            "Content-Type": "application/json"
        }
        payload = {
            "model": VL_MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:{content_type};base64,{b64}"}},
                        {"type": "text", "text": prompt}
                    ]
                }
            ],
            "temperature": 0.3
        }
        resp = requests.post(VL_API_URL, headers=headers, json=payload, timeout=VL_TIMEOUT)
        if resp.status_code != 200:
            err = f"HTTP {resp.status_code}: {resp.text[:300]}"
            print(f"[云端图片识别失败] {err}", flush=True)
            source_ledger.record("vision", "vision:cloud", False,
                                 error=err, http_status=resp.status_code)
            return _vl_error_marker(f"云端模型 HTTP {resp.status_code}")
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        if not content:
            source_ledger.record("vision", "vision:cloud", False,
                                 error="云端模型返回内容为空", http_status=resp.status_code)
            return _vl_error_marker("云端模型返回内容为空")
        source_ledger.record("vision", "vision:cloud", True,
                             content=content, http_status=resp.status_code)
        return content
    except Exception as e:
        print(f"[云端图片识别失败] {e}", flush=True)
        source_ledger.record("vision", "vision:cloud", False, error=str(e))
        return _vl_error_marker(str(e))


def vision_enabled() -> bool:
    """图片识别是否可用（S4 批自 coc_pc_napcat.py 机械搬移，runtime/space.py 使用）"""
    if VL_PROVIDER == "ollama":
        return bool(VL_MODEL and OLLAMA_BASE)
    return bool(VL_API_KEY and VL_API_URL and VL_MODEL)
