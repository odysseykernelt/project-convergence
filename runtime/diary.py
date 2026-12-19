# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""滚动日行槽位、月记、sessions.jsonl 原文留档与 recall_sessions 召回。"""

import asyncio
import datetime
import json
import os
import re
import uuid

from runtime.config import AGENT_MEMORY_DIR, BJ_TZ, MODEL  # BJ_TZ / AGENT_MEMORY_DIR / MODEL
from runtime.logging_sec import log_msg
from runtime.llm import llm_post
from runtime.webfetch import now_bj_str
from runtime.common import _ctr, _hit_label, _clamp_int, secret_redact  # secret_redact 供 _append_sessions_jsonl 脱敏使用
from runtime.state import get_qa_summary  # ：qa_summary 经 state hook 现取（load_state 会重绑定，from-import 会分叉）
from runtime.integrity import _integrity_seal_record  # _append_sessions_jsonl 落盘后用于追加哈希链

# ---------- qa_summary → 滚动槽位 + 会话目录 + 原文留档 ----------
# 结构：
#   · 滚动槽位：最近 14 天、每天最多三行「· YYYY-MM-DD 时段｜概要」，按 (日期,时段) 去重，
#     当天行滚动重写、隔天封行；单行软上限 QA_ROLLING_LINE_MAX 字（提示词约束，不硬截断），
#     注入按整行取舍、封顶 QA_ROLLING_MAX_CHARS 字（宁可少看几天也不截断单行）。
#   · 会话目录：qa_rolling.txt 保存全部历史日行，更早的靠 recall_memory 按关键词召回。
#   · 原文留档：sessions.jsonl 只追加，压缩前的原始对话整段落盘（verbatim 层，摘要丢的细节可回查）。
#   · 旧 blob 迁移：qa_summary.txt 冻结不动（legacy 回退时原路径原样可用）；其日行首次上线时
#     全部拷入 qa_rolling.txt 目录（每天一行天然可召回，冻结原件作 verbatim 备份）。
#   · 回退：QA_SUMMARY_MODE 改回 "legacy"，注入/压缩/!clear 全部恢复旧行为。
QA_SUMMARY_MODE = "rolling"   # "rolling"=新机制（默认）；"legacy"=旧 blob 全文注入（回退开关）
QA_ROLLING_FILE = os.path.join(AGENT_MEMORY_DIR, "qa_rolling.txt")
SESSIONS_JSONL = os.path.join(AGENT_MEMORY_DIR, "sessions.jsonl")
QA_ROLLING_DAYS = 14          # 滚动窗口天数（今天算第 1 天）
QA_ROLLING_MAX_CHARS = 4800   # 注入封顶字数（每天约 2~3 行 ×150 字，14 天可容纳大半）
QA_ROLLING_LINE_MAX = 180     # 单行软上限（提示词约束；注入侧不做硬截断，按整行取舍）
ROLLING_SLOTS = ("上午", "下午", "晚上", "深夜")   # 日行时段（去重键的第二段）


def _slot_of_hour(hour: int) -> str:
    """把小时映射到日行时段：日行按 (日期, 时段) 去重，不同时段不互相覆盖。"""
    if 5 <= hour < 12:
        return "上午"
    if 12 <= hour < 18:
        return "下午"
    if 18 <= hour < 23:
        return "晚上"
    return "深夜"


_qa_rolling_lines = []        # 内存缓存（启动后首次使用时加载）；recall_memory / summarize_qa_memory 经 `from runtime import diary` 读现值（重绑定防分叉）


def _rolling_line_date(line: str) -> str:
    """提取日行前缀里的日期（'· YYYY-MM-DD …'），无日期返回空串。"""
    m = re.match(r"·?\s*(\d{4}-\d{2}-\d{2})", line.strip())
    return m.group(1) if m else ""


def _load_qa_rolling(path=None) -> list:
    """加载滚动日行文件（全部历史日行）。全局模式下会把旧摘要的行并入目录。
    path=None 时读全局 QA_ROLLING_FILE（旧行为，含旧摘要迁移）；显式传 path 时只读
    该文件（上下文存储用，不触碰全局缓存、不做旧摘要迁移）。"""
    global _qa_rolling_lines
    lines = []
    target = QA_ROLLING_FILE if path is None else path
    try:
        if os.path.exists(target):
            with open(target, "r", encoding="utf-8") as f:
                lines = [l.rstrip("\n") for l in f if l.strip()]
    except OSError as e:
        print(f"[滚动槽位] 读取失败: {e}", flush=True)
    if path is not None:
        return lines
    if not lines and get_qa_summary().strip():
        # 旧摘要已是「· 日期｜正文」日行格式，全部拷入目录；qa_summary.txt 冻结不再更新
        lines = [l.strip() for l in get_qa_summary().strip().splitlines() if l.strip()]
        try:
            _save_qa_rolling(lines)
            log_msg(f"[迁移] 旧摘要 {len(lines)} 行并入滚动槽位目录；qa_summary.txt 冻结")
        except OSError as e:
            print(f"[迁移] 写入失败: {e}", flush=True)
    _qa_rolling_lines = lines
    return lines


def _save_qa_rolling(lines: list, path=None):
    """滚动日行文件落盘（原子替换；文件本身是全量日行，注入时才切窗口）。
    path=None 写全局 QA_ROLLING_FILE（旧行为）；显式 path 写指定文件（上下文存储用）。"""
    target = QA_ROLLING_FILE if path is None else path
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, target)


def _rolling_line_key(line: str) -> tuple:
    """去重键 (日期, 时段)：同一天不同时段可共存，同一时段被新行替换。
    无日期的行用原文作键，避免互相覆盖。
    手写行（append_manual_line）的时段位形如「上午·写#<8位id>」，正则把整个时段位
    （不含竖线与空白）捕获进键：id 唯一则键唯一，因此任何汇总/upsert/重写都不会
    合并或删除带唯一 id 的手写行；自动线的「上午」键去重逻辑不受影响。"""
    s = line.strip()
    m = re.match(r"·?\s*(\d{4}-\d{2}-\d{2})\s*([^｜\s]*)\s*｜", s)
    if m:
        return (m.group(1), m.group(2))
    m2 = re.match(r"·?\s*(\d{4}-\d{2}-\d{2})", s)
    if m2:
        return (m2.group(1), "")
    return ("", s)


def append_manual_line(rolling_path, text: str, date=None, slot=None, now=None) -> dict:
    """上下文版随手记：往指定 rolling 文件追加一条手写日行（不依赖全局路径与缓存）。
    行格式 `· YYYY-MM-DD <slot>·写#<8位hex>｜<text>`：时段位带唯一 id，
    _rolling_line_key 据此生成唯一键，同日同时段的两次手记各自保留（追加语义），
    自动线的去重与重写不会覆盖它。
    返回 {"line", "id", "replaced": False, "date", "slot"}。
    date 缺省为北京时间今天（展示层统一 Asia/Shanghai）；slot 缺省按 now（缺省当前时刻）
    的小时取时段。"""
    text = str(text or "").strip()
    if not text:
        raise ValueError("内容不能为空")
    if len(text) > 400:
        raise ValueError("单条随手记不能超过 400 字")
    moment = now if now is not None else datetime.datetime.now(BJ_TZ)
    if isinstance(moment, (int, float)):
        moment = datetime.datetime.fromtimestamp(moment, BJ_TZ)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=BJ_TZ)
    moment = moment.astimezone(BJ_TZ)
    if date is None:
        date = moment.strftime("%Y-%m-%d")
    date = str(date)
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise ValueError("date 要是 YYYY-MM-DD 格式")
    if slot is None:
        slot = _slot_of_hour(moment.hour)
    slot = str(slot)
    if slot not in ROLLING_SLOTS:
        raise ValueError("slot 要是 %s 之一" % "/".join(ROLLING_SLOTS))
    line_id = uuid.uuid4().hex[:8]
    line = f"· {date} {slot}·写#{line_id}｜{text}"
    lines = _load_qa_rolling(rolling_path)
    key = _rolling_line_key(line)
    kept = [l for l in lines if _rolling_line_key(l) != key]  # id 唯一 ⇒ 实际不会删到旧行
    kept.append(line)
    merged = sorted(kept, key=lambda l: (_rolling_line_date(l) == "", _rolling_line_date(l)))
    _save_qa_rolling(merged, rolling_path)
    return {"line": line, "id": line_id, "replaced": False, "date": date, "slot": slot}


# ---------- 月记：tidy 把上月日行串成一段月记 ----------
# 月记由模型生成（tidy 流水线的产物，与「当日概要」同一来源），机器只维护目录结构。
# 低频（每月至多一次）、幂等（已有即跳过）、失败静默。
# 月记行格式 '· YYYY-MM 月记｜…'：_rolling_line_key 用原文作键互不覆盖，_rolling_line_date
# 不匹配该格式（不进 14 天日行注入），时间树结构按前缀单独提取。

def _rolling_month_diary_state():
    """扫描 rolling 内存缓存 → (最大日行月, 已有月记集合, 该月日行列表)。"""
    last_m, diaries, lines = "", set(), []
    for l in _qa_rolling_lines:
        s = l.strip()
        m_month = re.match(r"^·?\s*(\d{4}-\d{2})\s*月记\s*｜", s)
        if m_month:
            diaries.add(m_month.group(1))
            continue
        m_day = re.match(r"^·?\s*(\d{4}-\d{2})-\d{2}", s)
        if m_day and m_day.group(1) > last_m:
            last_m = m_day.group(1)
    if last_m:
        pat = re.compile(r"^·?\s*" + re.escape(last_m) + r"-\d{2}")
        lines = [l.strip() for l in _qa_rolling_lines if pat.match(l.strip())]
    return last_m, diaries, lines


async def maybe_month_diary():
    """跨月后首次整理触发：把上月日行汇总成一段月记并追加进 rolling。
    触发条件：存在更早月份的日行、该月尚无月记、当前已跨入新月。失败静默，不阻塞 tidy。"""
    try:
        now_m = datetime.datetime.now(BJ_TZ).strftime("%Y-%m")
        last_m, diaries, lines = _rolling_month_diary_state()
        if not last_m or last_m >= now_m or last_m in diaries or not lines:
            return
        diary_prompt = (
            f"你是 {{AGENT_NAME}}.，正在睡眠整理。下面是你 {last_m} 年 {int(last_m[5:])} 月的日行"
            "（每天至多三行，当时你写的）。\n"
            "把它们串成一段「月记」：这个月你们经历了什么、什么变了、什么留下来了。"
            "第一人称「我/{{OWNER_PRONOUN}}」，100~180 字，一段纯文本——不要列表、不要 JSON、不要标题、不要时间戳。"
            "宁可短，不要为凑字数编细节。\n\n日行：\n" + "\n".join(lines)
        )

        def _call():
            return llm_post({
                "model": MODEL,
                "messages": [{"role": "user", "content": diary_prompt}],
                "temperature": 0.5,
            }, 120)

        resp = await asyncio.to_thread(_call)
        text = (((resp or {}).get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        text = re.sub(r"```[a-z]*\s*|\s*```", "", text).strip()
        if not text:
            _ctr("month_diary_fail")
            log_msg("[月记] 上月月记生成返回为空，跳过（下趟整理再试）")
            return
        _upsert_qa_rolling([f"· {last_m} 月记｜{text[:300]}"])
        _ctr("month_diary_written")
        log_msg(f"[月记] {last_m} 月记已写成（{len(text)} 字，进 rolling 与时间树骨架）")
    except Exception as e:
        _ctr("month_diary_fail")
        log_msg(f"[月记] 生成失败（静默，下趟整理再试）: {e}")


def _upsert_qa_rolling(new_lines: list):
    """合并新日行：同 (日期,时段) 的旧行被替换，其他行原样保留；无日期行排最后。"""
    global _qa_rolling_lines
    if not _qa_rolling_lines:
        _load_qa_rolling()
    keys = {_rolling_line_key(l) for l in new_lines if l.strip()}
    kept = [l for l in _qa_rolling_lines if _rolling_line_key(l) not in keys]
    merged = kept + [l.strip() for l in new_lines if l.strip()]
    merged.sort(key=lambda l: (_rolling_line_date(l) == "", _rolling_line_date(l)))
    _qa_rolling_lines = merged
    _save_qa_rolling(merged)


def _rolling_window_text() -> str:
    """注入用滚动窗口：最近 QA_ROLLING_DAYS 天的日行，字符数封顶 QA_ROLLING_MAX_CHARS。
    预算策略为整行取舍：从最新行往回装入，超出预算则整行舍弃，不做行内截断。
    被舍弃的行仍可用 recall_memory 召回。"""
    if not _qa_rolling_lines:
        _load_qa_rolling()
    today = datetime.datetime.now(BJ_TZ).date()
    rows = []
    for l in _qa_rolling_lines:
        d = _rolling_line_date(l)
        if d:
            try:
                if (today - datetime.date.fromisoformat(d)).days > QA_ROLLING_DAYS - 1:
                    continue
            except ValueError:
                pass
        rows.append(l)
    out, used = [], 0
    for l in reversed(rows):
        cost = len(l) + (1 if out else 0)
        if out and used + cost > QA_ROLLING_MAX_CHARS:
            break
        out.append(l)
        used += cost
    out.reverse()
    if len(out) < len(rows):
        _ctr("inj_roll_trimmed", len(rows) - len(out))   # 注入侧截断需可见（按日聚合）
        log_msg(f"[滚动槽位] 预算 {QA_ROLLING_MAX_CHARS} 字：注入最近 {len(out)} 行，"
                f"更早 {len(rows) - len(out)} 行靠 recall_memory 召回")
    return "\n".join(out)


def _append_sessions_jsonl(entries: list) -> str:
    """原文留档：压缩前的原始对话整段追加落盘（只追加，不修改已有行）。
    返回落档时间戳，供 L2 的 derived 锚回查该段原文。
    敏感词处理：本文件按整段落档，不能整段丢弃，改为逐条脱敏密钥形态串
    （替换为[已脱敏]），保留原文结构，替换处数计入对账。"""
    ts = now_bj_str()
    n_red = 0
    safe_entries = []
    for m in entries:
        if isinstance(m, dict):
            _c, _k = secret_redact(str(m.get("content", "")))
            if _k:
                m = dict(m)
                m["content"] = _c
                n_red += _k
        safe_entries.append(m)
    if n_red:
        _ctr("secret_redacted_sessions", n_red)
        log_msg(f"[敏感词] sessions 落档脱敏 {n_red} 处密钥形态字符串（原文结构保留）")
    try:
        with open(SESSIONS_JSONL, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "archived_at": ts,
                "count": len(entries),
                "entries": safe_entries,
            }, ensure_ascii=False) + "\n")
        _integrity_seal_record("sessions.jsonl")   # 追加后写入哈希链记录
    except OSError as e:
        print(f"[留档] sessions.jsonl 写入失败: {e}", flush=True)
    return ts


def _recall_terms(query: str) -> list:
    """召回的用词切分：整句 + 按标点或空白切开的子词（≥2 字），去重保序。
    整句放在首位以保证精确匹配优先；「昵称多少」整句在原文中不命中，但子词
    「昵称」可以命中。"""
    q = (query or "").strip()
    if not q:
        return []
    terms, seen = [q], {q}
    for part in re.split(r"[，,。．.？?！!、；;：:\s()\[\]「」『』\"'“”]+", q):
        p = part.strip()
        if len(p) >= 2 and p not in seen:
            terms.append(p)
            seen.add(p)
    return terms


def recall_sessions(query: str, limit: int = 10) -> str:
    """按关键词检索原始对话留档（sessions.jsonl，压缩前的逐字原文）。
    用于查摘要丢掉的细节，或核对待审记忆的原文。
    三层召回：① 整句精确匹配 ② 拆词 OR 计分 ③ 全未命中时返回相邻内容提示。
    每条命中截断 300 字，默认最多列 10 条（相关度优先，同分时最新在前）。
    limit 在入口钳制；命中质量分三档：整句完整包含记为已命中，仅拆词命中记为疑似命中。"""
    query = (query or "").strip()
    if not query:
        return "（要传关键词，比如 recall_sessions('眼睛颜色')；关键词短一点命中率更高）"
    if not os.path.exists(SESSIONS_JSONL):
        return "（原始对话留档还不存在）"
    # 入口钳制：模型传参不可信（1e999、负数、超界一律夹回区间）
    limit = _clamp_int(limit, 1, 30, 10)
    terms = _recall_terms(query)
    hits = []           # (score, archived_at, role, content)
    all_entries = []    # (archived_at, role, content) 相邻提示用
    try:
        with open(SESSIONS_JSONL, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    seg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                _at = str(seg.get("archived_at", "?"))
                for m in (seg.get("entries") or []):
                    if not isinstance(m, dict):
                        continue
                    c = str(m.get("content", ""))
                    all_entries.append((_at, m.get("role", "?"), c))
                    score = sum(1 for t in terms if t in c)
                    if score:
                        hits.append((score, _at, m.get("role", "?"), c))
    except OSError as e:
        return f"（读取留档失败：{e}）"
    if not hits:
        # ③ 相邻提示：按二字组重合度找最接近的几条，供使用方换词参考，不可当作正文引用
        grams = {query[i:i + 2] for i in range(len(query) - 1)} if len(query) >= 2 else set()
        near = []
        for _at, _role, c in all_entries:
            ov = sum(1 for g in grams if g in c)
            if ov:
                near.append((ov, _at, _role, c))
        near.sort(key=lambda x: -x[0])
        out = [f'【未命中 · 原始对话】query="{query}" 在留档里没有匹配。']
        if near:
            out.append("关键词一个都不沾，但下面几条内容上最接近（只是联想线索，不是答案，别当原文引用）：")
            for _ov, _at, _role, c in near[:3]:
                out.append(f"[{_at}] {_role}: {c[:120]}")
        out.append("换一个更具体的短词再试；如果仍没有，说明这段对话发生在留档机制启用之前——"
                   "不要凭印象作答，直接说记不清。")
        return "\n".join(out)
    hits.sort(key=lambda x: -x[0])            # 相关度优先
    top = hits[:limit]
    # 整句完整包含 = 强命中；仅拆词命中 = 中档「像是命中」（纯函数标注）
    strong_cnt = sum(1 for s, _at, _role, c in top if query in c)
    if strong_cnt == len(top):
        _label = _hit_label("strong")
    elif strong_cnt > 0:
        _label = _hit_label("medium") + "（部分条目完整包含）"
    else:
        _label = _hit_label("medium")
    out = [f"【{_label} {len(hits)} 条 · 原始对话】（按相关度排序）"]
    for _score, _at, _role, c in top:
        out.append(f"[{_at}] {_role}: {c[:300]}")
    if len(hits) > len(top):
        out.append(f"（共 {len(hits)} 条命中，只列相关度最高的 {len(top)} 条）")
    return "\n".join(out)


def _sessions_segment_by_anchor(archived_at: str, max_chars: int = 600) -> str:
    """按 derived 锚（落档时间戳）取回该段原始对话，供重审对照原文。找不到返回空串。"""
    if not archived_at:
        return ""
    try:
        if not os.path.exists(SESSIONS_JSONL):
            return ""
        with open(SESSIONS_JSONL, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or archived_at not in line:
                    continue
                try:
                    seg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if seg.get("archived_at") != archived_at:
                    continue
                texts = [f"{m.get('role')}: {m.get('content', '')}"
                         for m in (seg.get("entries") or []) if isinstance(m, dict)]
                return " / ".join(texts)[:max_chars]
    except OSError:
        return ""
    return ""
