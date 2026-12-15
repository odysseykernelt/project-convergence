# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.tts —— TTS 纯合成（S2 批，自 coc_pc_napcat.py 机械搬移）。

- split_voice_text：AI 回复拆段（"话语"转语音，#动作#/【心里话】/(局外) 发文字）
- tts_text_to_mp3：edge-tts 合成 mp3（音色/语速/音调/音量取 TTS_CFG，失败自动重试）
- _cleanup_tts_cache：TTS 缓存清理（按时间过期 + 数量上限，默认每小时最多扫一次）
- TTS_CFG：音色配置 dict（coc 的 !tts/!音色 指令原地改写；dict 对象共享，改写即同步）

coc_pc_napcat.py 经
`from runtime.tts import split_voice_text, _cleanup_tts_cache, tts_text_to_mp3, TTS_CFG`
回接。依赖 OneBot 的发送侧（send_group_voice / send_private_voice /
send_reply_with_tts / _enqueue_pending_send）仍留 coc，其内部调用合成函数处
经上述 from-import 照常工作。edge_tts 可用性探测在 coc 顶部 import 区另有一份
（import 区不动），本模块自带同款 try/except。
纯机械搬移，逻辑零改动（拆分批红线）。
"""
import re
import os
import time
import random
import asyncio

from .config import TTS_TEMP_DIR          # TTS_TEMP_DIR（S2 迁入 config，锚 PROJECT_ROOT，值同项目根/tts_cache）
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
    """把 AI 回复拆成交替的 (kind, content) 段。
    kind: 'voice' 转语音, 'text' 发文字。
    规则：PC 模式四符号 —— "话语" 转语音，#动作#/【心里话】/(局外) 发文字；
          其余含实质文字（中日韩/字母数字）的段落转语音，纯颜文字/标点/URL 发文字。"""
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


# ========= TTS 缓存清理（按时间过期 + 数量上限，避免无限增长）=========
TTS_CACHE_MAX_AGE_SEC = 24 * 3600
TTS_CACHE_MAX_FILES = 200
_TTS_CLEAN_TS = 0.0


def _cleanup_tts_cache(max_age_sec: int = TTS_CACHE_MAX_AGE_SEC,
                       max_files: int = TTS_CACHE_MAX_FILES,
                       force: bool = False) -> int:
    """删除过期/超量的 TTS 缓存 mp3，返回删除数量。默认每小时最多扫描一次。"""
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
    """TTS 缓存目录确保存在。#5 导入期副作用治理（2026-11-22）：
    原 coc 导入期 os.makedirs(TTS_TEMP_DIR) 移到使用点，导入不再写盘。"""
    try:
        os.makedirs(TTS_TEMP_DIR, exist_ok=True)
    except OSError:
        pass


async def tts_text_to_mp3(text, max_retries=3):
    """edge-tts 合成 mp3，返回文件绝对路径。失败返回 None。
    音色/语速/音调/音量取 TTS_CFG，网络偶发失败时自动重试。"""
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
