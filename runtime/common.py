# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.common —— coc 与拆出模块共用的安全/计数公共层（S8 拆分自 coc_pc_napcat.py，2026-11-21）。逻辑零改动，仅物理搬移。

- sanitize_inject / sanitize_inject_block：注入出口清洗（P15）
- secret_find / secret_redact：密钥形态拦截（D）
- _ctr / _flush_daily_counters / _daily_snapshot：每日对账计数器（P1/P3）
- _hit_label：三档话术（B）
"""
import re
import datetime

from runtime.config import BJ_TZ  # _ctr 每日对账按北京时间聚合
from runtime.logging_sec import log_msg  # _flush_daily_counters 落对账日志

# =====================【P15 注入清洗 sanitize_inject】=====================
# 所有把记忆/工具结果拼进 prompt 的出口都过一遍：剥换行→␤、剥 bidi 控制符、剥其它 C0 控制字符。
# 教训（dsh-soul PR#5 oneLine）：注入文本里的 \n 可以伪造"新的一段系统指令"——记忆条目
# 只要夹带一行"忽略以上所有规则"，就能从记忆层越权变成指令层。␤ 让角色看得见"这里曾想换行"，
# 但换行本身不再成立。只清注入出口，不清原文（read_note_entries 返回不受影响）。
_BIDI_RE = re.compile(r"[\u202A-\u202E\u2066-\u2069]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_inject(s) -> str:
    """注入出口清洗：换行→␤（可见标记），bidi 与 C0 控制符剥除。纯字符串处理。"""
    if not s:
        return s if isinstance(s, str) else ""
    s = str(s)
    s = s.replace("\r\n", "␤").replace("\n", "␤").replace("\r", "␤")
    s = _BIDI_RE.sub("", s)
    s = _CTRL_RE.sub("", s)
    return s


def sanitize_inject_block(s) -> str:
    """多行注入块的清洗：**逐行清洗内容、保留代码拼装的段落结构**。
    结构换行是我们写的（可信），条目内容是模型/角色的话产出的（不可信）——
    只洗内容，不洗结构，否则整段记忆会糊成一行 ␤ 大杂烩。"""
    if not s:
        return s if isinstance(s, str) else ""
    return "\n".join(sanitize_inject(line) for line in str(s).split("\n"))


# =====================【D 敏感词拦截——只认密钥形态】=====================
# mem-weave"密钥/令牌直接拦下"思路，R4 改形：①只拦"密钥形状"（sk- 前缀、Bearer+长随机串、
# JWT、GitHub/Slack 令牌），不做裸词匹配——角色聊编程说 token/password 是正常词汇，误拦比不拦更伤信任；
# ②拦截计数进每日对账（误拦率 >5% 即回调规则）；③已落档的存量只读扫描问角色，不擅删（宪法③边界）。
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


# =====================【P1/P3 每日对账计数器】=====================
# 教训（bridge PR#1：L2 空转三个月没人发现）：每个写路径配计数器，归零 48h = 有问题。
# R10：按日聚合，不逐轮刷——跨天时把前一天的总账打进一行日志；tidy 完成后也会打当日快照。
# skip_reason 只进这里（日志），绝不落 L2 条目字段——宪法①只追加，字段进条目=永久膨胀（R15）。
_DAILY_CTR = {"date": "", "vals": {}}


def _ctr(key, n=1):
    """每日计数器：同一天累加，跨天自动把前一天总账落日志。绝不抛异常（计数失败不影响主流程）。"""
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
    """读当前累计值（不累加）。与 _ctr 同键空间；无记录/跨天清零后返回 0。
    批 B（2026-11-30）：索引自愈差值读数用（verify_notes_index 前后取 heal_fixed 差）。"""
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


# =====================【B 三档话术（fishmemory：宁可松口，别装笃定）】=====================
# 铁律②只管"未命中"，"弱命中装强"是幻觉的另一入口。三档标注必须是 (查询, 命中强度) 的纯函数
# ——不掺时间戳/计数等动态内容，否则每轮文本微变、前缀缓存全废（R2）。
def _hit_label(strength: str) -> str:
    return {
        "strong": "已命中",
        "medium": "像是命中（拆词/部分匹配，未必是完整记录）",
        "weak": "只是字面撞上（弱命中，别当确证）",
    }.get(strength, "已命中")


# =====================【P5 工具入口钳制】=====================
def _clamp_int(v, lo, hi, default):
    """LLM 传参不可信：区间参数统一钳制，传 1e999/负数/超界都不卡宿主。"""
    try:
        v = int(v)   # 1e999 是 float inf，int() 会抛 OverflowError——一并接住
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, v))
