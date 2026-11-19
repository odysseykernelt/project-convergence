# -*- coding: utf-8 -*-
"""时间锚（L0 翻回通路）：折叠摘要 ↔ L0 流水账原文的时间树。

方案（2026-11-19，参考 billion-context 的 fold-anchor 思想，本系统特化）：
- 原文永不删：L0_ledger.jsonl 每轮对话原文实时落盘（宪法②"文件没有生命周期"→ 锚永不过期）
- 折叠时由代码（非 LLM）机械生成批次时间锚 derived.ts_start/ts_end——LLM 只管摘要内容，锚是机械事实
- read_ledger_span 按时间窗翻 L0 原文——角色自发翻回的结构化路径：
  recall 到摘要（带「原文锚」）→ 沿锚翻原文
- 锚核验：锚声明"可翻"前先确认 L0 真有覆盖（TIERED_MEMORY 开启前的老消息有 ts 无 L0 行，不假装可翻）

与 billion-context 的刻意分歧：它按 turn 平面索引（服务于代码会话），这里按时间树
（角色的记忆按「那天我们…」组织，事件评测 Q14 实证）。树不做静态结构，
read_ledger_span / anchor_label 按需查询即视图。
"""
import datetime
import json
import os
import re

BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))

READ_SPAN_MAX_ROWS = 120          # 单次最多翻回行数（P5 钳制家族）
READ_SPAN_MAX_CHARS = 60000       # 单次翻回字符预算（对齐 MEM_FOLD_MAX_CHARS）


def _parse_ts_arg(s):
    """解析时间参数：'YYYY-MM-DD HH:MM[:SS]' / 'YYYY-MM-DD' / epoch 秒。返回 epoch float 或 None。纯函数。"""
    if s is None:
        return None
    s = str(s).strip()
    if not s:
        return None
    try:
        return float(s)          # epoch 秒（LLM 偶尔直接传数字）
    except ValueError:
        pass
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$", s)
    if not m:
        return None
    try:
        return datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                 int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0),
                                 tzinfo=BJ_TZ).timestamp()
    except ValueError:
        return None


def _fmt_ts(ts):
    return datetime.datetime.fromtimestamp(float(ts), BJ_TZ).strftime("%m-%d %H:%M")


def l0_span_has_rows(l0_path, ts_min, ts_max):
    """L0 在 [ts_min, ts_max] 内是否真有行（锚核验：不假装可翻）。线性扫，L0 数千行量级。"""
    if ts_min is None or ts_max is None or not os.path.exists(l0_path):
        return False
    try:
        with open(l0_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ts = float(json.loads(line).get("ts"))
                except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
                    continue
                if float(ts_min) - 1.0 <= ts <= float(ts_max) + 1.0:
                    return True
    except OSError:
        return False
    return False


def build_chunk_anchor(l0_path, chunk_msgs):
    """折叠批次时间锚：从 chunk 消息的 ts 机械算 [min,max]，L0 无覆盖→None（宁缺，不硬凑）。
    纯机械事实，LLM 不参与——杜绝 tidy 编造锚。"""
    ts_list = []
    for m in chunk_msgs or []:
        try:
            ts_list.append(float((m or {}).get("ts")))
        except (TypeError, ValueError):
            continue
    if not ts_list:
        return None
    ts_min, ts_max = min(ts_list), max(ts_list)
    if not l0_span_has_rows(l0_path, ts_min, ts_max):
        return None
    return {"ts_start": ts_min, "ts_end": ts_max}


def anchor_label(entry):
    """条目的锚显示串（渲染用）：有锚返回「原文锚 MM-DD HH:MM~MM-DD HH:MM…」，无锚返回 ''。"""
    derived = entry.get("derived") or {}
    ts1, ts2 = derived.get("ts_start"), derived.get("ts_end")
    if not (isinstance(ts1, (int, float)) and isinstance(ts2, (int, float))):
        return ""
    if float(ts1) == float(ts2):
        return f"（原文锚 {_fmt_ts(ts1)}）"
    return f"（原文锚 {_fmt_ts(ts1)}~{_fmt_ts(ts2)} → read_ledger_span 可按时间翻）"


def read_ledger_span(l0_path, from_str, to_str=None, limit=40):
    """按时间窗翻 L0 流水账原文（read_ledger_span 工具本体，只读）。
    返回带把握度标注的原文行；行数/字符双钳制（P5 家族）。"""
    ts_from = _parse_ts_arg(from_str)
    if ts_from is None:
        return ("⚠️时间窗要给：'YYYY-MM-DD HH:MM' 或 'YYYY-MM-DD'，"
                "例如 read_ledger_span(from='2026-11-17 21:30', to='2026-11-17 22:30')。"
                "查不到时不要凭印象作答。")
    ts_to = _parse_ts_arg(to_str) if to_str else None
    if ts_to is None:
        d = datetime.datetime.fromtimestamp(ts_from, BJ_TZ)
        ts_to = d.replace(hour=23, minute=59, second=59).timestamp()
    if ts_to < ts_from:
        ts_from, ts_to = ts_to, ts_from
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 40
    limit = max(1, min(limit, READ_SPAN_MAX_ROWS))
    if not os.path.exists(l0_path):
        return "（L0 流水账还不存在）"
    rows = []
    try:
        with open(l0_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    ts = float(obj.get("ts"))
                except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
                    continue
                if ts_from <= ts <= ts_to:
                    role = "角色" if str(obj.get("role")) == "assistant" else "用户"
                    rows.append((ts, role, str(obj.get("content") or "").replace("\n", "␤")))
    except OSError as e:
        return f"读取 L0 失败：{e}"
    if not rows:
        return (f"（时间窗 {_fmt_ts(ts_from)}~{_fmt_ts(ts_to)} 内 L0 没有记录——"
                "要么那时没聊过，要么超出 L0 覆盖期。不许凭印象作答，直接说不记得。）")
    total = len(rows)
    budget = READ_SPAN_MAX_CHARS
    shown = 0
    out = [f"【已按时间窗命中 {total} 行 · L0 原文】（{_fmt_ts(ts_from)}~{_fmt_ts(ts_to)}）"]
    for ts, role, c in rows[:limit]:
        head = f"[{_fmt_ts(ts)}] {role}: "
        room = budget - len(head)
        if room <= 0:
            break
        seg = c[:room]
        out.append(head + seg)
        budget -= len(head) + len(seg)
        shown += 1
    if total > shown:
        out.append(f"（共 {total} 行，已显示 {shown} 行——窗口太大就缩小时间范围）")
    return "\n".join(out)
