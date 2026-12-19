# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.notes —— 私人笔记 agent_notes.md、重要事件与索引驱动阅读。

包含笔记本体读写与批注、两层目录（时期/事件）与关键词召回、索引漂移检测与重建、
被动浮现片段，以及按 store_dir 隔离的 scope 库笔记接口。"""

from runtime.config import BJ_TZ, DEVELOPER_QQ, MODEL, DATA_ROOT  # BJ_TZ / DEVELOPER_QQ / MODEL / 数据根
from runtime.logging_sec import log_msg
from runtime.llm import llm_post
from runtime.state import get_ws, get_loop
from runtime.webfetch import _external_urls_in_turn  # 与 coc 共享同一 set 对象
from runtime.common import sanitize_inject, _ctr, _ctr_get, _hit_label, secret_find, _clamp_int  # annotate_note 入口钳制；_ctr_get 读取自愈计数差值
from runtime.integrity import _integrity_seal_record  # 索引落盘后写入哈希链，纳入完整性检查
from runtime import conv_core  # 笔记条目 ID（nb_ + 至少10位十六进制，由 convergence 内核 new_id 生成）

import asyncio
import datetime
import hashlib  # _IndexedTextFile._anchor_of_norm 用 sha1 条目锚哈希
import json
import os
import re
import tempfile

# ---------- 私人笔记 agent_notes.md ----------
# 独立于记忆系统的私人笔记文件，路径锚定数据根目录（默认即代码目录）。
#   约束（任何维护者/脚本都不得违反）：
#   1. 每次回复前读取全文，读完再答（注入 QA 系统提示词）。
#   2. 写入一律追加，不覆盖、不重排已有内容。
#   3. 【!clear / !清空 清对话记录】【记忆总结压缩 summarize_qa_memory】【服务重启】
#      都不得触碰、清空、重排或删除本文件。它与 bot_state.json 完全解耦。
#   4. 本文件不参与任何自动清理；只有部署者本人确认后才可手动压缩。
#   5. 行数超过 NOTES_COMPRESS_THRESHOLD 时仅提醒部署者手动压缩，不自动清理。
# 重要事件（原 COSA IMPORTANTE.txt）已合并为本文件的「第二部分」，旧 txt 原样留档。
NOTES_FILE = os.path.join(DATA_ROOT, "agent_notes.md")  # 数据文件锚 DATA_ROOT（默认即代码目录）
NOTES_INDEX_FILE = os.path.splitext(NOTES_FILE)[0] + ".index.json"  # 索引文件路径（与笔记同目录，不在 agent_memory/ 下）
TXT_FULL_READ_MAX_CHARS = 40000  # 整本全文读取时单次返回上限（字），超出只返回最近部分
NOTES_COMPRESS_THRESHOLD = 300   # 超过该行数时提醒部署者手动压缩（不自动清理）
_notes_last_remind_lines = 0     # 上次提醒时的行数，避免每次都重复提醒
# 目录注入形态："period"=按 月+主题 聚合的时期层（默认）；
# 异常时可改回 "event" 恢复全量事件目录（保留为回退开关）。
NOTES_CATALOG_MODE = "period"

# 时期展开查询：'YYYY-MM'（整月）或 'YYYY-MM·主题' / 'YYYY-MM 主题'（带主题）。
# 注意 'YYYY-MM-DD' 完整日期不匹配（走关键词召回），避免误吞日期查询。
_PERIOD_QUERY_RE = re.compile(r"^(\d{4}-\d{2})$|^(\d{4}-\d{2})\s*[·/\s]\s*(\S.*)$")

# ---------- 笔记自动浮现（被动注入） ----------
# 笔记是模型人格的一部分，不能只靠模型主动 read_notes：模型想不到要查的内容，
# 恰恰最可能是当下最该在场的（外貌锚、约定、教训）。不改存储、不改索引，
# 只在注入侧按关键词重叠筛一层，适度暴露原文。
NOTE_AUTO_FRAGMENT_ENABLED = True      # 总开关（回退：改 False 即回到纯目录注入）
NOTE_AUTO_FRAGMENT_LIMIT = 3           # 每轮最多浮现几条
NOTE_AUTO_FRAGMENT_MAX_CHARS = 1200    # 本轮浮现片段总字数上限
NOTE_AUTO_FRAGMENT_ITEM_CHARS = 400    # 单条上限
NOTE_AUTO_FRAGMENT_MIN_SCORE = 3.0     # 重叠门槛：3.0 = 关键词完整出现在用户这句话里（弱重叠不注入，防误浮现）
# 泛词关键词：多个条目都会带，命中也没有区分度（"记得"出现在任何一句提问里）
_AUTO_FRAGMENT_STOP_KW = {
    "记得", "知道", "什么", "怎么", "可以", "这个", "那个", "我的", "你的", "他的",
    "现在", "今天", "明天", "昨天", "时候", "觉得", "一个", "没有", "就是", "还是",
}


def _relevant_note_fragments(question: str) -> str:
    """按关键词重叠挑选笔记原文片段，供每轮被动注入；无相关内容返回空串。"""
    if not NOTE_AUTO_FRAGMENT_ENABLED:
        return ""
    q = (question or "").strip()
    if len(q) < 2:
        return ""
    try:
        all_lines = _notes_index._read_lines()
        resolved, _missing = _notes_index._resolve_entries(all_lines)
    except Exception as e:
        log_msg(f"[笔记浮现] 解析失败: {e}")
        return ""
    resolved = resolved or []
    scored = []
    for e, line_no in resolved:
        if str(e.get("part") or "note") != "note":   # 合并笔记后被动注入只取第一部分
            continue
        s = 0.0
        hit_kws = []
        full_hit = False   # 是否存在"关键词完整出现在查询里"的强命中（3.0）
        for kw in _split_keywords(e.get("keywords") or []):
            k = str(kw).strip()
            if len(k) < 2 or k in _AUTO_FRAGMENT_STOP_KW:
                continue
            sc = _kw_hit_score(k, q)
            if sc >= 3.0:
                full_hit = True
            if sc >= 2.0:
                hit_kws.append(k)
            s += sc
        if s >= NOTE_AUTO_FRAGMENT_MIN_SCORE:
            scored.append((s, str(e.get("ts", "")), line_no, e, hit_kws, full_hit))
    if not scored:
        return ""
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    budget = NOTE_AUTO_FRAGMENT_MAX_CHARS
    parts = []
    for s, ts, line_no, e, hit_kws, full_hit in scored[:NOTE_AUTO_FRAGMENT_LIMIT]:
        if budget <= 0:
            break
        # 只取该条目自身（line_no 为 1-based），不带前后文——浮现要精确，精读才需要上下文
        if not (1 <= line_no <= len(all_lines)):
            continue
        block = str(all_lines[line_no - 1]).strip()
        # 一致性校验：索引关键词在正文里一个都找不到，说明索引错位（锚点失效后的残留），
        # 这一轮宁可不浮现，也不要把无关原文当作相关记忆传入模型
        if hit_kws and not any(k in block for k in hit_kws):
            log_msg(f"[笔记浮现] 跳过疑似错位条目 行{line_no} kw={hit_kws[:3]}")
            continue
        # 去掉锚点注释行，只留人可读正文
        block_lines = [x for x in block.splitlines() if not x.strip().startswith("<!--")]
        body = "\n".join(block_lines).strip()
        # 一个条目块常把多条子记录写在同一段里（以 "YYYY-MM-DD 类型" 开头）：
        # 只保留命中关键词的那几段，避免整块同主题内容盖过来
        if hit_kws:
            segs = [x.strip() for x in re.split(r"(?=20\d{2}-\d{2}-\d{2}\s)", body) if x.strip()]
            picked = [x for x in segs if any(k in x for k in hit_kws)]
            if picked:
                body = "\n".join(picked)
        if not body:
            continue
        body = body[:min(NOTE_AUTO_FRAGMENT_ITEM_CHARS, budget)]
        budget -= len(body)
        # 只有拆词/部分命中（无 3.0 强命中）的片段加"好像是"前缀，
        # 使弱命中不冒充强命中；该标注只由查询与命中强度决定，与运行状态无关。
        mark = "" if full_hit else "（好像是相关，未经你确认）"
        # 浮现正文是注入出口：换行转义、剥离 bidi/控制字符，防止记忆条目夹带伪造指令行
        parts.append(f"〔行{line_no} {ts} {e.get('type', '')}〕{mark}{sanitize_inject(body)}")
    if len(scored) > len(parts):
        _ctr("inj_frag_dropped", len(scored) - len(parts))   # 因预算/条数限制被丢弃的浮现条数
    if not parts:
        return ""
    return ("【浮现的记忆】（因与当前话题相关而自动浮现，不是你去查的；可直接使用，"
            "要更完整的原文再用 read_note_entries 传行号；标了「好像是」的只是拆词碰上，"
            "别当确证）\n" + "\n".join(parts))


def _period_layer_text(idx, empty_msg: str, label: str, tool_name: str, part: str = "") -> str:
    """生成时期层目录文本：按「月+主题」聚合，一行一个时期（条数与时间范围）。"""
    periods = idx.list_periods(part=part)
    if not periods:
        return empty_msg
    lines = [f"【{label}时期目录】（按 月+主题 聚合，一行一个时期）"]
    for p in periods[:24]:
        lines.append(f"{p['key']} | {p['count']}条 | {p['first'][5:]}~{p['last'][5:]}")
    if len(periods) > 24:
        lines.append(f"（还有 {len(periods) - 24} 个更早的时期未列出）")
    lines.append(f"（想看某个时期里的具体条目：{tool_name} 传 query='YYYY-MM' 或 'YYYY-MM·主题'，"
                 f"例如 '2026-11·教训'，会得到该时期每条的行号+摘要）")
    return "\n".join(lines)


def _expand_period_text(idx, month: str, topic: str, tool_name: str,
                        entries_tool: str, label: str, part: str = "") -> str:
    """展开时期：生成事件级目录（行号、摘要、关键词，按时间倒序），供按行号读取全文。"""
    entries = idx.list_entries_filtered(month, topic, part=part)
    name = f"{month}月" + (f"·{topic}" if topic else "")
    if not entries:
        return f"（{name} 没有条目；{tool_name} 不带参数可看全部时期目录）"
    shown = entries[:40]
    lines = [f"【{label}·{name} 事件目录】共{len(entries)}条（按时间倒序）"]
    for c in shown:
        pin = "📌" if c.get("pinned") else "  "
        lines.append(f"[{c['line']}]{pin} {c['ts']} {c['type']} | {c['summary']} | 关键词: {', '.join(c['keywords'])}")
    if len(entries) > len(shown):
        lines.append(f"（只列出最近 {len(shown)} 条，还有 {len(entries) - len(shown)} 条更早的；"
                     f"用 '{month}·主题' 可缩小到单一主题）")
    lines.append(f"（用 {entries_tool} 传行号读全文）")
    return "\n".join(lines)


def read_notes(query: str = "") -> str:
    """读取私人笔记：默认返回时期层目录，或按 query 展开/召回。
    无 query：时期层目录（按「月+主题」聚合，一行一个时期）。
    query 为 'YYYY-MM' 或 'YYYY-MM·主题'：展开该时期的事件级目录（行号+摘要）。
    其他 query：软匹配召回相关条目全文。
    NOTES_CATALOG_MODE 设回 "event" 可恢复全量事件目录。"""
    _trigger_rebuild_if_drift(_notes_index, "agent_notes")
    if not query:
        if NOTES_CATALOG_MODE == "period":
            return _period_layer_text(_notes_index, "（笔记索引为空，调用 write_note 写入后会自动建立索引）",
                                      "笔记", "read_notes", part="note")
        catalog = _notes_index.list_entries(part="note")
        if not catalog:
            return "（笔记索引为空，调用 write_note 写入后会自动建立索引）"
        lines = []
        for c in catalog:
            pin = "📌" if c.get("pinned") else "  "
            lines.append(f"[{c['line']}]{pin} {c['ts']} {c['type']} | {c['summary']} | 关键词: {', '.join(c['keywords'])}")
        return "【笔记索引目录】（📌=每轮必读钉选；想看哪条全文，调用 read_note_entries 传入行号）\n" + "\n".join(lines)
    m = _PERIOD_QUERY_RE.match(query.strip())
    if m:
        month = m.group(1) or m.group(2)
        topic = (m.group(3) or "").strip()
        return _expand_period_text(_notes_index, month, topic, "read_notes",
                                   "read_note_entries", "笔记", part="note")
    hits = _notes_index.recall(query, top_k=5, part="note")
    if not hits:
        grep = _notes_index.grep_text(query, limit=8, part="note")
        if grep:
            n = len(grep.split("\n\n"))
            # 全文搜索只保证字面命中的行，不能当作完整记录
            return (f'【只是字面撞上 {n} 处 · 笔记｜全文搜索】query="{query}"\n'
                    + grep
                    + "\n（这些是 grep 出来的字面匹配行，不是完整条目；精读可调 read_note_entries 传行号）")
        tip = _notes_index.suggest_keywords(query, limit=5, part="note")
        if tip:
            return (f'【未命中 · 笔记】query="{query}" 已查：索引关键词 + 全文搜索，均无结果。'
                    "换个词试试（笔记里相近的关键词）：" + "、".join(tip)
                    + "；也可以不带参数看时期目录。")
        return (f'【未命中 · 笔记】query="{query}" 已查：索引关键词 + 全文搜索，均无结果，'
                "也没有相近关键词。→ 这条确实没记过。可以看时期目录，或用 recall_sessions 翻原始对话；"
                "不要凭印象作答。")
    recalled_lines = []
    for h in hits:
        recalled_lines.append(f"【{h['ts']} {h['type']}】{h['summary']}")
        recalled_lines.append(h["content"])
        recalled_lines.append("")
    # 只要有拆词命中的条目，头部就降级为「像是命中」，避免把弱命中表述为确定结果
    _label = _hit_label("strong" if all(h.get("strength") == "strong" for h in hits) else "medium")
    return f"【{_label} {len(hits)} 条 · 笔记】\n" + "\n".join(recalled_lines)


def read_notes_full(max_chars: int = TXT_FULL_READ_MAX_CHARS) -> str:
    """读取 agent_notes.md 全文（索引不足时使用）。
    超过 max_chars 时只返回最近的部分，并提示用索引检索更早内容。"""
    try:
        with open(NOTES_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
    except FileNotFoundError:
        return "（笔记文件还不存在，用 write_note 写入后才有内容）"
    except Exception as e:
        return f"读取笔记全文失败：{e}"
    if not content:
        return "（笔记文件为空）"
    if max_chars and len(content) > max_chars:
        note = (f"（全文共 {len(content)} 字，超过单次上限 {max_chars} 字，"
                f"以下只返回最近 {max_chars} 字；更早的内容请用 read_notes 看目录、"
                f"再用 read_note_entries 按行号读）\n")
        return note + content[-max_chars:]
    return content


def _notes_line_count() -> int:
    """返回笔记当前行数。"""
    return _notes_index.total_lines()


def _notify_notes_threshold(lines: int):
    """笔记超过阈值时提醒部署者手动压缩；只提醒，不自动清理。"""
    global _notes_last_remind_lines
    # 行数回落到阈值以下（说明已手动压缩），重置提醒状态
    if lines < NOTES_COMPRESS_THRESHOLD:
        _notes_last_remind_lines = 0
        return
    # 每增长 50 行才再提醒一次，避免刷屏
    if lines - _notes_last_remind_lines < 50:
        return
    _notes_last_remind_lines = lines
    msg = (f"【笔记提醒】agent_notes.md 已累积 {lines} 行，超过阈值 "
           f"{NOTES_COMPRESS_THRESHOLD} 行。建议你手动压缩（我不会自动清理、不会改文件）。")
    log_msg(msg)
    ws, loop = get_ws(), get_loop()
    if ws and loop and DEVELOPER_QQ:
        try:
            action = {"action": "send_private_msg",
                      "params": {"user_id": DEVELOPER_QQ, "message": msg}}
            asyncio.run_coroutine_threadsafe(ws.send(json.dumps(action)), loop)
        except Exception:
            pass


NOTE_MAX_CHARS = 400  # 单次写入上限：笔记一次只记一件事


def _split_note_items(text: str) -> list:
    """把写入内容切分为独立条目：以「YYYY-MM-DD」开头的行为新条目起点（仅依此判断，避免拆散单条）。"""
    items, cur = [], []
    for line in text.splitlines():
        s = line.strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}\s", s):
            if cur:
                items.append("\n".join(cur))
            cur = [s]
        elif s:
            cur.append(s)
    if cur:
        items.append("\n".join(cur))
    return [i for i in items if i.strip()]


def _insert_before_part2(path: str, text: str) -> int:
    """把新内容插入「第一部分」末尾，返回新内容起始行号（1-based）。
    文件不再限制为仅追加（批注需要中部插入），改由调用约束保证：
    只插入新行，不修改、不重排、不删除已有行，写入以 tmp+replace 原子完成。"""
    with open(path, encoding="utf-8", newline="") as f:
        lines = f.readlines()
    insert_at = len(lines)   # 找不到标记行时的回退位置：文件末尾（并告警）
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith("## 第二部分"):
            insert_at = i
            break
    else:
        log_msg("[笔记写入-告警] 未找到「## 第二部分」标记行，新内容落到文件末尾")
    new_lines = [x if x.endswith("\n") else x + "\n" for x in text.splitlines(keepends=True)] or ["\n"]
    lines[insert_at:insert_at] = new_lines
    fd, tmp = tempfile.mkstemp(prefix=".notes_", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.writelines(lines)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _ctr("note_md_insert")
    return insert_at + 1


def _note_normalize(s: str) -> str:
    """笔记去重用的归一化：转小写、去空白与常见标点。"""
    s = (s or "").lower()
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"[，。、；：！？,.\!?;:'\"“”‘’()\[\]【】<>《》\-—…·]", "", s)
    return s


def _note_bigrams(s: str) -> set:
    """返回字符二元组集合，用于相似度比对。"""
    s = _note_normalize(s)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i+2] for i in range(len(s) - 1)}


def _is_duplicate_note(new_text: str, path: str = None) -> bool:
    """通读笔记全文，判断新内容是否与已有条目重复。满足任一条即视为重复：
    1) 归一化后完全相同；
    2) 新内容是某已有条目的子串，或某已有条目是新内容的子串；
    3) 与某已有条目的二元组 Jaccard 相似度 ≥ 0.75（同义改写）。
    path=None 时读全局 NOTES_FILE，显式 path 读指定文件。"""
    target = NOTES_FILE if path is None else path
    try:
        if not os.path.exists(target):
            return False
        with open(target, "r", encoding="utf-8") as f:
            existing = f.read()
    except Exception:
        return False
    if not existing.strip():
        return False
    norm_new = _note_normalize(new_text)
    if not norm_new:
        return False
    norm_all = _note_normalize(existing)
    # 1) 完全相同
    if norm_new == norm_all:
        return True
    # 2) 子串包含
    if norm_new in norm_all:
        return True
    new_bigrams = _note_bigrams(new_text)
    if not new_bigrams:
        return False
    # 3) 逐条行 Jaccard 相似度
    for line in existing.splitlines():
        line = line.strip()
        if not line:
            continue
        norm_line = _note_normalize(line)
        if not norm_line:
            continue
        if norm_new == norm_line:
            return True
        if norm_new in norm_line or norm_line in norm_new:
            return True
        line_bigrams = _note_bigrams(line)
        if not line_bigrams:
            continue
        inter = len(new_bigrams & line_bigrams)
        union = len(new_bigrams | line_bigrams)
        if union > 0 and inter / union >= 0.75:
            return True
    return False


def append_note_to(notes_path: str, text: str, summary: str = "", keywords=None,
                   entry_type: str = "", source: str = "self", citation: str = "",
                   pinned: bool = False) -> dict:
    """向指定笔记文件追加内容（只追加，不覆盖、不重排已有内容）。
    流程与 append_note 相同：来源校验、密钥拦截、去重比对、在「## 第二部分」前插入、索引回退，
    但目标文件、去重范围、索引与派生文件路径均按 notes_path 推导，不依赖全局 NOTES_FILE。
    返回 dict：{ok, message, summary, keywords, line, start_line, total_lines, indexed, id}；
    message 与 append_note 的返回消息一致。"""
    text = (text or "").strip()
    kw_list = _split_keywords(keywords)
    result = {"ok": False, "message": "", "summary": str(summary or "").strip(),
              "keywords": kw_list, "line": 0, "start_line": 0, "total_lines": 0,
              "indexed": False, "id": ""}
    if not text:
        log_msg("[笔记写入] 内容为空，未写入（模型未提供有效内容）")
        result["message"] = "笔记内容为空，未写入"
        return result
    # 写入出口的敏感词拦截：只识别密钥形态，不做裸词匹配；命中则整条拒写并计数。
    # 密钥写进笔记会被浮现/召回反复带出，而正文不允许改写，写入前拦截是唯一时机
    _sn, _sm = secret_find(text)
    if _sm:
        _ctr("secret_blocked")
        log_msg(f"[笔记写入-拦截] 内容含密钥形态（{_sn}），未写入{{NOTEBOOK_NAME}}")
        result["message"] = ("⚠️拒绝写入：内容里包含疑似密钥/令牌的字符串（形态：" + _sn +
                             "）。密钥不该写进{{NOTEBOOK_NAME}}——去掉它再写；若只是普通文字被误拦，换个不含该字符串的写法。")
        return result
    # source 必须显式为 self 或 external，不允许 auto/缺省
    if source not in ("self", "external"):
        log_msg(f"[笔记写入-拒绝] source 非法={source!r}，要求模型显式声明 self/external")
        result["message"] = ("⚠️拒绝写入：source 字段必须显式填写为 self 或 external，不允许缺省或 auto。"
                             "请重新调用 write_note 并正确填写 source。")
        return result
    # 交叉校验：self 声明若引用了本轮外部来源内容，拦截并要求修正
    if source == "self":
        for url in _external_urls_in_turn:
            if url and url in text:
                log_msg(f"[笔记写入-拦截] source=self 但内容含本轮外部来源 URL={url[:80]}，要求修正为 external")
                result["message"] = ("⚠️拦截：本次内容引用了本轮外部来源（搜索/网页抓取）的资料，"
                                     "但 source 被声明为 self。外部来源内容必须声明 source=external 并填写 citation，"
                                     "请修正后重新调用 write_note。")
                return result
    # external 必须带 citation，否则抛异常拒绝写入
    if source == "external":
        if not (citation or "").strip():
            log_msg("[笔记写入-拒绝] source=external 但 citation 为空，抛异常拒绝")
            raise ValueError("write_note: source=external 时 citation 不能为空，必须提供来源方+链接+抓取时间戳")
        full = (text + " " + citation).strip()
        has_url = bool(re.search(r"https?://\S+", full))
        has_ts = ("抓取时间" in full) or ("时间戳" in full) or ("爬取时间" in full) or ("获取时间" in full)
        if not (has_url and has_ts):
            log_msg(f"[笔记写入-拒绝] external citation 缺少 URL 或抓取时间。citation={citation[:80]!r}")
            raise ValueError("write_note: source=external 的 citation 必须同时包含来源链接(URL)与抓取时间戳")
    # 一次只写一件事：若模型一次并列多条，只落盘第一条，其余告知它另起调用
    items = _split_note_items(text)
    extra = ""
    if len(items) > 1:
        text = items[0]
        extra = f"（本次只写入第1件事；其余{len(items)-1}件未写入——{{NOTEBOOK_NAME}}一次只记一件事，请分多次调用分别写入）"
        log_msg(f"[笔记写入] 检测到 {len(items)} 件事，仅写入第1件")
    if len(text) > NOTE_MAX_CHARS:
        log_msg(f"[笔记写入] 单条 {len(text)} 字超过上限 {NOTE_MAX_CHARS}，未写入")
        result["message"] = (f"⚠️本次内容 {len(text)} 字，超过单条上限 {NOTE_MAX_CHARS} 字，未写入。"
                             f"请只保留最想记的**一件事**，精简到 {NOTE_MAX_CHARS} 字以内后重新调用 write_note。")
        return result
    # ---------- 去重比对（范围 = notes_path 这份文件） ----------
    if _is_duplicate_note(text, notes_path):
        log_msg(f"[笔记写入-跳过] 内容与已有条目重复，未写入。text={text[:80]!r}")
        result["message"] = "该内容已存在于笔记中（或与已有条目同义），未重复写入。"
        return result
    try:
        # 写入 = 在「## 第二部分」标记行之前插入，即第一部分末尾。
        # md 文件靠 _insert_before_part2 只插不改 + 每日计数核对保证不破坏原有内容。
        # 上下文文件首次写入时创建最小 md 结构（全局 NOTES_FILE 缺文件仍走原失败路径，行为不变）。
        if not os.path.exists(notes_path) and notes_path != NOTES_FILE:
            os.makedirs(os.path.dirname(notes_path) or ".", exist_ok=True)
            with open(notes_path, "w", encoding="utf-8", newline="\n") as f:
                f.write("# {{NOTEBOOK_NAME}}\n\n## 第二部分（重要事件）\n")
        # 索引/派生文件路径由 notes_path 推导；全局路径复用单例（一份文件一份索引，两份实例会互相漂移）
        idx_path = os.path.splitext(notes_path)[0] + ".index.json"
        idx = _notes_index if notes_path == NOTES_FILE else _IndexedTextFile(notes_path, idx_path)
        start = _insert_before_part2(notes_path, text + "\n")
        lines = idx.total_lines()
        # 正文有机器写入路径经过时即追加整文件哈希链记录：作为旁证，不拒绝启动；
        # 正文零改字纪律不变（只插不改），链用于追溯改动来源。
        try:
            _integrity_seal_record(notes_path)
        except Exception as _se:
            log_msg(f"[完整性] {{NOTEBOOK_NAME}}写入后封链失败（留空不阻断）: {_se}")
        idx.remember_append(start, text, part="note")
        # 正文与索引在一次调用内成对写入：summary/keywords 由模型提供（保留第一人称语气），
        # 程序不代写。写入成功立即建索引，不再依赖模型补调 write_note_index，避免索引缺失。
        idx_msg = ""
        if (summary or "").strip() and _split_keywords(keywords):
            try:
                m_ts = re.match(r"^(20\d{2}-\d{2}-\d{2})", text.strip())
                entry = idx.append_entry(
                    summary=summary, keywords=keywords,
                    entry_type=(entry_type or "日常").strip()[:20],
                    ts=(m_ts.group(1) if m_ts else datetime.date.today().isoformat()),
                    pinned=bool(pinned), part="note")
                result["indexed"] = True
                result["id"] = str((entry or {}).get("id") or "")
                _ctr("note_indexed_with_write")
            except Exception as e:
                _ctr("note_index_gap")
                log_msg(f"[索引未建] write_note 后建索引失败：{e}")
                idx_msg = "⚠️正文已写入但索引未建成，请补调 write_note_index。"
        else:
            _ctr("note_index_gap")
            log_msg("[索引未建] write_note 缺 summary/keywords，正文已写入")
            idx_msg = "⚠️正文已写入但缺 summary/keywords，索引未建——请补调 write_note_index。"
        log_msg(f"[笔记写入] 插入 {len(text)} 字 source={source}，当前共 {lines} 行，起始行={start}")
        if notes_path == NOTES_FILE:
            _notify_notes_threshold(lines)
        result.update({"ok": True, "line": start, "start_line": start,
                       "total_lines": lines})
        result["message"] = (f"已追加写入笔记（当前共 {lines} 行，起始行={start}）{extra}。"
                             f"索引已用你填的摘要/关键词建成。{idx_msg}")
        return result
    except Exception as e:
        log_msg(f"[笔记写入失败] {e}")
        result["message"] = f"笔记写入失败：{e}"
        return result


def append_note(text: str, source: str, citation: str = "",
                summary: str = "", keywords=None, entry_type: str = "",
                pinned: bool = False) -> str:
    """向私人笔记追加内容（只追加，不覆盖、不重排已有内容），返回消息字符串。
    写入前执行双重审查：
    1) 来源校验（模型须显式声明，代码不猜测）：source 仅允许 "self" / "external"，缺省或非法值直接拒绝；
       source="external" 时 citation 必须非空且含来源方、链接与抓取时间戳，否则抛异常拒绝；
       若本轮上下文出现过外部来源 URL 而 source 声明为 self，判为谎报并拦截。
    2) 去重比对：通读笔记全文，同义或重复内容不写入。
    本函数是 append_note_to 的全局路径包装（目标固定为 NOTES_FILE）。"""
    result = append_note_to(NOTES_FILE, text, summary=summary, keywords=keywords,
                            entry_type=entry_type, source=source, citation=citation,
                            pinned=pinned)
    return result["message"]


# ---------- 重要事件记录（COSA IMPORTANTE） ----------
# 重要事件记录文件，已并入 agent_notes.md 的「第二部分」，文件级常量指向同一 md。
# 约束（任何维护者/脚本都不得违反）：
#   1. 每次回复前读取全文（注入 QA 系统提示词）。
#   2. 写入一律追加，不覆盖、不重排已有内容。
#   3. 【!clear / !清空】【记忆总结压缩 summarize_qa_memory】【服务重启】
#      都不得触碰、清空、重排或删除本文件。它与 bot_state.json 完全解耦。
#   4. 本文件不参与任何自动清理；只有部署者本人确认后才可手动整理。
# write_importante 追加到文件末尾（即第二部分末尾）；第一部分末尾的写入见 append_note。
IMPORTANTE_FILE = NOTES_FILE
IMPORTANTE_MAX_CHARS = 600  # 重要事件单条上限（比普通笔记宽，允许完整记录前因后果）


# ---------- 索引驱动阅读系统 ----------
# agent_notes.md 一个文件一套索引，_importante_index 是 _notes_index 的别名（不再各自实例）。
# 读取分两段：header（开头固定行，行数由模型决定）+ 索引召回（按关键词命中行号）。
# 索引由模型自己生成、自己追加；行号漂移时自动触发重建。
# 索引文件与 bot_state.json 完全解耦，!clear / 记忆压缩 / 重启都不触碰。

# 中文检索停用二字组：只由这些字组成的重叠不算命中，避免「什么/我们」这类词制造噪声
_STOP_BIGRAMS = frozenset((
    "什么", "怎么", "我们", "你们", "他们", "这个", "那个", "一下", "可以",
    "没有", "是不", "不是", "现在", "今天", "昨天", "明天", "自己", "知道",
    "觉得", "应该", "还是", "就是", "然后", "因为", "所以", "但是", "而且",
))


def _kw_hit_score(kw: str, query: str) -> float:
    """返回关键词与查询的匹配强度（笔记/记忆召回用）。

    3.0 = 关键词完整出现在查询中（强命中）
    2.0 = 查询是关键词的一部分（短词查长词，如「咖啡」查「咖啡因不耐受」）
    0~1 = 中文二字组重叠占比（换说法或漏字也能召回）
    0.0 = 不命中

    索引中的关键词通常较长，2.0 档与二字组档用于覆盖短词查询和换说法查询。"""
    kw = (kw or "").strip()
    q = (query or "").strip()
    if not kw or not q:
        return 0.0
    if kw in q:
        return 3.0
    if q in kw:
        return 2.0
    if len(q) >= 2 and len(kw) >= 2:
        grams = [q[i:i + 2] for i in range(len(q) - 1)]
        grams = [g for g in grams if g not in _STOP_BIGRAMS]
        if grams:
            hit = sum(1 for g in grams if g in kw)
            if hit:
                return hit / len(grams)
    return 0.0


def _split_keywords(keywords) -> list:
    """关键词规范化：接受 list 或含逗号/顿号/分号的字符串，去重并保持顺序。
    字符串按分隔符拆分后再比对，避免整串被当作单个关键词而无法召回。"""
    raw = keywords if isinstance(keywords, list) else [keywords]
    out, seen = [], set()
    for item in raw:
        for part in re.split(r"[,，、;；/|]+", str(item)):
            k = part.strip()
            if k and k not in seen:
                seen.add(k)
                out.append(k)
    return out


class _IndexedTextFile:
    """TXT 文件的索引驱动读取器：固定读取 header 区，按索引锚点定位召回。

    索引文件（JSON）格式：
    {
      "version": 2,
      "header_end_line": 12,        # 开头固定行数
      "entries": [
        {"line": 13, "anchor": "9f2c...", "summary": "...", "keywords": ["..."],
         "type": "...", "ts": "YYYY-MM-DD"},
        ...
      ]
    }

    line 只是缓存；定位依据是 anchor（条目首行内容的哈希），
    文件上方插入或删除、header 变化都不会造成行号漂移。"""

    def __init__(self, txt_path: str, index_path: str):
        self.txt_path = txt_path
        self.index_path = index_path
        self._pending = []          # 刚写入、尚未建索引的记录（行号由程序提供）
        self._index = self._load_index()

    # ---------- 基础工具 ----------
    @staticmethod
    def _norm_line(text: str) -> str:
        return re.sub(r"\s+", "", text or "")

    @classmethod
    def _anchor_of_norm(cls, normed: str) -> str:
        if not normed:
            return ""
        return hashlib.sha1(normed.encode("utf-8")).hexdigest()[:12]

    def _anchor_at(self, lines: list, line_no: int) -> str:
        if 1 <= line_no <= len(lines):
            return self._anchor_of_norm(self._norm_line(lines[line_no - 1]))
        return ""

    # ---------- 索引文件读写 ----------
    def _load_index(self) -> dict:
        try:
            if os.path.exists(self.index_path):
                with open(self.index_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("version", 2)
                    data.setdefault("header_end_line", 0)
                    data.setdefault("entries", [])
                    for e in data["entries"]:
                        self._normalize_entry(e)
                    return data
        except Exception as e:
            log_msg(f"[索引加载失败] {self.index_path}: {e}")
        return {"version": 2, "header_end_line": 0, "entries": []}

    @staticmethod
    def _normalize_entry(e) -> None:
        """规范化条目字段，为 hits/last_hit/salience 补齐默认值（兼容旧索引）。
        条目 ID 双寻址：id 缺失时统一补发（nb_ 前缀 + 日期 + ≥10 位 hex，conv_core.new_id）。
        _load_index 与 _auto_rebuild_index 都经本函数，补发在两条路径上都生效；已有 id 原样保留。"""
        if not isinstance(e, dict):
            return
        e.setdefault("hits", 0)
        e.setdefault("last_hit", None)
        e.setdefault("salience", 0.0)
        if not e.get("id"):
            e["id"] = conv_core.new_id("nb")

    def inherit_ids_by_anchor(self, old_entries) -> int:
        """索引重建后按 anchor 继承旧 ID，返回继承条数。
        anchor 是条目首行内容的 sha1（重建前后同一行不变），在 _resolve_entries 回填 anchor 之后调用：
        新条目 anchor 与旧条目一致时继承旧 id，使 ID 跨重建稳定、批注引用不失效；
        对不上的保留补发的新 id。"""
        old_map = {}
        for _oe in (old_entries or []):
            if isinstance(_oe, dict) and _oe.get("anchor") and _oe.get("id"):
                old_map.setdefault(_oe["anchor"], _oe["id"])   # 同 anchor 取首条
        n = 0
        for _e in (self._index.get("entries") or []):
            if isinstance(_e, dict) and _e.get("anchor") and _e.get("id"):
                _oid = old_map.get(_e["anchor"])
                if _oid:
                    _e["id"] = _oid
                    n += 1
        return n

    def resolve_line_by_id(self, entry_id: str):
        """把条目 ID 解析为当前真实行号（经 _resolve_entries 锚点重解析，插行或平移后仍指向该条目）。
        查无返回 None，由调用方决定回退行号还是拒绝。"""
        if not entry_id:
            return None
        resolved, _missing = self._resolve_entries()
        for _e, _ln in resolved:
            if isinstance(_e, dict) and _e.get("id") == entry_id:
                return _ln
        return None

    def _save_index(self):
        """以 tmp+os.replace 在同目录原子写入索引，避免中途崩溃截断文件。
        落盘后纳入完整性检查。封链基于 self.index_path 的实际文件：临时实例路径不同，互不影响；
        只有活库路径上的实例（_notes_index 单例）反映真实完整性。"""
        sealed = False
        try:
            d = os.path.dirname(self.index_path) or "."
            fd, tmp = tempfile.mkstemp(prefix=".idx_", suffix=".tmp", dir=d)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(self._index, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.index_path)
                sealed = True
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as e:
            log_msg(f"[索引保存失败] {self.index_path}: {e}")
        if sealed:
            try:
                _integrity_seal_record(self.index_path)
            except Exception:
                pass  # 哈希链写入失败不影响索引落盘（旁证记录，轻量版定位）

    # ---------- 提取即强化（重置衰减时钟，不做计数累加） ----------
    @staticmethod
    def _activity_score(e: dict) -> float:
        """返回活动度 = 钉选(1.0) + 近因(last_hit 起 14 天半衰) + salience，仅用于召回排序决胜。"""
        score = 1.0 if e.get("pinned") else 0.0
        lh = e.get("last_hit")
        if lh:
            try:
                d = datetime.date.fromisoformat(str(lh)[:10])
                age = max(0, (datetime.date.today() - d).days)
                score += 0.5 ** (age / 14.0)
            except Exception:
                pass
        try:
            score += float(e.get("salience") or 0.0)
        except (TypeError, ValueError):
            pass
        return score

    def _touch(self, entries) -> None:
        """记录条目被命中或回查：重置衰减时钟并累计命中次数。
        仅当有条目的 last_hit 变化时才 _save_index；同日内 hits 的增量只存内存
        （hits 仅用于统计，重启丢失可接受）。"""
        today = datetime.date.today().isoformat()
        changed = False
        for e in entries:
            try:
                e["hits"] = int(e.get("hits") or 0) + 1
            except (TypeError, ValueError):
                e["hits"] = 1
            if e.get("last_hit") != today:
                e["last_hit"] = today
                changed = True
        if changed:
            self._save_index()

    # ---------- TXT 读取 ----------
    def _read_lines(self) -> list:
        """返回 TXT 全部行（含换行符）。"""
        try:
            if os.path.exists(self.txt_path):
                with open(self.txt_path, "r", encoding="utf-8") as f:
                    return f.readlines()
        except Exception as e:
            log_msg(f"[TXT读取失败] {self.txt_path}: {e}")
        return []

    def read_header(self) -> str:
        """返回开头固定区域（header_end_line 行）。
        header_end_line 为 0（尚未设定）时返回全文。"""
        lines = self._read_lines()
        if not lines:
            return ""
        n = self._index.get("header_end_line", 0)
        if n <= 0:
            return ""
        return "".join(lines[:n])

    def read_first(self, n: int = 100) -> str:
        """返回文件开头 n 行，作为每轮注入的固定阅读区。"""
        lines = self._read_lines()
        if not lines:
            return ""
        return "".join(lines[:max(0, int(n))]).strip()

    # ---------- 锚点解析：把条目映射回真实行号 ----------
    def _locate_by_keywords(self, entry: dict, normed: list, cursor: int) -> int:
        """锚点缺失时的回退定位：按关键词在正文中找最匹配的一行。"""
        kws = [self._norm_line(k) for k in _split_keywords(entry.get("keywords") or [])]
        kws = [k for k in kws if k]
        if not kws:
            return 0
        cached = int(entry.get("line") or 0)

        def best_in(start_idx: int):
            best, best_score = 0, 0
            for idx in range(start_idx, len(normed)):
                n = normed[idx]
                score = sum(1 for k in kws if k and k in n)
                if score > best_score:
                    best, best_score = idx + 1, score
                elif score and score == best_score and cached:
                    if abs((idx + 1) - cached) < abs(best - cached):
                        best = idx + 1
            return best, best_score

        line, score = best_in(cursor)      # 先按条目顺序找
        if score == 0:
            line, score = best_in(0)       # 条目被整体移动时全文件找
        return line if score > 0 else 0

    @staticmethod
    def _summary_matches(normed_line: str, entry: dict) -> bool:
        """判断摘要与目标行是否有实质重合（用于旧索引迁移时校验缓存行号）。"""
        s = re.sub(r"\s+", "", str(entry.get("summary") or ""))
        if not s or not normed_line:
            return False
        for i in range(len(s) - 1):
            if s[i:i + 2] in normed_line:
                return True
        return False

    def _content_kws(self, entry: dict, normed: list, df_cache: dict = None) -> list:
        """返回条目关键词中具有区分度的部分。
        几乎每行都出现的词（如用户名）不能作为定位依据，否则会把条目锚定到相邻行。"""
        cache = df_cache if df_cache is not None else {}
        limit = max(3, int(len(normed) * 0.2))
        out = []
        for k in _split_keywords(entry.get("keywords") or []):
            nk = self._norm_line(k)
            if len(nk) < 2:
                continue
            if nk not in cache:
                cache[nk] = sum(1 for n in normed if nk in n)
            if cache[nk] <= limit:
                out.append(nk)
        return out

    def _locate_by_content(self, entry: dict, normed: list, current: int, df_cache: dict = None):
        """锚点行与条目内容不一致时，按 summary+keywords 在全文重新定位（自愈）。
        返回 (行号, 关键词命中数, 摘要二字组命中数, 综合分)。"""
        kws = self._content_kws(entry, normed, df_cache)
        s = self._norm_line(str(entry.get("summary") or ""))
        grams = {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else set()
        if not kws and not grams:
            return 0, 0, 0, 0
        best, best_kw, best_bg = 0, 0, 0
        for idx, n in enumerate(normed, 1):
            if idx == current or not n:
                continue
            kw = sum(1 for k in kws if k in n)
            if kw == 0:      # 关键词一个都不沾的行不可能是正文，先粗筛省时间
                continue
            bg = sum(1 for g in grams if g in n)
            if kw * 2 + bg > best_kw * 2 + best_bg:
                best, best_kw, best_bg = idx, kw, bg
        return best, best_kw, best_bg, best_kw * 2 + best_bg

    def _resolve_entries(self, lines=None, persist=True):
        """解析索引条目，返回 (resolved, missing)：resolved 为 [(entry, 真实行号)]。
        同时回填缺失的 anchor 并修正缓存行号。"""
        lines = lines if lines is not None else self._read_lines()
        entries = self._index.get("entries", [])
        if not lines or not entries:
            return [], list(entries)

        normed = [self._norm_line(x) for x in lines]
        amap = {}
        for idx, n in enumerate(normed, 1):
            a = self._anchor_of_norm(n)
            if a:
                amap.setdefault(a, []).append(idx)

        cursor = 0
        df_cache = {}
        resolved, missing, changed = [], [], False
        for e in entries:
            if not isinstance(e, dict):
                missing.append(e)
                continue
            anchor = e.get("anchor") or ""
            picked = 0
            if anchor:
                for c in (amap.get(anchor) or []):
                    if c > cursor:
                        picked = c
                        break
                if not picked:
                    cands = amap.get(anchor) or []
                    if cands:
                        picked = cands[0]
            if not picked:
                picked = self._locate_by_keywords(e, normed, cursor)
                if not picked and not anchor:
                    # 只有「从未有过锚点」的旧条目才允许用缓存行号作为回退，
                    # 且必须与 summary 有实质重合，避免把锚点锁到错误行上。
                    cached = int(e.get("line") or 0)
                    if 1 <= cached <= len(lines) and self._summary_matches(normed[cached - 1], e):
                        picked = cached
            if not picked:
                missing.append(e)
                continue

            # 自愈：锚点行与条目内容完全对不上（历史 pending 串位留下的错位），
            # 按 summary+keywords 找真正该指的那一行；找不到就保持原样，不扩大破坏。
            _n = normed[picked - 1]
            _kws = self._content_kws(e, normed, df_cache)
            _cur_kw = sum(1 for k in _kws if k in _n)
            _s = self._norm_line(str(e.get("summary") or ""))
            _g = {_s[i:i + 2] for i in range(len(_s) - 1)} if len(_s) >= 2 else set()
            _cur_bg = sum(1 for g in _g if g in _n)
            _alt, _alt_kw, _alt_bg, _ = self._locate_by_content(
                e, normed, picked, df_cache)
            # 自愈判据：另一行的关键词与摘要重合度压倒性地高于当前行，才改锚（防误移）
            _better = (_alt_kw >= 2 and _alt_bg >= 6 and _alt_bg >= _cur_bg + 8) or \
                      (_alt_kw >= 1 and _alt_bg >= 6 and _alt_bg >= _cur_bg * 2 + 2)
            if _alt and _better:
                log_msg(f"[索引自愈] 条目「{str(e.get('summary'))[:20]}」"
                        f"行 {picked}(kw{_cur_kw}/bg{_cur_bg}) → "
                        f"{_alt}(kw{_alt_kw}/bg{_alt_bg})")
                picked = _alt
                _ctr("heal_fixed")   # 自愈计数；归零是常态，数值暴涨说明索引再次错位

            cursor = picked
            new_anchor = self._anchor_of_norm(normed[picked - 1])
            if new_anchor and e.get("anchor") != new_anchor:
                e["anchor"] = new_anchor
                changed = True
            if e.get("line") != picked:
                e["line"] = picked
                changed = True
            resolved.append((e, picked))

        if changed and persist:
            self._save_index()
        return resolved, missing

    def recall(self, query: str, top_k: int = 5, part: str = "") -> list:
        """按关键词命中索引，用锚点定位真实行号，返回匹配行（含 ±2 行上下文）。
        排序键 = (匹配强度, 活动度)：匹配强度由 _kw_hit_score 给出（双向包含 + 二字组重叠），
        活动度（钉选 + 近因 + 显著性）用于决胜；被返回的条目回写 last_hit/hits（回查即强化）。"""
        lines = self._read_lines()
        if not lines:
            return []
        resolved, _missing = self._resolve_entries(lines)
        if not resolved:
            return []
        hits = []
        for e, line_no in resolved:
            if part and str(e.get("part") or "note") != part:   # 按 part 过滤（第一/第二部分）
                continue
            kws = _split_keywords(e.get("keywords") or [])
            scores = [_kw_hit_score(kw, query) for kw in kws]
            score = sum(scores)
            if score <= 0:
                continue
            start = max(0, line_no - 3)   # 前2行上下文
            end = min(len(lines), line_no + 2)  # 后2行上下文
            context = "".join(lines[start:end]).strip()
            hits.append({
                "line": line_no,
                "summary": e.get("summary", ""),
                "type": e.get("type", ""),
                "ts": e.get("ts", ""),
                "matched": sum(1 for s in scores if s > 0),
                "score": round(score, 2),
                # 有关键词 3.0 强命中（完整包含）记 strong；只有 2.0/二字组命中记 medium（疑似命中）
                "strength": "strong" if any(s >= 3.0 for s in scores) else "medium",
                "activity": self._activity_score(e),
                "content": context,
                "_entry": e,
            })
        hits.sort(key=lambda x: (x["score"], x["activity"]), reverse=True)
        out = hits[:top_k]
        touched = [h.pop("_entry") for h in out]
        for h in out:
            h.pop("activity", None)
            h.pop("score", None)
        if touched:
            self._touch(touched)
        return out

    def suggest_keywords(self, query: str, limit: int = 5, part: str = "") -> list:
        """召回为空时返回相近关键词建议：从全库关键词中挑出与查询最接近的几个。"""
        resolved, _ = self._resolve_entries(self._read_lines())
        scored = []
        for e, _ln in resolved:
            if part and str(e.get("part") or "note") != part:
                continue
            for kw in _split_keywords(e.get("keywords") or []):
                s = _kw_hit_score(kw, query)
                if s > 0:
                    scored.append((s, len(kw), kw))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        out = []
        for _s, _l, kw in scored:
            if kw not in out:
                out.append(kw)
            if len(out) >= limit:
                break
        return out

    def grep_text(self, query: str, limit: int = 8, context: int = 2, part: str = "") -> str:
        """索引召回为空时的全文检索：直接在原文中逐行查找 query，返回命中处上下文。

        索引关键词由模型在写笔记时生成，可能漏掉正文中的具体名词；
        本层保证只要原文写过，换词也能检索到，不依赖索引质量。"""
        q = (query or "").strip()
        if not q:
            return ""
        lines = self._read_lines()
        if not lines:
            return ""
        lo, hi = 0, len(lines)
        if part:   # 按 part 限定 grep 范围（第一部分 / 第二部分）
            marker_idx = next((i for i, ln in enumerate(lines)
                               if ln.lstrip().startswith("## 第二部分")), None)
            if part == "importante":
                if marker_idx is None:
                    return ""
                lo = marker_idx
            else:
                hi = marker_idx if marker_idx is not None else len(lines)
        blocks = []
        last_end = -1
        for i in range(lo, hi):
            ln = lines[i]
            if q not in ln or i < last_end:
                continue
            s = max(lo, i - context)
            e = min(hi, i + context + 1)
            last_end = e
            blocks.append(f"[行{i + 1}] " + "".join(lines[s:e]).strip())
            if len(blocks) >= limit:
                break
        return "\n\n".join(blocks)

    # ---------- 索引维护 ----------
    def list_entries(self, part: str = "") -> list:
        """返回索引目录（行号、日期、类型、摘要、关键词），不含正文，供模型挑选要读的条目。"""
        resolved, _ = self._resolve_entries(self._read_lines())
        catalog = []
        for e, ln in resolved:
            if part and str(e.get("part") or "note") != part:   # 按 part 过滤（第一/第二部分）
                continue
            catalog.append({
                "id": e.get("id", ""),
                "line": ln,
                "ts": e.get("ts", ""),
                "type": e.get("type", ""),
                "summary": e.get("summary", ""),
                "keywords": e.get("keywords", []) or [],
                "pinned": bool(e.get("pinned", False)),
            })
        return catalog

    # ---------- 时期层（月 + 主题两层目录） ----------
    def list_periods(self, part: str = "") -> list:
        """按「月+主题」聚合条目，一行一个时期。
        返回 [{key, month, topic, count, first, last}]，月份倒序，同期内条数多的在前。
        主题取条目的 type（偏好/判断/教训/约定/事件/想法等），缺失时用 tag。
        统计经 _resolve_entries 锚点解析，条目被改写或锚点失效后条数与展开结果仍保持一致。"""
        resolved, _missing = self._resolve_entries(self._read_lines())
        groups = {}
        for e, _ln in resolved:
            if part and str(e.get("part") or "note") != part:   # 按 part 过滤（第一/第二部分）
                continue
            ts = str(e.get("ts") or "")
            m = re.match(r"^(\d{4})-(\d{2})", ts)   # 月份解析要求四位年+两位月，避免非零填充日期产生畸形分组
            if not m:
                continue
            month = m.group(0)
            topic = (e.get("type") or e.get("tag") or "未分类").strip() or "未分类"
            key = f"{month}月·{topic}"
            g = groups.get(key)
            if g is None:
                groups[key] = g = {"key": key, "month": month, "topic": topic,
                                   "count": 0, "first": ts, "last": ts}
            g["count"] += 1
            if ts < g["first"]:
                g["first"] = ts
            if ts > g["last"]:
                g["last"] = ts
        return sorted(groups.values(), key=lambda g: (g["month"], g["count"]), reverse=True)

    def list_entries_filtered(self, month: str, topic: str = "", part: str = "") -> list:
        """展开时期：返回某月（可带主题）的事件级目录条目，按时间倒序。
        行号经 _resolve_entries 对齐，可直接传给 read_entries。"""
        resolved, _ = self._resolve_entries(self._read_lines())
        out = []
        for e, ln in resolved:
            if part and str(e.get("part") or "note") != part:   # 按 part 过滤（第一/第二部分）
                continue
            ts = e.get("ts") or ""
            if not ts.startswith(month):
                continue
            if topic and (e.get("type") or e.get("tag") or "未分类").strip() != topic:
                continue
            out.append({
                "line": ln,
                "ts": ts,
                "type": e.get("type", ""),
                "summary": e.get("summary", ""),
                "keywords": e.get("keywords", []) or [],
                "pinned": bool(e.get("pinned", False)),
            })
        out.sort(key=lambda c: c["ts"], reverse=True)
        return out

    def read_entries(self, lines, part: str = "") -> list:
        """按行号读取对应条目全文（含 ±1 行上下文），以锚点定位。
        回查视为强化，回写 last_hit/hits。"""
        file_lines = self._read_lines()
        resolved, _ = self._resolve_entries(file_lines)
        line_map = {}
        for e, ln in resolved:
            if part and str(e.get("part") or "note") != part:   # 按 part 过滤（第一/第二部分）
                continue
            line_map[ln] = e
        wanted = set()
        for ln in lines or []:
            try:
                wanted.add(int(ln))
            except Exception:
                pass
        out = []
        touched = []
        for ln in sorted(wanted):
            e = line_map.get(ln)
            if not e:
                continue
            start = max(0, ln - 2)
            end = min(len(file_lines), ln + 1)
            context = "".join(file_lines[start:end]).strip()
            out.append({
                "line": ln,
                "ts": e.get("ts", ""),
                "type": e.get("type", ""),
                "summary": e.get("summary", ""),
                "content": context,
            })
            touched.append(e)
        if touched:
            self._touch(touched)
        return out

    def remember_append(self, start_line: int, text: str = "", part: str = ""):
        """由写入方调用，告知索引新写入条目的起始行号，之后建索引无需模型再报行号。
        同时记下首行内容锚点：写入与建索引交错时靠它复原真实行号，避免待处理队列顺序错位。
        合并笔记后须附带 part（note/importante），append_entry 落档时写入条目。"""
        try:
            start_line = int(start_line)
        except Exception:
            return
        if start_line <= 0:
            return
        item = {"line": start_line}
        if part:
            item["part"] = part
        first = (text or "").replace("\r\n", "\n").split("\n")[0]
        if first.strip():
            item["anchor"] = self._anchor_of_norm(self._norm_line(first))
        self._pending.append(item)
        if len(self._pending) > 5:
            self._pending.pop(0)

    def append_entry(self, summary: str, keywords: list, entry_type: str = "日常",
                     ts: str = "", line=None, pinned: bool = False, part: str = ""):
        """追加索引条目。行号优先使用 remember_append 提供的真实行号，模型传入的 line 仅作回退。
        pinned=True 表示该条每轮全文注入。
        part 用于区分第一部分（note）与第二部分（importante），写入方必须传。"""
        lines = self._read_lines()
        anchor = ""
        if self._pending:
            pending = self._pending.pop(0)
            line = pending.get("line")
            if not part:
                part = str(pending.get("part") or "")
            anchor = self._anchor_at(lines, int(line or 0))
            # 写入时记下的内容锚点：若当前该行内容已变（并发追加/行号漂移），
            # 按锚点在全文件里找回真实行（取最后一次出现＝最新追加）。
            pa = pending.get("anchor") or ""
            if pa and anchor != pa:
                found = [i for i, ln in enumerate(lines, 1)
                         if self._anchor_of_norm(self._norm_line(ln)) == pa]
                if found:
                    line, anchor = found[-1], pa
        line = int(line or 0)
        if not anchor and line > 0:
            anchor = self._anchor_at(lines, line)
        if line <= 0:
            raise ValueError("未找到刚写入的记录：请先调用 write_note / write_importante 再建索引")

        kw_list = _split_keywords(keywords)[:5]
        entry = {
            "line": line,
            "anchor": anchor,
            "summary": str(summary)[:80],
            "keywords": kw_list,
            "type": str(entry_type)[:20],
            "ts": str(ts)[:10],
            "pinned": bool(pinned),
            "part": str(part or "note"),
            "hits": 0,
            "last_hit": None,
            "salience": 0.0,
        }
        entries = self._index.setdefault("entries", [])
        if anchor:
            for e in entries:
                if e.get("anchor") == anchor:   # 同一条目重复建索引 → 更新而非重复追加
                    e.update({"summary": entry["summary"], "keywords": kw_list,
                              "type": entry["type"], "ts": entry["ts"], "line": line,
                              "pinned": entry["pinned"], "part": entry["part"]})
                    self._normalize_entry(e)   # 去重路径保留已有统计字段，仅补缺
                    self._save_index()
                    return e
        entries.append(entry)
        self._normalize_entry(entry)   # 新建条目统一分配 id（nb_ 前缀，供双寻址）
        self._save_index()
        return entry

    def pinned_entries(self, part: str = "") -> list:
        """返回所有钉选条目的全文（锚点定位到当前行号），用于每轮注入。"""
        file_lines = self._read_lines()
        resolved, _ = self._resolve_entries(file_lines)
        out = []
        for e, ln in resolved:
            if not e.get("pinned"):
                continue
            if part and str(e.get("part") or "note") != part:   # 按 part 过滤（第一/第二部分）
                continue
            start = max(0, ln - 2)
            end = min(len(file_lines), ln + 1)
            context = "".join(file_lines[start:end]).strip()
            out.append({
                "id": e.get("id", ""),
                "line": ln,
                "ts": e.get("ts", ""),
                "type": e.get("type", ""),
                "summary": e.get("summary", ""),
                "content": context,
            })
        return out

    def recent_entries(self, n: int = 8, part: str = "") -> list:
        """按 ts 降序返回最近 n 条的全文（按每日条数估算可覆盖连续两天）。
        定位读取方式与 pinned_entries 相同；调用方只取 content，不带行号。"""
        file_lines = self._read_lines()
        resolved, _ = self._resolve_entries(file_lines)
        items = [(e, ln) for e, ln in resolved
                 if (not part or str(e.get("part") or "note") == part)]
        items.sort(key=lambda x: str(x[0].get("ts") or ""), reverse=True)
        out = []
        for e, ln in items[:max(0, int(n))]:
            start = max(0, ln - 2)
            end = min(len(file_lines), ln + 1)
            context = "".join(file_lines[start:end]).strip()
            out.append({
                "line": ln,
                "ts": e.get("ts", ""),
                "type": e.get("type", ""),
                "content": context,
            })
        return out

    def set_pinned(self, lines, pinned: bool = True) -> int:
        """把指定行号的条目设为钉选或取消钉选，返回实际改动的条目数。
        行号先经 _resolve_entries 解析为真实行号再比对，避免锚点漂移后改错条目或静默无效。"""
        resolved, _missing = self._resolve_entries(self._read_lines())
        by_line = {ln: e for e, ln in resolved}
        wanted = set()
        for ln in lines or []:
            try:
                wanted.add(int(ln))
            except Exception:
                pass
        changed = 0
        for ln in wanted:
            e = by_line.get(ln)
            if e is not None and bool(e.get("pinned", False)) != bool(pinned):
                e["pinned"] = bool(pinned)
                changed += 1
        if changed:
            self._save_index()
        return changed

    def set_header_end(self, line: int):
        """设置 header 区结束行号。"""
        self._index["header_end_line"] = max(0, int(line))
        self._save_index()

    # ---------- 漂移检测 ----------
    def check_drift(self) -> bool:
        """返回是否存在漂移：锚点全部能定位即无漂移。
        仅在条目内容被改写或删除导致锚点失效时才需要整文件重建。"""
        lines = self._read_lines()
        entries = self._index.get("entries", [])
        if not entries:
            return False
        if not lines:
            return True
        _resolved, missing = self._resolve_entries(lines)
        return bool(missing)

    def total_lines(self) -> int:
        return len(self._read_lines())


# ---------- 独立实例 ----------
# 两个笔记同属 agent_notes.md：一个文件一个索引（两份实例会互相漂移），别名共用（见下）。
# 「重要事件」条目靠索引的 part 字段与第一部分区分（原 COSA IMPORTANTE.txt 的条目已带 part=importante）。
# 导入期副作用：实例化即读索引 JSON（_load_index）；单例设计，读取失败有降级路径
_notes_index = _IndexedTextFile(NOTES_FILE, NOTES_INDEX_FILE)
_importante_index = _notes_index


def verify_notes_index() -> dict:
    """启动对账入口，返回对账读数：total=索引条目数 / ok=锚点解析成功 / missing=解析失败 /
    healed=本次自愈条数 / error=异常文本。
    全文重解析（_resolve_entries 自带锚点错位自愈与回写）。
    missing>0 时输出告警但不阻止启动。
    索引与正文只用于行级比对与计数，正文内容不进入日志或输出。"""
    try:
        before = _ctr_get("heal_fixed")
        lines = _notes_index._read_lines()
        resolved, missing = _notes_index._resolve_entries(lines)  # persist=True：自愈即回写并写入哈希链
        healed = max(0, _ctr_get("heal_fixed") - before)
        r = {"total": len(resolved) + len(missing), "ok": len(resolved),
             "missing": len(missing), "healed": healed}
        if not r["total"]:
            log_msg("[启动自检] {{NOTEBOOK_NAME}}索引对账：索引为空（新装/待建），跳过对账")
            return r
        if r["missing"]:
            log_msg(f"[启动自检] ⚠ {{NOTEBOOK_NAME}}索引对账：{r['ok']}/{r['total']} 条锚点解析成功，"
                    f"{r['missing']} 条错位且无法自愈（正文里可能已被删/改写）——"
                    f"用 read_notes 目录口径人工核对；未拒启动")
            print(f"[启动自检] ⚠ {{NOTEBOOK_NAME}}索引 {r['missing']} 条锚点失联（未拒启动），详见 bot.log", flush=True)
        else:
            log_msg("[启动自检] {{NOTEBOOK_NAME}}索引对账 OK：" + str(r["total"]) + " 条锚点解析成功"
                    + (f"，自愈 {r['healed']} 条错位" if r["healed"] else "，零错位"))
        return r
    except Exception as e:
        log_msg(f"[启动自检] ⚠ {{NOTEBOOK_NAME}}索引对账异常（不拒启动）：{e}")
        return {"total": -1, "ok": 0, "missing": -1, "healed": 0, "error": str(e)}


async def _auto_rebuild_index(indexed: "_IndexedTextFile", name: str):
    """漂移命中后在后台重建索引，不阻塞当前回复。"""
    try:
        full = "\n".join(indexed._read_lines())
        if not full.strip():
            return
        prompt = f"""请为以下文本文件生成行级索引。输出严格JSON，不要输出任何多余文字：

{{
  "header_end_line": <开头固定区域行数，由你决定>,
  "entries": [
    {{"line": <行号>, "summary": "<一句话概括>", "keywords": ["<关键词1>", "<关键词2>"], "type": "<约定/偏好/事件/想法/日常/重要>", "ts": "<YYYY-MM-DD>"}},
    ...
  ]
}}

规则：
1. header_end_line：开头说明性文字和最近几条高优先级条目，由你判断多少行合适
2. 每个 entries 对应文本中的一个独立条目（以日期开头的行为新条目起点）
3. keywords 2-5个，用于按用户消息召回
4. ts 从条目中提取日期

文本内容：
{full[:80000]}
"""
        raw = (llm_post({
            "model": MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
        }, 180)["choices"][0]["message"]["content"] or "").strip()
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            log_msg(f"[索引重建] {name} AI输出无法解析")
            return
        data = json.loads(m.group(0))
        if not isinstance(data, dict) or "entries" not in data:
            log_msg(f"[索引重建] {name} AI输出缺少 entries 字段")
            return
        _old_entries = list(indexed._index.get("entries") or [])   # 重建前保留旧条目（作为 ID 继承来源）
        indexed._index = data
        # part 字段不采用 LLM 输出，按「## 第二部分」标记行分配：
        # 标记行及之后=importante，之前=note；重建若丢失该字段，第二部分将永远无法召回。
        _rb_lines = indexed._read_lines()
        _part2_line = next((i + 1 for i, ln in enumerate(_rb_lines)
                            if ln.lstrip().startswith("## 第二部分")), None)
        for e in indexed._index.get("entries", []):
            indexed._normalize_entry(e)   # 重建产物规范化，补齐 hits/last_hit/salience
            e["part"] = "importante" if (_part2_line and int(e.get("line") or 0) >= _part2_line) else "note"
        indexed._pending.clear()
        resolved, missing = indexed._resolve_entries(indexed._read_lines())
        _inherited = indexed.inherit_ids_by_anchor(_old_entries)   # 按 anchor 继承旧 ID（重建后批注引用不断链）
        indexed._save_index()
        log_msg(f"[索引重建] {name} 完成：header={data.get('header_end_line',0)}行, "
                f"entries={len(data.get('entries',[]))}条（锚点定位 {len(resolved)} 条，未定位 {len(missing)} 条；ID 继承 {_inherited} 条）")
    except Exception as e:
        log_msg(f"[索引重建] {name} 异常: {e}")


def _trigger_rebuild_if_drift(indexed: "_IndexedTextFile", name: str):
    """同步检测漂移，命中时异步触发重建。"""
    try:
        if indexed.check_drift():
            log_msg(f"[索引漂移] {name} 检测到行号漂移，自动触发重建")
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(_auto_rebuild_index(indexed, name))
            except RuntimeError:
                pass  # 事件循环未启动，交由 tidy_loop 处理
    except Exception as e:
        log_msg(f"[索引漂移检测] {name} 异常: {e}")



def read_importante(query: str = "") -> str:
    """读取重要事件记录：默认返回时期层目录，或按 query 展开/召回。
    无 query：时期层目录（按「月+主题」聚合）；'YYYY-MM[·主题]'：展开该时期；其他 query：召回全文。
    NOTES_CATALOG_MODE 设回 "event" 可恢复全量事件目录。"""
    _trigger_rebuild_if_drift(_importante_index, "COSA IMPORTANTE")
    if not query:
        if NOTES_CATALOG_MODE == "period":
            return _period_layer_text(_importante_index, "（重要事件索引为空）",
                                      "重要事件", "read_importante", part="importante")
        catalog = _importante_index.list_entries(part="importante")
        if not catalog:
            return "（重要事件索引为空）"
        lines = []
        for c in catalog:
            pin = "📌" if c.get("pinned") else "  "
            lines.append(f"[{c['line']}]{pin} {c['ts']} {c['type']} | {c['summary']} | 关键词: {', '.join(c['keywords'])}")
        return "【重要事件索引目录】（📌=每轮必读钉选；想看哪条全文，调用 read_importante_entries 传入行号）\n" + "\n".join(lines)
    m = _PERIOD_QUERY_RE.match(query.strip())
    if m:
        month = m.group(1) or m.group(2)
        topic = (m.group(3) or "").strip()
        return _expand_period_text(_importante_index, month, topic, "read_importante",
                                   "read_importante_entries", "重要事件", part="importante")
    hits = _importante_index.recall(query, top_k=5, part="importante")
    if not hits:
        grep = _importante_index.grep_text(query, limit=8, part="importante")
        if grep:
            n = len(grep.split("\n\n"))
            # 全文搜索只保证字面命中的行，不能当作完整记录
            return (f'【只是字面撞上 {n} 处 · 重要事件｜全文搜索】query="{query}"\n'
                    + grep
                    + "\n（这些是 grep 出来的字面匹配行，不是完整条目；精读可调 read_importante_entries 传行号）")
        tip = _importante_index.suggest_keywords(query, limit=5, part="importante")
        if tip:
            return (f'【未命中 · 重要事件】query="{query}" 已查：索引关键词 + 全文搜索，均无结果。'
                    "换个词试试（记录里相近的关键词）：" + "、".join(tip)
                    + "；也可以不带参数看时期目录。")
        return (f'【未命中 · 重要事件】query="{query}" 已查：索引关键词 + 全文搜索，均无结果，'
                "也没有相近关键词。→ 这条确实没记过，不要凭印象作答。可以看时期目录。")
    recalled_lines = []
    for h in hits:
        recalled_lines.append(f"【{h['ts']} {h['type']}】{h['summary']}")
        recalled_lines.append(h["content"])
        recalled_lines.append("")
    _label = _hit_label("strong" if all(h.get("strength") == "strong" for h in hits) else "medium")
    return f"【{_label} {len(hits)} 条 · 重要事件】\n" + "\n".join(recalled_lines)


def read_importante_full(max_chars: int = TXT_FULL_READ_MAX_CHARS) -> str:
    """读取 agent_notes.md 第二部分（重要事件）全文（索引不足时使用）。
    只截取「## 第二部分」之后的内容。"""
    try:
        with open(IMPORTANTE_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
    except FileNotFoundError:
        return "（重要事件文件还不存在，用 write_importante 写入后才有内容）"
    except Exception as e:
        return f"读取重要事件全文失败：{e}"
    if not content:
        return "（重要事件文件为空）"
    file_lines = content.split("\n")
    idx = next((i for i, ln in enumerate(file_lines) if ln.lstrip().startswith("## 第二部分")), None)
    if idx is not None:
        content = "\n".join(file_lines[idx:]).strip()
    if max_chars and len(content) > max_chars:
        note = (f"（第二部分共 {len(content)} 字，超过单次上限 {max_chars} 字，"
                f"以下只返回最近 {max_chars} 字；更早的内容请用 read_importante 看目录、"
                f"再用 read_importante_entries 按行号读）\n")
        return note + content[-max_chars:]
    return content


def append_importante(text: str, summary: str = "", keywords=None,
                      entry_type: str = "", pinned: bool = False) -> str:
    """向重要事件记录追加内容（只追加，不覆盖、不重排已有内容）。"""
    text = (text or "").strip()
    if not text:
        log_msg("[重要事件写入] 内容为空，未写入")
        return "内容为空，未写入"
    # 写入出口的敏感词拦截：同 append_note，只识别密钥形态，命中则拒写并计数
    _sn, _sm = secret_find(text)
    if _sm:
        _ctr("secret_blocked")
        log_msg(f"[重要事件写入-拦截] 内容含密钥形态（{_sn}），未写入")
        return ("⚠️拒绝写入：内容里包含疑似密钥/令牌的字符串（形态：" + _sn +
                "）。密钥不该写进重要事件记录——去掉它再写。")
    if len(text) > IMPORTANTE_MAX_CHARS:
        log_msg(f"[重要事件写入] 单条 {len(text)} 字超过上限 {IMPORTANTE_MAX_CHARS}，未写入")
        return (f"⚠️本次内容 {len(text)} 字，超过单条上限 {IMPORTANTE_MAX_CHARS} 字，未写入。"
                f"请精简到 {IMPORTANTE_MAX_CHARS} 字以内后重新调用 write_importante。")
    # 防重复：与已有条目完全相同的不再重抄（读原始文件而非索引目录）
    if text in "".join(_importante_index._read_lines()):
        log_msg("[重要事件写入] 内容已存在，跳过重复写入")
        return "该内容已存在于重要事件记录中，未重复写入"
    try:
        with open(IMPORTANTE_FILE, "a", encoding="utf-8") as f:
            f.write(text + "\n")
        lines = _importante_index.total_lines()
        start = max(1, lines - text.replace("\r\n", "\n").count("\n"))
        _importante_index.remember_append(start, text, part="importante")
        # 同 append_note：summary/keywords 由模型提供，一次调用内成对建索引
        idx_msg = ""
        if (summary or "").strip() and _split_keywords(keywords):
            try:
                m_ts = re.match(r"^(20\d{2}-\d{2}-\d{2})", text.strip())
                _importante_index.append_entry(
                    summary=summary, keywords=keywords,
                    entry_type=(entry_type or "重要").strip()[:20],
                    ts=(m_ts.group(1) if m_ts else datetime.date.today().isoformat()),
                    pinned=bool(pinned), part="importante")
                _ctr("note_indexed_with_write")
            except Exception as e:
                _ctr("note_index_gap")
                log_msg(f"[索引未建] write_importante 后建索引失败：{e}")
                idx_msg = "⚠️正文已写入但索引未建成，请补调 write_importante_index。"
        else:
            _ctr("note_index_gap")
            log_msg("[索引未建] write_importante 缺 summary/keywords，正文已写入")
            idx_msg = "⚠️正文已写入但缺 summary/keywords，索引未建——请补调 write_importante_index。"
        log_msg(f"[重要事件写入] 追加 {len(text)} 字，当前共 {lines} 行，起始行={start}")
        return (f"已追加写入重要事件记录（当前共 {lines} 行，起始行={start}）。"
                f"索引已用你填的摘要/关键词建成。{idx_msg}")
    except Exception as e:
        log_msg(f"[重要事件写入失败] {e}")
        return f"写入失败：{e}"


# ---------- 笔记批注 annotate_note ----------
# 批注追加在对应条目后面，不集中到文末：集中到文末等于再造一份索引，
# 与笔记正文对不上时无法判断以哪份为准。
# 正文不改动；批注本身也是追加行，由模型写入，不进衰减流程；
# 批注必须写清当时为什么错、后来怎么发现的，只写「已更正」不算完整记录。
NOTE_ANNOTATE_MAX_CHARS = 200


def _annotate_note_impl(indexed, notes_path, line_no, note, entry_id="") -> str:
    """批注实现（annotate_note 与 annotate_scope_note 共用）：
    在指定条目行后插入一条以 `> ` 开头的批注行，只插入不改已有行，并同步平移索引行号。"""
    _eid = str(entry_id or "").strip()
    if _eid:
        _resolved = indexed.resolve_line_by_id(_eid)
        if _resolved:
            line_no = _resolved
            _ctr("nb_anno_by_id")
        else:
            _ctr("nb_anno_id_miss")
            log_msg(f"[{{NOTEBOOK_NAME}}批注] ID {_eid} 查无条目，回退行号路径 line_no={line_no}")
    try:
        line_no = _clamp_int(int(line_no), 1, 100000, 0)
    except (TypeError, ValueError):
        line_no = 0
    if line_no <= 0:
        return "⚠️批注失败：行号非法。请先 read_notes 展开时期目录，用目录里的 [行号]。"
    note = (note or "").strip()
    if not note:
        return "批注内容为空，未写入"
    if len(note) > NOTE_ANNOTATE_MAX_CHARS:
        return (f"⚠️批注 {len(note)} 字超过上限 {NOTE_ANNOTATE_MAX_CHARS}。"
                f"批注只需写清：当时为什么错、后来怎么发现的——精简后重试。")
    _sn, _sm = secret_find(note)
    if _sm:
        _ctr("secret_blocked")
        return "⚠️拒绝写入：批注里含疑似密钥/令牌字符串（" + _sn + "），去掉再写。"
    _entries_by_line = {}
    for e in (indexed._index.get("entries") or []):
        if isinstance(e, dict) and isinstance(e.get("line"), int):
            _entries_by_line.setdefault(e["line"], e)
    if line_no not in _entries_by_line:
        return "⚠️批注失败：该行号不是索引条目的锚行。先 read_notes 看目录，用目录里的行号。"
    try:
        with open(notes_path, encoding="utf-8", newline="") as f:
            lines = f.readlines()
        if line_no > len(lines):
            return "⚠️批注失败：行号超出文件行数（索引可能漂移，请重新 read_notes 后再试）。"
        today = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
        anno = f"> 批注（{today}）：{note}\n"
        lines.insert(line_no, anno)   # 插入到对应条目之后
        fd, tmp = tempfile.mkstemp(prefix=".notes_", suffix=".tmp", dir=os.path.dirname(notes_path))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.writelines(lines)
            os.replace(tmp, notes_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        # 批注也会修改正文文件，同样追加哈希链记录
        try:
            _integrity_seal_record(notes_path)
        except Exception as _se:
            log_msg(f"[完整性] {{NOTEBOOK_NAME}}批注后封链失败（留空不阻断）: {_se}")
        # 行号平移：插入点之后的索引条目 line+1（锚不变，_resolve_entries 本可自愈，主动平移省一次重建）
        _moved = 0
        for e in (indexed._index.get("entries") or []):
            if isinstance(e, dict) and isinstance(e.get("line"), int) and e["line"] > line_no:
                e["line"] += 1
                _moved += 1
        try:
            if int(indexed._index.get("header_end_line") or 0) > line_no:
                indexed._index["header_end_line"] = int(indexed._index["header_end_line"]) + 1
        except (TypeError, ValueError):
            pass
        indexed._save_index()
        _ctr("note_annotated")
        log_msg(f"[{{NOTEBOOK_NAME}}批注] 行 {line_no} 后追加批注 {len(note)} 字（索引平移 {_moved} 条）")
        return (f"批注已追加在第 {line_no} 行条目后面（以 > 开头的那行）。"
                "自查一遍：批注里写清了吗——当时为什么错、后来怎么发现的？只写「已更正」不算合格。")
    except Exception as e:
        log_msg(f"[{{NOTEBOOK_NAME}}批注失败] {e}")
        return f"批注写入失败：{e}"


def annotate_note(line_no: int, note: str, why: str = "", entry_id: str = "") -> str:
    """在全局 agent_notes.md 指定条目行后追加一条批注行（以 > 开头），只插入，不改已有行。
    双寻址：entry_id 优先，经锚点重解析出当前真实行号；ID 查无时回退 line_no；两者都无效才拒绝。"""
    return _annotate_note_impl(_notes_index, NOTES_FILE, line_no, note, entry_id=entry_id)


def annotate_scope_note(store_dir, text, ref="", line_no=None) -> str:
    """scope 库批注：对 store_dir/agent_notes.md 的指定条目追加 `> ` 批注行。
    优先用 ref（条目 id），其次 line_no；复用 annotate_note 的定位、脱敏、原子插入与索引平移逻辑。
    只读写 store_dir 内的文件，不碰全局 NOTES_FILE；失败时返回明确的错误消息。"""
    notes_path = os.path.join(store_dir, "agent_notes.md")
    if not os.path.exists(notes_path):
        return "⚠️批注失败：这个库还没有手记文件（先写入一条笔记）。"
    _, idx = _scope_index(store_dir)
    ln = None
    _eid = str(ref or "").strip()
    if _eid:
        ln = idx.resolve_line_by_id(_eid)
        if ln is None and line_no is None:
            return f"⚠️批注失败：ref/id {_eid} 在这个库里查无条目。"
    if ln is None:
        ln = line_no
    return _annotate_note_impl(idx, notes_path, ln, str(text or ""))


# ---------- scope 库手记（服务化侧）：读 / 注入 ----------
# DSH bridge / MemoryService 按库读写：索引路径从 store_dir 推导，绝不触碰全局
# NOTES_FILE / _notes_index / _save_index，两个 scope 库之间也不会互串。

_SCOPE_PARTS = ("note", "importante")


def _scope_notes_path(store_dir) -> str:
    return os.path.join(store_dir, "agent_notes.md")


def _scope_index(store_dir):
    """返回 scope 库专用的 _IndexedTextFile 实例（notes 文件与同目录 .index.json）。"""
    notes_path = _scope_notes_path(store_dir)
    idx_path = os.path.splitext(notes_path)[0] + ".index.json"
    return notes_path, _IndexedTextFile(notes_path, idx_path)


def _norm_scope_part(part) -> str:
    p = str(part or "").strip().lower()
    return p if p in _SCOPE_PARTS else ""


def read_scope_notes(store_dir, query="", part="all", limit=20) -> dict:
    """读取 scope 库笔记，返回 {ok, notesPath, entries, pinned, text}。
    part="all"/"" 返回全部条目，"note"/"importante" 用于过滤。
    有 query：索引召回，为空时用 grep 回退；无 query：返回目录与钉选条目全文。"""
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 20
    notes_path = _scope_notes_path(store_dir)
    if not os.path.exists(notes_path):
        return {"ok": True, "notesPath": notes_path, "entries": [], "pinned": [],
                "text": "（这个库还没有手记。写入会用 record 工具的 notebook 类型。）"}
    _, idx = _scope_index(store_dir)
    part_arg = _norm_scope_part(part)
    entries = idx.list_entries(part=part_arg)
    pinned = idx.pinned_entries(part=part_arg)
    q = str(query or "").strip()
    if q:
        hits = idx.recall(q, top_k=max(3, min(limit, 10)), part=part_arg)
        if hits:
            lines = []
            for h in hits:
                lines.append(f"[行{h['line']}]{('📌' if (h.get('_entry') or {}).get('pinned') else '')} {h['ts']} {h['type']} | {h['summary']} | 命中强度: {h.get('strength', '')}")
                lines.append(h["content"])
                lines.append("")
            text = f"【命中 {len(hits)} 条 · 库内手记】\n" + "\n".join(lines).rstrip()
        else:
            grep = idx.grep_text(q, limit=8, part=part_arg)
            text = (f"【字面兜底命中 · 库内手记】\n{grep}" if grep
                    else f"【未命中 · 库内手记】query=\"{q}\" 没有匹配。")
    else:
        if not entries:
            text = "（这个库的手记索引为空）"
        else:
            lines = []
            for c in entries[:limit]:
                pin = "📌" if c.get("pinned") else "  "
                lines.append(f"[{c['line']}]{pin} {c['ts']} {c['type']} | {c['summary']} | 关键词: {', '.join(c['keywords'])}")
            text = "【库内手记目录】（📌=钉选；行号/条目 id 可传给 annotate 批注）\n" + "\n".join(lines)
    return {"ok": True, "notesPath": notes_path, "entries": entries,
            "pinned": pinned, "text": text}


def scope_notes_injection(store_dir, query="", max_chars=4000) -> str:
    """scope 库笔记注入串：钉选条目全量 + 关键词命中的若干条（格式与 read_notes 一致）。
    无文件或无内容返回空串；按 max_chars 整条取舍，不截断单条。"""
    notes_path = _scope_notes_path(store_dir)
    if not os.path.exists(notes_path):
        return ""
    _, idx = _scope_index(store_dir)
    try:
        budget = max(0, int(max_chars))
    except (TypeError, ValueError):
        budget = 4000
    items, seen = [], set()
    for p in idx.pinned_entries(part=""):
        if p.get("line") in seen:
            continue
        seen.add(p.get("line"))
        items.append((p.get("line", 0), "📌钉选", p.get("ts", ""), p.get("type", ""),
                      p.get("summary", ""), p.get("content", "")))
    q = str(query or "").strip()
    if q:
        hits = idx.recall(q, top_k=5, part="")
        for h in hits:
            if h.get("line") in seen:
                continue
            seen.add(h.get("line"))
            items.append((h.get("line", 0), "关键词命中", h.get("ts", ""), h.get("type", ""),
                          h.get("summary", ""), h.get("content", "")))
        if not hits and not items:
            # 索引关键词未命中时退到字面 grep（与 read_notes 的口径一致）；
            # grep_text 返回排版文本块，整块作为一条片段注入。
            grep = idx.grep_text(q, limit=5, part="")
            if grep:
                items.append((0, "字面命中", "", "", "", grep))
    if not items:
        return ""
    out = ["【库内手记】（本库手记的钉选条目与关键词命中；📌钉选每轮必读，其他只是命中片段）"]
    used = 0
    for line_no, mark, ts, etype, summary, content in items:
        body = str(content or "").strip()
        try:
            body = sanitize_inject(body)
        except Exception:
            pass
        # summary 与 body 同样是模型输出、视为不可信文本，注入出口统一经 sanitize_inject 处理。
        head = f"〔行{line_no} {mark}〕{ts} {etype} | {sanitize_inject(summary)}".strip()
        item = head + "\n" + body if body else head
        if used + len(item) > budget:
            break
        out.append(item)
        used += len(item)
    if len(out) <= 1:
        return ""
    return "\n".join(out)
