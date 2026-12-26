# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""图像识别链路：图片段提取、下载与预处理、本地 / 云端识别。
图片段提取用 _ImgSeg 与 extract_image_segments；预处理为 EXIF 纠偏、去 alpha、缩放、转 JPEG；识别入口有 recognize_image_ollama、recognize_image_cloud、recognize_image 与线程池串行化的 recognize_image_async。
_refresh_img_url / _get_img_local / _try_get_file_via_ws 仍留在 coc_pc_napcat.py，它们依赖 call_api 的请求状态与协议端连接全局。"""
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

import source_ledger          # 来源记录：视觉识别等外部接口的成败记录（source_ledger.jsonl）

from .config import (
    GEMINI_KEYS, IMG_HEADERS, MODEL, NAPCAT_DIR, OLLAMA_BASE, VL_API_KEY,
    VL_API_URL, VL_DOWNLOAD_RETRY, VL_JPEG_QUALITY, VL_MAX_B64_BYTES,
    VL_MAX_DOWNLOAD_BYTES, VL_MAX_LONG_EDGE, VL_MODEL, VL_NUM_CTX,
    VL_PROMPT, VL_PROVIDER, VL_RETRY, VL_SCHEMA_SYSTEM,
    VL_TIMEOUT, VL_TOTAL_BUDGET,
)
from .llm import llm_post
from .logging_sec import log_msg


class _ImgSeg:
    """图片段：url 为 QQ CDN 地址，file_id 为 NapCat 本地缓存标识，两者兼有便于取图回退。"""
    __slots__ = ("url", "file_id")
    def __init__(self, url="", file_id=""):
        self.url = url
        self.file_id = file_id


def extract_image_segments(event):
    """从 NapCat 消息事件中提取图片段列表，每项含 url 与 file_id，按 (url, file_id) 去重。

    优先读结构化消息段；取不到时回退解析 raw_message 中的 CQ 码。
    """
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
    """按文件头魔数判断是否为真实图片，用于挡掉 CDN 返回的 JSON / HTML 错误页。"""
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
    """图像预处理：EXIF 纠偏、去 alpha、缩放到长边 VL_MAX_LONG_EDGE、转 JPEG 并限制体积。

    超限时先把长边压到 768，再逐级降质，最多 6 次。返回 (base64 字符串, content_type)；
    失败返回 ("", "")。
    """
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
    """读本地图片并检查体积上限，返回 (原始字节, 失败原因)。"""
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
    """流式下载图片，按 Content-Length 与累计字节双重检查体积上限。

    返回 (status_code, content_type, 原始字节, 失败原因)；失败时原始字节为 b""，
    status_code 为 0 表示请求本身未成功。
    """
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
    """按优先级取图并做预处理，返回 (base64, 内容类型)；失败返回 ("", "")。

    优先级：local_path（直接读本地）> fresh_url（新鲜 rkey）> url（原 URL）> NapCat 本地缓存。
    本函数不调用 WS：需要 WS 的操作须由调用方在 async 上下文中提前完成，避免死锁。
    """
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

    # 路径 1：HTTP 下载，优先使用 fresh_url（新 rkey），其次原 url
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

    # 路径 2：回退到 NapCat 本地缓存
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
    """在 NapCat 常见缓存目录中查找 file_id 对应的本地文件，找不到返回空串。"""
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
               fresh_url: str = "", local_path: str = "", save_meta: dict = None) -> str:
    """识别图片：main=主模型（多模态），ollama=本地 Ollama，openai=云端 OpenAI 兼容接口，
    返回注入主模型的日志行。

    fresh_url（带新鲜 rkey 的 CDN URL）与 local_path（NapCat 本地缓存）由 async 调用方提前
    准备好，用来避开 download_image 中的 WS 死锁风险；prompt 为空时用 VL_PROMPT。
    save_meta 非空时把这张图留档到收件箱（channel/sender/chat/name），供以后回读。"""
    prompt = prompt or VL_PROMPT
    if VL_PROVIDER == "main":
        return recognize_image_main(image_url, prompt, file_id, fresh_url, local_path, save_meta)
    if VL_PROVIDER == "ollama":
        return recognize_image_ollama(image_url, prompt, file_id, fresh_url, local_path)
    return recognize_image_cloud(image_url, prompt, file_id, fresh_url, local_path)


# 视觉识别链路（下载/预处理/Ollama 推理）同步阻塞，必须放入线程池执行；
# 线程锁保证同一时刻只有一张图在处理（本地 Ollama 并发会互相拖慢）；
# 外层超时取消时，锁仍在真实线程结束后才释放，避免多张图并行处理。
_vl_thread_lock = threading.Lock()


def _recognize_image_serialized(*args) -> str:
    with _vl_thread_lock:
        return recognize_image(*args)


async def recognize_image_async(image_url: str, prompt: str = "", file_id: str = "",
                                fresh_url: str = "", local_path: str = "",
                                save_meta: dict = None) -> str:
    """异步版 recognize_image：线程池执行、全局串行化，并受 VL_TOTAL_BUDGET 总耗时预算限制。

    供消息处理协程直接 await，不阻塞事件循环。超时返回错误标记文本，不抛异常。"""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_recognize_image_serialized,
                              image_url, prompt, file_id, fresh_url, local_path, save_meta),
            timeout=VL_TOTAL_BUDGET)
    except asyncio.TimeoutError:
        log_msg(f"[图片识别] 超过总预算 {VL_TOTAL_BUDGET}s，放弃该图")
        source_ledger.record("vision", "vision:timeout", False,
                             error=f"超过总预算 {VL_TOTAL_BUDGET}s")
        return _vl_error_marker(f"识别超过 {VL_TOTAL_BUDGET} 秒未完成")


def _clean_vl_output(text: str) -> str:
    """清洗视觉模型输出：去掉 Markdown 标题、列表、引用与强调标记，只保留纯文本描述。"""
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
    """从模型输出中提取第一个 JSON 对象，去掉代码块围栏；失败或结果不是对象时返回 {}。"""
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
    """把结构化结果封装成注入主模型的标准日志行 [视觉输入日志]: {...}。

    obj 为空时回退为清洗后的纯文本描述；连纯文本也为空则返回空串。
    """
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
    """构造视觉识别失败时返回给模型的报错文本，type 为 error；不返回空串，避免模型凭空作答。"""
    clean = _clean_vl_output(msg or "未知错误")
    return "[视觉输入日志]: " + json.dumps(
        {"type": "error", "content": f"视觉识别失败：{clean}", "action": "",
         "text_in_image": ""}, ensure_ascii=False)


def _vl_json_from_thinking(text: str) -> dict:
    """从思考链文本中倒序查找最后一个可解析的视觉 JSON；找不到返回 {}。"""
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
    """对已预处理的 base64 图调用本地 Ollama，返回注入主模型的日志行；失败返回带报错标记的日志行。

    使用强约束系统提示词并要求 JSON 结构化输出。思考型模型（如 qwen3-vl）先输出思考链，
    上下文不足时 content 可能为空，因此这里调大 num_ctx，content 为空时先从 thinking 提取，
    仍无内容则在 VL_TOTAL_BUDGET 预算内重试（递增退避）。
    """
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


def _main_model_ask(b64: str, system_prompt: str, user_text: str,
                    content_type: str = "image/jpeg") -> str:
    """把一张已预处理（base64）的图交给主模型（多模态），返回原始文本。
    allow_local=False：云端不可用时直接失败，绝不落本地纯文本模型（否则会编造画面）。"""
    if not GEMINI_KEYS:
        raise RuntimeError(
            "VL_PROVIDER=main 需要多模态主模型，但未配置 GEMINI_API_KEYS；"
            "请配置 Gemini key，或把 VL_PROVIDER 改为 ollama / openai。")
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": f"data:{content_type};base64,{b64}"}},
                {"type": "text", "text": user_text},
            ]},
        ],
        "temperature": 0.2,
        "stream": False,
    }
    data = llm_post(payload, timeout=VL_TIMEOUT, allow_local=False)
    return str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()


_VL_TAGS_SYSTEM = (
    "看这幅画，用简体中文给出 3-6 个日后能用来检索它的关键词（题材/主体/颜色/风格），"
    "不要写编号或文件名，不要写成整段画面描述。\n"
    "只输出一个 JSON 对象：{\"tags\":[\"...\"]}，不要任何多余文字、不要代码块。"
)


def tags_with_main(b64: str, hint: str = "", content_type: str = "image/jpeg") -> list:
    """让主模型看一张已预处理的图，只产出检索标签（不产出画面描述）。
    失败或模型不按格式返回时给空列表——调用方不要把失败文案写进索引/图元数据。"""
    if not b64:
        return []
    if not MODEL:
        log_msg("[主模型看图] 未配置主模型（MODEL 为空）")
        source_ledger.record("vision", "vision:main", False, error="未配置主模型（MODEL 为空）")
        return []
    user_text = (hint or "这幅画该用什么关键词检索？") + "\n（按系统要求返回 JSON。）"
    try:
        content = _main_model_ask(b64, _VL_TAGS_SYSTEM, user_text, content_type)
    except Exception as e:
        log_msg(f"[主模型看图] 失败：{str(e)[:160]}")
        source_ledger.record("vision", "vision:main", False, error=str(e)[:200])
        return []
    if not content:
        log_msg("[主模型看图] 返回内容为空")
        source_ledger.record("vision", "vision:main", False, error="返回内容为空")
        return []
    obj = _parse_vl_json(content)
    raw_tags = obj.get("tags")
    if not isinstance(raw_tags, list):
        # 没按 JSON 返回：按分隔符猜一行标签，猜不出就放弃
        guess = _clean_vl_output(content)
        raw_tags = [x for x in re.split(r"[、,，\s]+", guess) if x][:8] if guess else []
    tags = []
    for t in raw_tags:
        t = str(t).strip().lstrip("#").strip()
        if t and t not in tags:
            tags.append(t[:20])
    source_ledger.record("vision", "vision:main", True, content=("、".join(tags) or content)[:200])
    return tags[:6]


def _recognize_main_b64(b64: str, prompt: str, content_type: str = "image/jpeg") -> str:
    """用主模型识别一张图，输出与云/本地链路同构的结构化日志行"""
    try:
        content = _main_model_ask(b64, VL_SCHEMA_SYSTEM,
                                  (prompt or "").strip() or VL_PROMPT, content_type)
    except Exception as e:
        log_msg(f"[图片识别] 主模型失败：{str(e)[:160]}")
        source_ledger.record("vision", "vision:main", False, error=str(e)[:200])
        return _vl_error_marker(f"主模型识别失败：{str(e)[:120]}")
    if not content:
        source_ledger.record("vision", "vision:main", False, error="返回内容为空")
        return _vl_error_marker("主模型返回内容为空")
    obj = _parse_vl_json(content)
    result = _format_vl_log(obj, content)
    log_msg(f"[图片识别] 主模型成功 结构化={bool(obj)} 结果={result[:200]}")
    source_ledger.record("vision", "vision:main", True, content=result[:300])
    return result


def recognize_image_main(image_url: str, prompt: str, file_id: str = "",
                         fresh_url: str = "", local_path: str = "",
                         save_meta: dict = None) -> str:
    """下载 + 预处理后交给主模型识别（VL_PROVIDER="main"）"""
    if not MODEL:
        source_ledger.record("vision", "vision:main", False, error="未配置主模型（MODEL 为空）")
        return _vl_error_marker("主模型未配置")
    b64, ct = download_image(image_url, file_id=file_id,
                             fresh_url=fresh_url, local_path=local_path)
    if not b64:
        return _vl_error_marker("图片下载或预处理失败，详见来源账本 vision:download 记录")
    if save_meta is not None:
        try:
            from . import inbox
            inbox.save_image(base64.b64decode(b64),
                             channel=str(save_meta.get("channel", "")),
                             sender=str(save_meta.get("sender", "")),
                             chat=str(save_meta.get("chat", "")),
                             name=str(save_meta.get("name", "")))
        except Exception as e:
            log_msg(f"[收件箱] 聊天图留档失败: {e}")
    return _recognize_main_b64(b64, prompt, ct or "image/jpeg")


def recognize_image_ollama(image_url: str, prompt: str, file_id: str = "",
                                     fresh_url: str = "", local_path: str = "") -> str:
    """下载并按预处理链路处理图片，再调用本地 Ollama 视觉模型；未配置模型时返回错误标记。"""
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
    """调用云端 OpenAI 兼容视觉接口（备用链路）；配置缺失或下载失败时返回错误标记。"""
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
    """判断图片识别是否可用：按 VL_PROVIDER 检查对应链路所需的配置项是否齐全（main=主模型 MODEL）。"""
    if VL_PROVIDER == "main":
        # 主模型 MODEL 是纯文本 deepseek-chat；只有配了 Gemini（多模态）才算可用，
        # 否则图片请求会落到文本模型报错或编造画面
        return bool(MODEL) and bool(GEMINI_KEYS)
    if VL_PROVIDER == "ollama":
        return bool(VL_MODEL and OLLAMA_BASE)
    return bool(VL_API_KEY and VL_API_URL and VL_MODEL)
