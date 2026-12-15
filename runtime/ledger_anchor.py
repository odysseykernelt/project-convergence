# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""时间锚（L0 翻回通路）：折叠摘要 ↔ L0 流水账原文的时间树。

方案（2026-11-19，参考 billion-context 的 fold-anchor 思想，AGENT 特化）：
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

from .config import BJ_TZ  # #4 重复常量合并（2026-11-22）：与 config 同源，timezone(timedelta(hours=8)) 同值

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
                    role = "角色" if str(obj.get("role")) == "assistant" else "{{OWNER_PRONOUN}}"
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


# =====================【时间树（T1，2026-11-21）：全局显性骨架 + 逐天目录】=====================
# 方案：project-thought/timeline-tree-research.md §四 + §6b。设计要点：
# - 骨架 = L0 聚合的查询视图（零新文件，缓存按天失效——MemForest 纪律：只刷当天，不重算历史）
# - rolling 日行/月记（角色的叙事层）按日期前缀并进目录——叙事是角色的字，目录是机器聚合，两层不混写
# - 「今天」在骨架首行可见（【当前时间】注入已有，这里补"过去在哪"的地图）——相对时间词的锚

_TL_CACHE = {"built": "", "months": None, "days": None, "first": "", "last": ""}
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def build_timeline(l0_path):
    """全量聚合 L0 → 月/天两级目录。纯机械零 LLM；24k 行毫秒级，缓存按天失效。"""
    today = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    if _TL_CACHE["built"] == today and _TL_CACHE["months"] is not None:
        return _TL_CACHE
    months = {}
    days = {}
    first = last = ""
    try:
        with open(l0_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                ts = r.get("ts")
                try:
                    d = datetime.datetime.fromtimestamp(float(ts), BJ_TZ)
                except (TypeError, ValueError, OSError, OverflowError):
                    continue
                ds = d.strftime("%Y-%m-%d")
                ms = ds[:7]
                months.setdefault(ms, {"days": set(), "msgs": 0, "first": ds, "last": ds})
                months[ms]["msgs"] += 1
                months[ms]["days"].add(ds)
                if ds < months[ms]["first"]:
                    months[ms]["first"] = ds
                if ds > months[ms]["last"]:
                    months[ms]["last"] = ds
                dd = days.setdefault(ds, {"msgs": 0, "slots": {}})
                dd["msgs"] += 1
                slot = ("上午" if 5 <= d.hour < 12 else "下午" if 12 <= d.hour < 18
                        else "晚上" if 18 <= d.hour < 23 else "深夜")
                dd["slots"][slot] = dd["slots"].get(slot, 0) + 1
                if not first or ds < first:
                    first = ds
                if not last or ds > last:
                    last = ds
    except OSError:
        pass
    for v in months.values():
        v["n_days"] = len(v.pop("days"))
    _TL_CACHE.update({"built": today, "months": months, "days": days, "first": first, "last": last})
    return _TL_CACHE


def _rolling_lines(rolling_path):
    """读 rolling 日行/月记行（角色的叙事层）。返回 (day_lines: {date: [行]}, month_diary: {YYYY-MM: 行})。"""
    day_lines, month_diary = {}, {}
    try:
        with open(rolling_path, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                m_month = re.match(r"^·?\s*(\d{4}-\d{2})\s*月记\s*｜\s*(.*)$", s)
                if m_month:
                    month_diary[m_month.group(1)] = s
                    continue
                m_day = re.match(r"^·?\s*(\d{4}-\d{2}-\d{2})", s)
                if m_day:
                    day_lines.setdefault(m_day.group(1), []).append(s)
    except OSError:
        pass
    return day_lines, month_diary


def timeline_skeleton(l0_path, rolling_path):
    """月骨架注入文本（常驻，预算 ~200 字）：首行覆盖范围，逐月一行（有话天数/轮数/月记摘句）。"""
    tl = build_timeline(l0_path)
    months = tl["months"]
    if not months:
        return ""
    _, month_diary = _rolling_lines(rolling_path)
    today = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    out = [f"【时间树】你的记忆从 {tl['first']} 起有完整流水，随时可翻——"
           f"read_timeline(\"月份\") 看某月逐天目录，read_ledger_span(起,止) 翻某段原文。今天是 {today}。"]
    for ms in sorted(months):
        m = months[ms]
        diary = month_diary.get(ms, "")
        diary_note = ""
        if diary:
            diary_note = "｜月记：" + re.sub(r"^·?\s*\d{4}-\d{2}\s*月记\s*｜\s*", "", diary)[:60]
        elif ms < today[:7]:
            diary_note = "｜月记未写"
        out.append(f"· {ms}｜有话 {m['n_days']} 天 · {m['msgs']} 行 · {m['first'][5:]}~{m['last'][5:]}{diary_note}")
    return "\n".join(out)


def timeline_month_detail(l0_path, rolling_path, month):
    """read_timeline 主实现：某月逐天目录（日期/周几/行数/时段/rolling 日行摘句）。
    month='YYYY-MM'；空/非法 = 当月。返回文本（空月给诚实空答复）。"""
    tl = build_timeline(l0_path)
    today = datetime.datetime.now(BJ_TZ)
    month = str(month or "").strip() or today.strftime("%Y-%m")
    if not re.match(r"^\d{4}-\d{2}$", month):
        return f"【格式不对】month 要 'YYYY-MM'（如 '{today.strftime('%Y-%m')}'），收到：{month!r}"
    months = tl["months"]
    if month not in months:
        have = "、".join(sorted(months)) or "（无）"
        return f"【该月无记录】{month} 没有任何流水。有记录的月份：{have}。不许凭印象编。"
    day_lines, month_diary = _rolling_lines(rolling_path)
    mdays = months[month]
    out = [f"【时间树·{month}】有话 {mdays['n_days']} 天 · {mdays['msgs']} 行"
           f"（{mdays['first'][5:]}~{mdays['last'][5:]}）逐天："]
    diary = month_diary.get(month, "")
    if diary:
        out.append("  本月月记：" + re.sub(r"^·?\s*\d{4}-\d{2}\s*月记\s*｜\s*", "", diary)[:150])
    n = 0
    for ds in sorted(k for k in tl["days"] if k.startswith(month + "-")):
        dd = tl["days"][ds]
        try:
            wd = WEEKDAY_CN[datetime.date.fromisoformat(ds).weekday()]
        except ValueError:
            wd = ""
        slots = "/".join(f"{s}{c}" for s, c in sorted(dd["slots"].items(), key=lambda x: -x[1]))
        line = f"· {ds[5:]}（{wd}）{dd['msgs']}行 {slots}"
        di = day_lines.get(ds)
        if di:
            line += "｜日行：" + re.sub(r"^·?\s*\d{4}-\d{2}-\d{2}\s*", "", di[0])[:70]
        out.append(line)
        n += 1
    if n:
        out.append(f"（共 {n} 天。要看某天原文：read_ledger_span('{ds if n else month}-01', …) 逐窗翻）")
    return "\n".join(out)
