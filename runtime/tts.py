# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""TTS 合成：文本拆段、edge-tts 合成 mp3、缓存清理。
split_voice_text 决定哪些段转语音、哪些发文字；tts_text_to_mp3 按 TTS_CFG（音色 / 语速 / 音调 / 音量）合成，失败自动重试；_cleanup_tts_cache 按时间与数量清理缓存。
依赖 OneBot 的语音发送函数（send_group_voice / send_private_voice / send_reply_with_tts）仍留在 coc_pc_napcat.py，它们经本模块的合成函数取音频。"""
import re
import os
import time
import random
import asyncio

from .config import TTS_TEMP_DIR          # TTS_TEMP_DIR 定义在 runtime.config，值为项目根/tts_cache
from .logging_sec import log_msg

# edge-tts 可选导入（TTS 语音链路，未安装不影响主程序）
try:
    import edge_tts
    _EDGE_TTS_AVAILABLE = True
except ImportError:
    _EDGE_TTS_AVAILABLE = False

# voice: 音色名；rate: 语速(如 "-10%" 放慢)；pitch: 音调(如 "+5Hz"/"-10Hz")；volume: 音量(如 "+0%")
TTS_CFG = {"voice": "zh-CN-XiaoxiaoNeural", "rate": "-10%", "pitch": "+0Hz", "volume": "+0%"}


def split_voice_text(text):
    """把回复拆成交替的 (kind, content) 段，kind 为 'voice' 或 'text'。

    PC 模式按四种记号切分：引号内的话语转语音，#动作#、【心里话】、(局外) 发文字；
    其余段落含实质文字（中日韩字符、字母数字）时转语音，纯颜文字、标点或 URL 发文字。
    """
    if not text:
        return []
    pattern = re.compile(r'(#.*?#|【.*?】|（.*?）|".*?"|\(.*?\))', re.DOTALL)
    pieces = []
    last = 0
    for m in pattern.finditer(text):
        if m.start() > last:
            pieces.append(("auto", text[last:m.start()]))
        token = m.group(0)
        if token.startswith('"'):
            pieces.append(("voice", token[1:-1]))  # 去掉引号
        else:
            pieces.append(("text", token))
        last = m.end()
    if last < len(text):
        pieces.append(("auto", text[last:]))

    result = []
    for kind, content in pieces:
        content = content.strip()
        if not content:
            continue
        if kind == "auto":
            if re.search(r'[\u4e00-\u9fff\u3040-\u30ffA-Za-z0-9]', content):
                result.append(("voice", content))
            else:
                result.append(("text", content))
        else:
            result.append((kind, content))
    return result


# ---------- TTS 缓存清理（按时间过期 + 数量上限） ----------
TTS_CACHE_MAX_AGE_SEC = 24 * 3600
TTS_CACHE_MAX_FILES = 200
_TTS_CLEAN_TS = 0.0


def _cleanup_tts_cache(max_age_sec: int = TTS_CACHE_MAX_AGE_SEC,
                       max_files: int = TTS_CACHE_MAX_FILES,
                       force: bool = False) -> int:
    """删除过期与超量的 TTS 缓存 mp3，返回删除数量。默认每小时最多扫描一次。"""
    global _TTS_CLEAN_TS
    now = time.time()
    if not force and now - _TTS_CLEAN_TS < 3600:
        return 0
    _TTS_CLEAN_TS = now
    try:
        names = [n for n in os.listdir(TTS_TEMP_DIR) if n.endswith(".mp3")]
    except OSError:
        return 0
    expired, alive = [], []
    for n in names:
        p = os.path.join(TTS_TEMP_DIR, n)
        try:
            mt = os.path.getmtime(p)
        except OSError:
            continue
        if now - mt > max_age_sec:
            expired.append(p)
        else:
            alive.append((mt, p))
    removed = 0
    for p in expired:
        try:
            os.remove(p)
            removed += 1
        except OSError:
            pass
    if len(alive) > max_files:
        alive.sort()
        for _, p in alive[:len(alive) - max_files]:
            try:
                os.remove(p)
                removed += 1
            except OSError:
                pass
    if removed:
        log_msg(f"[TTS缓存] 已清理 {removed} 个过期缓存文件")
    return removed


def _ensure_tts_dir():
    """确保 TTS 缓存目录存在。目录创建放在使用点，导入本模块不写盘。"""
    try:
        os.makedirs(TTS_TEMP_DIR, exist_ok=True)
    except OSError:
        pass


async def tts_text_to_mp3(text, max_retries=3):
    """用 edge-tts 合成 mp3，返回文件绝对路径；失败返回 None。

    音色、语速、音调、音量取自 TTS_CFG，网络偶发失败时自动重试。
    """
    _ensure_tts_dir()
    if not _EDGE_TTS_AVAILABLE:
        log_msg("[TTS] edge-tts 未安装，跳过语音合成")
        return None
    text = (text or "").strip()
    if not text:
        return None
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            fname = f"tts_{int(time.time()*1000)}_{random.randint(1000,9999)}.mp3"
            fpath = os.path.join(TTS_TEMP_DIR, fname)
            communicate = edge_tts.Communicate(
                text, TTS_CFG["voice"],
                rate=TTS_CFG["rate"], pitch=TTS_CFG["pitch"], volume=TTS_CFG["volume"]
            )
            await asyncio.wait_for(communicate.save(fpath), timeout=30)
            if os.path.exists(fpath) and os.path.getsize(fpath) > 0:
                if attempt > 1:
                    log_msg(f"[TTS] 第{attempt}次重试成功")
                return fpath
            last_err = "生成文件为空"
        except asyncio.TimeoutError:
            last_err = "超时(30s)"
        except Exception as e:
            last_err = str(e)
        if attempt < max_retries:
            await asyncio.sleep(1.5 * attempt)  # 1.5s, 3s 退避
    log_msg(f"[TTS] 合成失败(已重试{max_retries}次): {last_err}")
    return None
