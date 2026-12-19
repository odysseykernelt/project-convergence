# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""时间锚：折叠摘要与 L0 原文之间的时间索引。

L0_ledger.jsonl 实时落盘每轮原文且不删除，锚因此不过期；折叠时由代码（非 LLM）按批次
消息的 ts 生成 derived.ts_start/ts_end；read_ledger_span 按时间窗回读 L0 原文是摘要回到
原文的通道。锚声明可回读前先确认 L0 确有覆盖（TIERED_MEMORY 开启前的老消息有 ts 但无
L0 行，不标记为可回读）。索引按时间组织而非按 turn，不做静态树结构，查询即视图。
"""
import datetime
import json
import os
import re

from .config import BJ_TZ  # 与 config 同源，值等价于 timezone(timedelta(hours=8))

READ_SPAN_MAX_ROWS = 120          # 单次最多翻回行数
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
    return bj_from_ts(ts).strftime("%m-%d %H:%M")


def l0_span_has_rows(l0_path, ts_min, ts_max):
    """判断 L0 在 [ts_min, ts_max] 内是否真有行（锚核验，避免声明无法回读）。
    线性扫描，L0 为数千行量级。"""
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
    """折叠批次时间锚：由 chunk 消息的 ts 机械计算 [min,max]；L0 无覆盖时返回 None。
    纯机械事实，不经 LLM，避免摘要阶段编造锚。"""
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
    """按时间窗回读 L0 原文（read_ledger_span 工具本体，只读）。
    返回带把握度标注的原文行；行数与字符数双钳制。"""
    ts_from = _parse_ts_arg(from_str)
    if ts_from is None:
        return ("⚠️时间窗要给：'YYYY-MM-DD HH:MM' 或 'YYYY-MM-DD'，"
                "例如 read_ledger_span(from='2026-11-17 21:30', to='2026-11-17 22:30')。"
                "查不到时不要凭印象作答。")
    ts_to = _parse_ts_arg(to_str) if to_str else None
    if ts_to is None:
        d = bj_from_ts(ts_from)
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


# ---------- 时间树：全局索引 + 逐天目录 ----------
# 设计要点：
# - 索引为 L0 聚合的查询视图：不新增文件，缓存按天失效，只重建当天，历史不重算。
# - rolling 日行/月记（叙事层）按日期前缀并入目录；叙事内容与机器聚合分开存放，互不改写。
# - 今天在索引首行可见，作为相对时间词的参照（【当前时间】注入之外的另一处时间来源）。

def bj_from_ts(ts):
    """epoch 秒 → 北京时间 datetime（展示层统一 Asia/Shanghai；L0 存储的 ts 仍是 UTC 原值）。"""
    return datetime.datetime.fromtimestamp(float(ts), BJ_TZ)


def bj_now():
    """当前北京时间 datetime（展示层统一 Asia/Shanghai）。"""
    return datetime.datetime.now(BJ_TZ)


def _file_version(path):
    """文件版本指纹（mtime_ns:size）：进时间线缓存键，同日 L0 追加后缓存立即失效。"""
    try:
        st = os.stat(path)
    except (OSError, TypeError, ValueError):
        return ""
    return "%d:%d" % (st.st_mtime_ns, st.st_size)


_TL_CACHE = {"built": "", "path": "", "ver": "", "months": None, "days": None, "first": "", "last": ""}
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _parse_l0_ts(value):
    """L0 行时间戳解析：epoch 秒或 ISO 字符串（'Z' 后缀转 +00:00，无时区按北京时间）。
    解析失败返回 None（跳过该行，不计入覆盖）。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    if not isinstance(value, str):
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BJ_TZ)
    try:
        return dt.timestamp()
    except (OSError, OverflowError):
        return None


def build_timeline(l0_path):
    """全量聚合 L0 → 月/天两级目录。纯机械，不经 LLM；24k 行毫秒级。
    缓存键含日期、文件路径与文件版本（mtime_ns:size）：多 scope 库或空路径交替调用
    不会互串旧缓存，同一天内 L0 追加新消息后也会立即重建。"""
    today = bj_now().strftime("%Y-%m-%d")
    key_path = l0_path or ""
    key_ver = _file_version(l0_path)
    if (_TL_CACHE["built"] == today and _TL_CACHE["path"] == key_path
            and _TL_CACHE["ver"] == key_ver and _TL_CACHE["months"] is not None):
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
                ts = _parse_l0_ts(r.get("ts"))
                if ts is None:
                    continue
                try:
                    d = bj_from_ts(ts)
                except (ValueError, OSError, OverflowError):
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
    _TL_CACHE.update({"built": today, "path": key_path, "ver": key_ver,
                      "months": months, "days": days, "first": first, "last": last})
    return _TL_CACHE


def _rolling_lines(rolling_path):
    """读 rolling 日行与月记行（叙事层）。返回 (day_lines: {date: [行]}, month_diary: {YYYY-MM: 行})。"""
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


def _rolling_day_parts(s):
    """拆一条日行 → (date, slot, text)。slot 如「上午」，手写行为「上午·写」；
    解析不出时 date/slot 为空串，text 取原文。"""
    m = re.match(r"^·?\s*(\d{4}-\d{2}-\d{2})\s*([^｜]*)｜\s*(.*)$", s)
    if m:
        return m.group(1), m.group(2).strip(), m.group(3).strip()
    m2 = re.match(r"^·?\s*(\d{4}-\d{2}-\d{2})\s*(.*)$", s)
    if m2:
        return m2.group(1), "", m2.group(2).strip()
    return "", "", s


def timeline_skeleton(l0_path, rolling_path, today=None):
    """时间树索引注入文本（常驻，预算约 200 字）。
    首行说明覆盖范围、今天日期与 read_timeline/search_timeline 入口；
    今天的手写日行整行展示（含 ·写 行，不折叠）；本月此前每天一行；
    更早月份逐月一行（有话天数/行数/起止/月记摘句，月记未写时给出提示）。
    没有任何记录返回 ""。today 参数便于测试，缺省为北京时间今天。"""
    today = str(today or "").strip() or datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    tl = build_timeline(l0_path)
    months = tl["months"]
    days = tl["days"]
    day_lines, month_diary = _rolling_lines(rolling_path)
    all_days = sorted(set(days) | set(day_lines))
    all_days = [d for d in all_days if d <= today]
    if not all_days:
        return ""
    # 合并 L0 与 rolling 的月聚合（叙事层与流水层合并计数）
    month_data = {}
    for ds in all_days:
        ms = ds[:7]
        entry = month_data.setdefault(ms, {"days": set(), "msgs": 0, "first": ds, "last": ds})
        entry["days"].add(ds)
        entry["msgs"] += len(day_lines.get(ds, [])) + days.get(ds, {}).get("msgs", 0)
        entry["first"] = min(entry["first"], ds)
        entry["last"] = max(entry["last"], ds)
    out = [f"【时间树】你的记忆从 {all_days[0]} 起有记录，随时可翻——"
           f"read_timeline(\"YYYY-MM\") 看某月逐天目录，search_timeline(\"关键词\") 查关键词。今天是 {today}。"]
    # 今天：手写日行整行展示（不折叠）+ L0 条数
    today_rolling = day_lines.get(today, [])
    today_l0 = days.get(today, {}).get("msgs", 0)
    for line in today_rolling:
        _, _, text = _rolling_day_parts(line)
        out.append("· 今天｜" + (text or line))
    if today_l0:
        out.append(f"今天 L0：{today_l0} 条")
    cur_month = today[:7]
    # 本月今天之前的每天一行（日行条数为主，有 L0 则并列条数）
    for ds in all_days:
        if ds[:7] != cur_month or ds == today:
            continue
        n_roll = len(day_lines.get(ds, []))
        n_l0 = days.get(ds, {}).get("msgs", 0)
        if not n_roll and not n_l0:
            continue
        try:
            wd = WEEKDAY_CN[datetime.date.fromisoformat(ds).weekday()]
        except ValueError:
            wd = ""
        seg = f"· {ds[5:]}（{wd}）日行 {n_roll} 条"
        if n_l0:
            seg += f" · L0 {n_l0} 条"
        out.append(seg)
    # 更早月份逐月一行
    for ms in sorted(month_data):
        if ms >= cur_month:
            continue
        m = month_data[ms]
        diary = month_diary.get(ms, "")
        if diary:
            diary_note = "｜月记：" + re.sub(r"^·?\s*\d{4}-\d{2}\s*月记\s*｜\s*", "", diary)[:60]
        else:
            diary_note = "｜月记未写"
        out.append(f"· {ms}｜有话 {len(m['days'])} 天 · {m['msgs']} 行 · {m['first'][5:]}~{m['last'][5:]}{diary_note}")
    return "\n".join(out)


def _split_query_terms(query):
    """搜索词拆分：空格/中英逗号/顿号分隔，去空。"""
    parts = re.split(r"[\s,，、]+", str(query or "").strip())
    return [p for p in parts if p]


def search_timeline_hits(l0_path, rolling_path, query, start=None, end=None, limit=20):
    """跨 rolling 日行与 L0 事件的关键词搜索（大小写不敏感，多词全命中才算）。
    返回 hit 列表：{date, source, time_or_slot, text}，日期新→旧（同日 rolling 在前，
    按文件顺序）。start/end 'YYYY-MM-DD' 闭区间，按北京时间日期过滤。"""
    terms = [t.casefold() for t in _split_query_terms(query)]
    if not terms:
        return []
    start = str(start or "").strip()
    end = str(end or "").strip()
    limit = max(1, int(limit)) if str(limit).strip().lstrip("-").isdigit() else 20
    hits = []
    day_lines, _ = _rolling_lines(rolling_path)
    for ds in sorted(day_lines, reverse=True):
        if (start and ds < start) or (end and ds > end):
            continue
        for line in day_lines[ds]:
            _, slot, text = _rolling_day_parts(line)
            body = (text or line).casefold()
            if all(t in body for t in terms):
                hits.append({"date": ds, "source": "日行", "time_or_slot": slot,
                             "text": text or line})
    try:
        with open(l0_path, "r", encoding="utf-8") as f:
            rows = []
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                ts = _parse_l0_ts(r.get("ts"))
                if ts is None:
                    continue
                rows.append((ts, str(r.get("text") or r.get("content") or "")))
        for ts, text in reversed(rows):
            d = bj_from_ts(ts)
            ds = d.strftime("%Y-%m-%d")
            if (start and ds < start) or (end and ds > end):
                continue
            if text and all(t in text.casefold() for t in terms):
                hits.append({"date": ds, "source": "消息",
                             "time_or_slot": d.strftime("%H:%M"), "text": text})
    except OSError:
        pass
    hits.sort(key=lambda h: h["date"], reverse=True)
    return hits[:limit]


def search_timeline(l0_path, rolling_path, query, start=None, end=None, limit=20):
    """search_timeline 工具的文本输出：逐条 `· YYYY-MM-DD [日行|消息] 文本(≤120字)`；
    零命中返回空答复，不推断未命中的内容。"""
    hits = search_timeline_hits(l0_path, rolling_path, query, start=start, end=end, limit=limit)
    if not hits:
        return f"没有找到匹配「{query}」的记录（不要凭印象编）。"
    out = [f"【时间树搜索「{query}」】命中 {len(hits)} 条（日期新→旧）："]
    for h in hits:
        text = h["text"]
        if len(text) > 120:
            text = text[:120] + "…"
        head = f"· {h['date']}"
        if h["time_or_slot"]:
            head += " " + h["time_or_slot"]
        out.append(f"{head} [{h['source']}] {text}")
    return "\n".join(out)


def timeline_month_detail(l0_path, rolling_path, month):
    """read_timeline 主实现：某月逐天目录（日期/周几/行数/时段/rolling 日行摘句）。
    month='YYYY-MM'；空或非法取当月。返回文本（空月返回空答复）。
    上下文库可能没有 L0：该月只要 rolling 有日行（含 ·写 手写行）也照常出目录，
    月首行数按「L0 + rolling 日行」合并计，与 timeline_skeleton 使用同一套两层合并。"""
    tl = build_timeline(l0_path)
    today = datetime.datetime.now(BJ_TZ)
    month = str(month or "").strip() or today.strftime("%Y-%m")
    if not re.match(r"^\d{4}-\d{2}$", month):
        return f"【格式不对】month 要 'YYYY-MM'（如 '{today.strftime('%Y-%m')}'），收到：{month!r}"
    months = tl["months"]
    day_lines, month_diary = _rolling_lines(rolling_path)
    l0_days = {k: v for k, v in tl["days"].items() if k.startswith(month + "-")}
    roll_days = sorted(k for k in day_lines if k.startswith(month + "-"))
    mdays = months.get(month)
    if mdays is None and not roll_days:
        have = "、".join(sorted(months)) or "（无）"
        return f"【该月无记录】{month} 没有任何流水。有记录的月份：{have}。不许凭印象编。"
    all_days = sorted(set(l0_days) | set(roll_days))
    n_days = mdays["n_days"] if mdays else len(all_days)
    msgs = mdays["msgs"] if mdays else 0
    first_ds, last_ds = all_days[0], all_days[-1]
    if mdays:
        first_ds, last_ds = mdays["first"], mdays["last"]
    out = [f"【时间树·{month}】有话 {n_days} 天 · {msgs} 行"
           f"（{first_ds[5:]}~{last_ds[5:]}）逐天："]
    diary = month_diary.get(month, "")
    if diary:
        out.append("  本月月记：" + re.sub(r"^·?\s*\d{4}-\d{2}\s*月记\s*｜\s*", "", diary)[:150])
    n = 0
    for ds in all_days:
        dd = l0_days.get(ds) or {"msgs": 0, "slots": {}}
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
