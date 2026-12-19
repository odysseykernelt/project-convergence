# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.common —— 各模块共用的文本清洗、密钥检测与计数公共层。

包含注入文本清洗（sanitize_inject / sanitize_inject_block）、密钥形态检测与脱敏
（secret_find / secret_redact）、每日计数器（_ctr / _flush_daily_counters /
_daily_snapshot）、命中强度话术（_hit_label）与区间参数钳制（_clamp_int）。
"""
import re
import datetime

from runtime.config import BJ_TZ  # 每日计数器按北京时间切日
from runtime.logging_sec import log_msg  # 每日计数器写入日志

# ---------- 注入清洗 ----------
# 所有拼接进提示词的记忆与工具结果都经过这里：换行替换为 ␤，去掉 bidi 与 C0 控制字符。
# 换行可让注入文本伪造新的指令段落，替换后换行不再生效；只清洗注入出口，不改原文。
_BIDI_RE = re.compile(r"[\u202A-\u202E\u2066-\u2069]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_inject(s) -> str:
    """清洗注入文本：换行替换为可见标记 ␤，剥除 bidi 与 C0 控制字符。空值返回空串。"""
    if not s:
        return s if isinstance(s, str) else ""
    s = str(s)
    s = s.replace("\r\n", "␤").replace("\n", "␤").replace("\r", "␤")
    s = _BIDI_RE.sub("", s)
    s = _CTRL_RE.sub("", s)
    return s


def sanitize_inject_block(s) -> str:
    """清洗多行注入块：逐行清洗内容，保留调用方拼装的段落结构。

    段落换行由调用方代码生成，条目内容来自模型输出；只清洗内容，否则整段会被压成一行 ␤。"""
    if not s:
        return s if isinstance(s, str) else ""
    return "\n".join(sanitize_inject(line) for line in str(s).split("\n"))


# ---------- 密钥形态拦截 ----------
# 只匹配已知密钥格式（sk- 前缀、Bearer、JWT、GitHub、Slack），不做裸词匹配，
# 避免误拦正常的技术讨论；命中次数计入每日计数器。
_SECRET_PATTERNS = [
    ("sk密钥", re.compile(r"sk-[A-Za-z0-9_-]{16,}")),
    ("Bearer令牌", re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    ("JWT", re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("GitHub令牌", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("Slack令牌", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
]


def secret_find(text):
    """密钥形态检测。命中返回 (形态名, match)，未命中 (None, None)。"""
    t = str(text or "")
    for name, pat in _SECRET_PATTERNS:
        m = pat.search(t)
        if m:
            return name, m
    return None, None


def secret_redact(text):
    """把文本里的密钥形态串替换为 [已脱敏]，返回 (新文本, 替换处数)。"""
    t = str(text or "")
    n = 0
    for _name, pat in _SECRET_PATTERNS:
        t, k = pat.subn("[已脱敏]", t)
        n += k
    return t, n


# ---------- 每日计数器 ----------
# 每个写路径一个计数器，便于发现长期空转；按日聚合，跨天时把前一天汇总写入一行日志。
# skip_reason 只写日志，不写入 L2 条目，避免条目字段持续膨胀。
_DAILY_CTR = {"date": "", "vals": {}}


def _ctr(key, n=1):
    """每日计数器：同一天累加，跨天时把前一天汇总写入一行日志。不抛异常，计数失败不影响主流程。"""
    try:
        today = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
        if _DAILY_CTR["date"] != today:
            _flush_daily_counters()
            _DAILY_CTR["date"] = today
            _DAILY_CTR["vals"] = {}
        _DAILY_CTR["vals"][key] = _DAILY_CTR["vals"].get(key, 0) + int(n)
    except Exception:
        pass


def _ctr_get(key):
    """读取当前累计值，不累加。与 _ctr 共用键空间；无记录或跨天清零后返回 0。
    索引自愈用它取前后差值（verify_notes_index 前后读 heal_fixed）。"""
    try:
        return int(_DAILY_CTR["vals"].get(key, 0))
    except Exception:
        return 0


def _flush_daily_counters():
    d, vals = _DAILY_CTR["date"], _DAILY_CTR["vals"]
    if d and vals:
        try:
            log_msg("[对账·" + d + "] " + " ".join(f"{k}={v}" for k, v in sorted(vals.items())))
        except Exception:
            pass


def _daily_snapshot() -> str:
    vals = _DAILY_CTR["vals"]
    return " ".join(f"{k}={v}" for k, v in sorted(vals.items())) if vals else "（今日暂无计数）"


# ---------- 命中强度标注 ----------
# 强度只由查询与匹配结果决定，不掺时间戳、计数等动态内容，
# 保证同一查询的文本稳定，不影响前缀缓存。
def _hit_label(strength: str) -> str:
    return {
        "strong": "已命中",
        "medium": "像是命中（拆词/部分匹配，未必是完整记录）",
        "weak": "只是字面撞上（弱命中，别当确证）",
    }.get(strength, "已命中")


# ---------- 工具参数钳制 ----------
def _clamp_int(v, lo, hi, default):
    """钳制区间参数：非整数或超界值（如 1e999、负数）回落到 default 或区间边界。"""
    try:
        v = int(v)   # 1e999 为 inf 时 int() 抛 OverflowError，与类型错误一并捕获
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, v))
