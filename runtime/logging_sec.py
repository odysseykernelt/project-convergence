# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""日志写入与安全校验。
log_msg 写 bot.log（北京时间戳，超过上限轮转为 bot.log.1）；log_blocked / pass_security_gate 是最外层安全校验，非白名单事件只写独立异常日志，不进入模型上下文。
本模块需在主文件顶部导入，无导入顺序要求。"""
import os
import datetime
import json
import re
import threading

from .config import (BJ_TZ, LOG_FILE, LOG_MAX_BYTES, BLOCKED_LOG_PATH,
                     WHITELIST_QQS, ALLOWED_POST_TYPES, ALLOWED_MESSAGE_TYPES)
from .persona import render

__all__ = ["log_msg", "log_blocked", "pass_security_gate"]

# ---------- 日志文件 ----------
# LOG_FILE / LOG_MAX_BYTES 常量在 runtime.config
_LOG_WRITE_COUNT = 0                     # 每写若干行才做一次体积检查，避免频繁 stat
_LOG_LOCK = threading.Lock()

_RE_SECRET_MASK = re.compile(r"(access_key=)[^&\s'\"）】]+", re.IGNORECASE)

def _mask_secrets(msg: str) -> str:
    """把日志中的 access_key 片段替换成 ***（飞书长连接 URL 等场景）。

    只做替换，不改变其他内容；异常时原样返回，打码失败不阻断日志写入。
    """
    try:
        return _RE_SECRET_MASK.sub(r"\1***", msg)
    except Exception:
        return msg

def log_msg(msg: str):
    """写入一行日志（北京时间戳，占位符已渲染、凭据已打码）；超过上限自动轮转，避免无限增长。"""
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
                        os.replace(LOG_FILE, LOG_FILE + ".1")   # 仅保留一份历史文件
                except OSError:
                    pass
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


def log_blocked(reason: str, event) -> None:
    """把被拦截的消息或事件写入独立异常日志；内容不进入模型上下文。"""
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
    """统一安全校验：所有用户消息入口必须先过此函数，不通过返回 False。

    1) 校验链路类型（post_type / message_type），非白名单类型直接丢弃；
    2) 校验账号 ID，不在唯一合法账号集合内则终止处理。
    被拦截的内容只写异常日志，不进入后续管线与模型。
    """
    if not isinstance(event, dict):
        log_blocked("non_dict_event", event)
        return False
    post_type = event.get("post_type")
    # 非 message 事件（notice/request/meta_event 等）一律丢弃
    if post_type not in ALLOWED_POST_TYPES:
        log_blocked(f"non_message_post_type:{post_type}", event)
        return False
    msg_type = event.get("message_type")
    if msg_type not in ALLOWED_MESSAGE_TYPES:
        log_blocked(f"disallowed_message_type:{msg_type}", event)
        return False
    # 账号白名单校验
    user_id = event.get("user_id")
    try:
        uid = int(user_id) if user_id is not None else 0
    except (TypeError, ValueError):
        uid = 0
    if uid not in WHITELIST_QQS:
        log_blocked(f"non_whitelist_account:{uid}", event)
        return False
    return True
