# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.logging_sec —— 日志写入 + 安全闸门（B2 批，自 coc_pc_napcat.py 机械搬移）。

- log_msg：写 bot.log（北京时间戳，超 5MB 自动轮转为 bot.log.1）
- log_blocked / pass_security_gate：最外层安全闸门，非白名单事件只写
  AGENT_Security\\blocked.log，绝不进入模型上下文。

coc_pc_napcat.py 经 `from runtime.logging_sec import log_msg, pass_security_gate`
回接；本模块需在主文件顶部导入（日志随写随用，无顺序敏感）。
"""
import os
import datetime
import json
import re
import threading

from .config import (BJ_TZ, LOG_FILE, LOG_MAX_BYTES, BLOCKED_LOG_PATH,
                     WHITELIST_QQS, ALLOWED_POST_TYPES, ALLOWED_MESSAGE_TYPES)
from .persona import render

__all__ = ["log_msg", "log_blocked", "pass_security_gate"]

# =====================【日志文件】=====================
# LOG_FILE / LOG_MAX_BYTES 常量在 runtime.config
_LOG_WRITE_COUNT = 0                     # 每写若干行才做一次体积检查，避免频繁 stat
_LOG_LOCK = threading.Lock()

_RE_SECRET_MASK = re.compile(r"(access_key=)[^&\s'\"）】]+", re.IGNORECASE)

def _mask_secrets(msg: str) -> str:
    """N0-d（2026-11-25）：bot.log 凭据打码——飞书长连接 URL 等场景的 access_key 片段
    写进日志前替换成 ***。只打码不改语义；异常时原样返回（打码绝不挡日志）。"""
    try:
        return _RE_SECRET_MASK.sub(r"\1***", msg)
    except Exception:
        return msg

def log_msg(msg: str):
    """写入日志文件（时间为北京时间）；超过上限自动轮转，避免无限增长"""
    global _LOG_WRITE_COUNT
    ts = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {_mask_secrets(render(str(msg)))}"
    print(line, flush=True)
    try:
        with _LOG_LOCK:
            _LOG_WRITE_COUNT += 1
            if _LOG_WRITE_COUNT >= 200:
                _LOG_WRITE_COUNT = 0
                try:
                    if os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
                        os.replace(LOG_FILE, LOG_FILE + ".1")   # 只保留一份旧档
                except OSError:
                    pass
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


def log_blocked(reason: str, event) -> None:
    """将被拦截的消息/事件写入独立异常日志（绝不进入模型上下文）"""
    ts = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        raw = json.dumps(event, ensure_ascii=False, default=str) if event is not None else "null"
    except Exception:
        raw = str(event)
    line = f"[{ts}] [BLOCKED] reason={reason} event={raw[:2000]}\n"
    try:
        with open(BLOCKED_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def pass_security_gate(event) -> bool:
    """统一安全闸门：所有用户消息入口必须先过此关。
    1) 先确认链路类型（post_type / message_type）；非白名单类型直接丢弃。
    2) 再比对账号ID；不匹配唯一合法账号则终止处理。
    被拦截的内容只写异常日志，绝不进入后续管线/模型。"""
    if not isinstance(event, dict):
        log_blocked("non_dict_event", event)
        return False
    post_type = event.get("post_type")
    # 需求2：非 message 事件（notice/request/meta_event 等）一律丢弃
    if post_type not in ALLOWED_POST_TYPES:
        log_blocked(f"non_message_post_type:{post_type}", event)
        return False
    msg_type = event.get("message_type")
    if msg_type not in ALLOWED_MESSAGE_TYPES:
        log_blocked(f"disallowed_message_type:{msg_type}", event)
        return False
    # 需求1：账号白名单校验
    user_id = event.get("user_id")
    try:
        uid = int(user_id) if user_id is not None else 0
    except (TypeError, ValueError):
        uid = 0
    if uid not in WHITELIST_QQS:
        log_blocked(f"non_whitelist_account:{uid}", event)
        return False
    return True
