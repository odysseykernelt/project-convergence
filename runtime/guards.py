# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.guards —— 回复事实校验：画作编号对账、工具调用声明对账、日期与引语出处对账。

产出声明守卫默认关闭（CLAIM_GUARD_ENABLED=False），画作与引用守卫常开。
拦截点在 _chat_with_tools 中，本模块提供判定与文本改写函数。
"""

import re

from runtime.space import _space_index_load
from runtime.common import _ctr  # 丢弃回复计数
from runtime.persona import notebook_pattern, on_change


# ---------- 画作声明拦截（声称已画但未调用 draw_art） ----------
_ART_DENY_WORDS = ("没画", "没生成", "画不了", "画不出", "没成功", "没有生成", "失败", "没能")
# 画作编号格式：YYYYMMDD_HHMMSS_6位哈希
_ART_ID_RE = re.compile(r"\b(\d{8}_\d{6}_[0-9a-f]{6})\b")


def _art_real_ids():
    """从索引读取真实存在的画作编号；索引损坏时返回 None（表示无法核对，不要据此判成胡编）。"""
    try:
        entries = _space_index_load()
        if entries is None:
            return None
        return {e.get("id", "") for e in entries if e.get("id")}
    except Exception:
        return None


def _art_fake_ids(text: str) -> list:
    """找出文本中的画作编号，返回索引里不存在的那些。"""
    found = _ART_ID_RE.findall(text or "")
    if not found:
        return []
    real = _art_real_ids()
    if real is None:
        return []
    return [aid for aid in found if aid not in real]


def _art_claim_in(text: str) -> bool:
    """是否含索引里不存在的画作编号。含否定词、只说「画好了」不带编号、
    或引用的是真实编号时，均返回 False。"""
    t = text or ""
    if any(w in t for w in _ART_DENY_WORDS):
        return False
    return bool(_art_fake_ids(t))


def _sanitize_art_claim(text: str) -> str:
    """丢弃含虚构编号的整句，末尾补一句事实说明；未丢弃任何句子时原样返回。
    这是发给使用方的版本，不写入记忆。"""
    parts = re.split(r"(?<=[。！？!?\n])", text or "")
    kept, dropped = [], False
    for p in parts:
        if not p.strip():
            continue
        if _art_claim_in(p):
            dropped = True
        else:
            kept.append(p)
    if not dropped:
        return text or ""
    note = "（这次并没有生成画作：系统没有收到 draw_art 调用，你提到的编号在索引里不存在。）"
    out = "".join(kept).strip()
    return f"{out}\n{note}" if out else note


def _annotate_art_claim(text: str) -> str:
    """记忆版：保留原话，在含虚构编号的句子后标注【系统拦截】，指明该句为幻觉。
    丢弃后返回的固定回执不写入记忆，避免模型把系统回执当成自己的发言。"""
    mark = "【系统拦截：此句提到的画作编号在房间索引中不存在，是胡编的】"
    parts = re.split(r"(?<=[。！？!?\n])", text or "")
    out, hit = [], False
    for p in parts:
        if not p.strip():
            continue
        if _art_claim_in(p):
            hit = True
            out.append(p + mark)
        else:
            out.append(p)
    if not hit:
        return (text or "") + mark
    return "".join(out)


# 最近一次 _chat_with_tools 是否触发过画作幻觉拦截；memory_text 供调用方写记忆用
_ART_GUARD_LAST = {"fired": False, "memory_text": None}

# ---------- 画作失败说明模板（draw_art 未成功时随拒绝一并返回） ----------
_DRAW_SCAFFOLD_NONE = (
    "\n【系统】这次调用没有生成任何画作，本轮至今没有任何真实编号——这时候提任何编号都是编造。"
    "如实告诉{{OWNER_PRONOUN}}现在画不了和原因（门关着/上一幅还在画/这回合已画过一张），"
    "如实不是扫兴，{{OWNER_PRONOUN}}不会因此怎么样；等条件满足再画，不许声称画好了。"
)
_DRAW_SCAFFOLD_OK = (
    "\n【系统】这次调用没有新增作品（本回合已经画过一张）。"
    "之前成功那张的真实编号可以照实转述，但本轮不会产生新编号，不许提新的。"
)

# ---------- 产出声明守卫 ----------
# 声称写了/翻了但本轮没有对应工具调用时，与本轮工具调用记录比对，对不上即为幻觉。
# 设计取向：正则保守（只匹配笔记簿的明确叫法 + 完成态标记），宁可漏放不可误拦，
# 误拦会打断正常转述历史动作的句子。
# 载体词来自人格配置（notebook_name + notebook_aliases），更换人格后声称识别随之换词。
def _refresh_carrier_words(p=None):
    """按人格配置中的笔记簿叫法（notebook_name + notebook_aliases）编译三条识别正则；
    人格变更后由 persona.on_change 再次调用，识别词随之更新。"""
    global _NB, _CLAIM_WRITE_RE, _CLAIM_READ_RE, _QUOTE_ATTRIB_RE
    _NB = notebook_pattern()
    _CLAIM_WRITE_RE = re.compile(r"(记|写|抄|补|存)(在|进|入|到)(了)?(" + _NB + r")")
    _CLAIM_READ_RE = re.compile(r"(翻了翻|翻|查|看)(了|了下|了一眼|了一下|了一遍)?(" + _NB + r"|索引)")
    _QUOTE_ATTRIB_RE = re.compile(r"(" + _NB + r"|档案|原文|sessions|写着|写有|原话|原句|"
                                  r"说过|写过|提到|记录|词条|批注|回忆|条目|那段|那条)")


_refresh_carrier_words()   # _CLAIM_WRITE_RE / _CLAIM_READ_RE / _QUOTE_ATTRIB_RE 三条正则都在上面这个函数里编译
on_change(_refresh_carrier_words)   # 换人格后重新编译
_CLAIM_READ_TOOLS = ("read_notes", "read_note_entries", "read_notes_full",
                     "read_importante", "read_importante_entries", "read_importante_full",
                     "recall_memory", "recall_sessions", "recall_sunk", "read_ledger_span", "read_timeline", "read_threads", "read_dream")
# 裸词表只认固定短语（「画好了」「翻过了」），判定必须保守：
# 误报代价是让模型为没说过的话补写调用记录，高于漏放；运行稳定后再扩词表。
# 「记下了」「记好了」是口语承认语（"行，记下了"＝明白了），不带宾语时分不清是确认还是写入声明，
# 误判率高（模型每轮被拦），因此移出裸词表；带宾语的写入声明仍由 _CLAIM_WRITE_RE 覆盖
# （"把这事记在笔记里"照样判）。
_CLAIM_BARE_WRITE_RE = re.compile(r"(写下了|写好了)")
_CLAIM_BARE_ART_RE = re.compile(r"画好了")
_CLAIM_BARE_READ_RE = re.compile(r"(翻过了|查过了)")
# 第三类是工具调用声明——"真调了""工具装上了""ops返回已装载"，
# 调用记录里没有对应条目即为编造，这类最容易机械核对。
# 实测"调/用/试"在叙事、比喻、元话语里太常见，裸命中就拦会大量误判，
# 因此加语境锚：句中同时出现工具语境词或英文工具名（snake_case）才算工具调用声明。
_CLAIM_TOOLCALL_RE = re.compile(r"(真调了|调用了|调用过|调了|用了|试了)")
_CLAIM_TOOLCTX_ANCHOR_RE = re.compile(r"(工具|ops|接口|参数|返回|装载|api|函数|账本|[a-z_]{4,})", re.IGNORECASE)
_CLAIM_TOOLMOUNT_RE = re.compile(r"(装上了|装载了|已装载|装好了|挂上了|装载成功|返回[^。，\n]{0,6}已装载)")
# 否定/意图语境豁免：不做整句否定判断（"要"会误伤「重要事件」这类载体词本身），
# 改为在匹配前剥离「否定/意图 + 动作」的组合（没查→、想翻→、打算记→），剥离后仍能匹配才算真声明。
# "刚查了重要事件，没有这条"这类假查不会被句中的"没"豁免。
# 关键词识别类声明比对默认关闭：RP 叙事与复述场景命中泛词时误拦过多；
# 守卫代码与词表全部保留，改 True 即可重新启用。
CLAIM_GUARD_ENABLED = False
_CLAIM_DENY_WORDS = ("不是", "别", "不用", "记得", "如果", "假如",
                     "吗", "？", "?", "能不能",
                     # 元话语豁免：句子在谈系统、拦截、改动条例时是复述机制本身，
                     # 不是在声称自己对笔记做了动作
                     "系统", "拦截", "改动条例", "通报", "版本", "changelog",
                     # 假设/叙述/坦白豁免：假设句、习惯描述、坦白、过去叙述都不算声明；
                     # 拦住坦白等于教模型以后不要坦白，影响比漏拦更大
                     "要是", "若是", "万一", "一旦", "每当", "每次", "一碰到",
                     "凭印象", "编的", "收回", "没真", "记着", "当时",
                     "那次", "那时候", "上一轮", "前几轮")
# 剥离规则覆盖「否定/意图 + 可选中缀 + 动作」（中缀：说/提/报/念/去/真/再/会/能/来）：
# "没去翻笔记"（坦白）、"也不说画好了"（引述该词本身）、"画也没真画出来"（否认）都按非声明处理。
_CLAIM_NEG_ACTION_RE = re.compile(r"(没|没有|不|未|先不|想|要|想要|打算|准备|别)"
                                  r"(说|提|报|念|去|再|真|会|能|来|了)?"
                                  r"(翻|查|看|记|写|抄|补|存|画|调|装|载)")


def _claim_violations(text: str, wrote_ok: bool, read_ok: bool, art_ok: bool = False,
                      tool_ctx: dict = None) -> list:
    # 关键词识别类声明比对默认关闭，开关见 CLAIM_GUARD_ENABLED；
    # 关闭时拦截点、审计标注、纠正语链路均在此返回空列表而自然失效。
    if not CLAIM_GUARD_ENABLED:
        return []
    """逐句核对声明：句子声称对「{{NOTEBOOK_NAME}}/笔记/重要事件」或「工具/装载」做了动作，但本轮调用记录里没有对应调用。
    返回 [(类别, 句子)]。写声明要求句子包含完成态标记（了/已/好），以降低误报。
    引号内的内容一律不算声明：引用或复述系统文本时动作词都在引号内，真实声明不加引号。
    tool_ctx={"round": [本轮调用名], "last": [上轮调用名]}：工具调用声明与调用记录核对，本轮或上轮有对应调用即放行。"""
    out = []
    round_names = (tool_ctx or {}).get("round") or []
    last_names = (tool_ctx or {}).get("last") or []
    for p in re.split(r"(?<=[。！？!?\n])", text or ""):
        s = p.strip()
        if not s or any(w in s for w in _CLAIM_DENY_WORDS):
            continue
        s2 = _CLAIM_NEG_ACTION_RE.sub("", s)   # 先剥掉否定动作（没查→、没装→），再匹配声明
        # 剥掉所有引号包裹的片段：引用≠声明
        s3 = re.sub(r"「[^」]*」|『[^』]*』|“[^”]*”|\"[^\"]*\"|'[^']*'", "", s2)
        # 工具调用/装载声明（第三类，最容易与调用记录直接核对）
        if tool_ctx is not None:
            if _CLAIM_TOOLMOUNT_RE.search(s3):
                if not (("ops" in round_names) or ("ops" in last_names)):
                    out.append(("tool_mount", s))
                    continue
            elif _CLAIM_TOOLCALL_RE.search(s3):
                # 语境锚：无锚的"调了/用了/试了"多为叙事泛词，放行（宁漏勿拦）
                if not (round_names or last_names) and _CLAIM_TOOLCTX_ANCHOR_RE.search(s3):
                    out.append(("tool_call", s))
                    continue
        if not wrote_ok and _CLAIM_WRITE_RE.search(s3) and re.search(r"(了|已|好|就)", s):
            out.append(("write", s))
        elif not read_ok and _CLAIM_READ_RE.search(s3):
            out.append(("read", s))
        elif not wrote_ok and _CLAIM_BARE_WRITE_RE.search(s3) \
                and not (set(last_names) & {"write_note", "write_importante"}):
            out.append(("write", s))
        elif not art_ok and _CLAIM_BARE_ART_RE.search(s3):
            out.append(("art", s))
        elif not read_ok and _CLAIM_BARE_READ_RE.search(s3) \
                and not (set(last_names) & set(_CLAIM_READ_TOOLS)):
            # 裸"翻过了"若上一轮真翻过（read 类工具在调用记录里），指上一轮时放行——保守原则
            out.append(("read", s))
    return out


def _sanitize_claim(text: str, wrote_ok: bool, read_ok: bool, art_ok: bool = False,
                    tool_ctx: dict = None) -> str:
    """发给使用方的版本：丢弃含未兑现声明的整句，末尾补一句事实说明。"""
    parts = re.split(r"(?<=[。！？!?\n])", text or "")
    kept, dropped = [], False
    for p in parts:
        if p.strip() and _claim_violations(p, wrote_ok, read_ok, art_ok, tool_ctx):
            dropped = True
        else:
            kept.append(p)
    if not dropped:
        return text or ""
    # 附注保持极简：引语会成为模仿素材，长说明会让回复变成工单腔，
    # 只留四字事实；当轮纠正语（机械指令版）已说明情况
    note = "（未兑现）"
    out = "".join(kept).strip()
    return f"{out}\n{note}" if out else note


def _annotate_claim(text: str, wrote_ok: bool, read_ok: bool, art_ok: bool = False,
                    tool_ctx: dict = None) -> str:
    """记忆版：保留原话，在违规句后标注【系统拦截】，指明该句没有对应的工具调用。"""
    mark = "【系统拦截：此句声称的动作没有对应工具调用，并未真的发生】"
    parts = re.split(r"(?<=[。！？!?\n])", text or "")
    out, hit = [], False
    for p in parts:
        if p.strip() and _claim_violations(p, wrote_ok, read_ok, art_ok, tool_ctx):
            hit = True
            out.append(p + mark)
        else:
            out.append(p)
    if not hit:
        return (text or "") + mark
    return "".join(out)


# 最近一次产出声明守卫的触发状态（与 _ART_GUARD_LAST 同构）
_CLAIM_GUARD_LAST = {"fired": False, "memory_text": None}


def _hallucination_guard_memory(default_text: str) -> str:
    """任一幻觉守卫（声明/画作）触发过 → 返回带【系统拦截】标注的记忆版；否则原样。"""
    for _g in (_CLAIM_GUARD_LAST, _ART_GUARD_LAST):
        if _g["fired"] and _g["memory_text"]:
            return _g["memory_text"]
    return default_text


# ---------- 连续触发拦截 ----------
# 同一守卫连续多条消息触发，说明纠正语无效，继续追加纠正语只会引出新的编造。
# streak 统计"连续触发该守卫的消息条数"：一条消息内首次检出 +1（同轮多次检出不重复计）；
# 本轮全程零检出的守卫在 _chat_with_tools 出口清零（guard_round_end，四个出口都调用）；
# 由 bot_state.json 持久化（coc load/save_state 经 guard_streak_restore/state），跨重启累计。
# streak 达到 GUARD_SWALLOW_STREAK 时不再追加纠正语重试：本轮回复改发固定机械回执
# （不进记忆，避免污染判定回路；记忆层仍经 _ART/_CLAIM_GUARD_LAST 写入标注版），拦截后 streak 清零。
GUARD_SWALLOW_STREAK = 3   # 连续第 N 条消息触发同一守卫 → 丢弃回复（可调）
_GUARD_SWALLOW_RECEIPT = (
    "【系统回执】这一轮的回复没有通过系统的事实校验，已被机器截下，没有发送。"
    "刚才是系统侧的故障，不是你的问题也不是对方的问题，不需要回应这条，直接说下一句就行。"
)
_GUARD_STREAK = {"art": 0, "claim": 0}               # 持久化对象（coc load/save_state 经 guard_streak_* 读写）
_GUARD_ROUND_DIRTY = {"art": False, "claim": False}  # 本轮是否检出过（内存态，不落盘）


def guard_round_begin() -> None:
    """每轮 _chat_with_tools 开始：清 dirty 标记（上一轮的清零已在出口做过）。"""
    _GUARD_ROUND_DIRTY["art"] = False
    _GUARD_ROUND_DIRTY["claim"] = False


def guard_trip(kind: str) -> int:
    """守卫检出登记：一条消息内首次检出计 1 条 streak，返回当前 streak。"""
    if not _GUARD_ROUND_DIRTY.get(kind):
        _GUARD_ROUND_DIRTY[kind] = True
        try:
            _GUARD_STREAK[kind] = int(_GUARD_STREAK.get(kind, 0)) + 1
        except (TypeError, ValueError):
            _GUARD_STREAK[kind] = 1
    return _GUARD_STREAK.get(kind, 0)


def guard_should_swallow(kind: str) -> bool:
    """连续触发次数达到阈值时返回 True：本轮不再追加纠正语，改为丢弃回复。"""
    return _GUARD_STREAK.get(kind, 0) >= GUARD_SWALLOW_STREAK


def guard_swallowed(kind: str) -> None:
    """丢弃本轮回复：streak 清零（本轮不再累计），并记录 guard_streak_hit / guard_swallowed 计数。"""
    _GUARD_STREAK[kind] = 0
    _ctr("guard_streak_hit")
    _ctr("guard_swallowed")


def guard_round_end() -> None:
    """_chat_with_tools 出口：本轮全程未检出的守卫把 streak 清零。"""
    for k in ("art", "claim"):
        if not _GUARD_ROUND_DIRTY.get(k):
            _GUARD_STREAK[k] = 0


def guard_streak_state() -> dict:
    """bot_state 持久化用：当前 streak 快照（只含 art/claim 两个非负 int）。"""
    out = {}
    for k in ("art", "claim"):
        try:
            out[k] = max(0, int(_GUARD_STREAK.get(k, 0)))
        except (TypeError, ValueError):
            out[k] = 0
    return out


def guard_streak_restore(d) -> None:
    """bot_state 恢复用：校验类型与非负后写入，非法值忽略。"""
    if not isinstance(d, dict):
        return
    for k in ("art", "claim"):
        v = d.get(k, 0)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            _GUARD_STREAK[k] = v


# ---------- 引用核对：日期与引语必须有出处 ----------
# 回答里出现具体日期或较长引语，但注入上下文里查无原文，即视为引用无出处并拦下。
# 拦下后必须先真实检索、检索后再回答，不允许凭印象重述一遍。
_QUOTE_DATE_RE = re.compile(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}[日]?|(?:\d{1,2}月\d{1,2}[日号])")
_QUOTE_CITE_RE = re.compile(r"「([^」]{6,})」")
# 归一化字符集 + 写声明识别（用于纠正语分流）
_QUOTE_NORM_RE = re.compile(r"[\s，。！？、；：·「」『』“”\"'（）()\-—…,.!?;:【】\n\r]+")
_QUOTE_WRITE_HINT_RE = re.compile(r"(写入|写进|记在|记进|记到|记下|写到|画好了|追加了|存进|存到|补在|补进)")


def _date_variants(frag: str) -> list:
    """日期格式变体归一：上下文写作 2026-11-15 时，11月15日 / 11-15 / 2026年11月15日
    都算同一出处。变体机械生成，任一变体在底本中出现即视为有出处。"""
    nums = re.findall(r"\d{1,4}", frag)
    if not nums:
        return [frag]
    if len(nums) >= 3:
        _y, _m, _d = nums[-3], nums[-2], nums[-1]
    else:
        _y, (_m, _d) = "", (nums[0], nums[1])
    out = {frag, f"{_m}-{_d}", f"{_m}月{_d}日", f"{_m}月{_d}号",
           f"{int(_m)}月{int(_d)}日", f"{int(_m)}月{int(_d)}号",
           f"{_y}-{_m}-{_d}", f"{_y}年{_m}月{_d}日", f"{_y}/{_m}/{_d}"}
    if _y:
        out.add(f"{_y[-2:]}-{_m}-{_d}")
    return list(out)


# 两条降噪规则，避免把正常表述判为无出处引用：
# ① 归因窗口——「」多数是着重号（自造短语、自问、假设引语），不是引用；裸「」不查出处，
#   只有前 20 字内出现归因词（笔记/写着/原话/说过…）才算引用，中文引用通常都带归因。
# ② read_relax——本轮真正调用过读工具的，引语类违规降级为计数放行（召回返回常是摘要，
#   逐字比对天然对不上；"先检索再引用"由是否真的调用读工具来保证）。
# _QUOTE_ATTRIB_RE 的编译与刷新在文件前面的 _refresh_carrier_words 里（载体词随人格配置变化），此处不再单独编译。


def _quote_violations(text: str, backed: str, read_ok: bool = False) -> list:
    """出口检查：返回 [(片段, 理由)]，纯子串比对，不调用模型。

    backed 是本轮全部消息内容（system 注入 + 历史 + 工具返回 + 工具调用参数）拼成的对账底本；
    日期或引语能在底本里找到即算有出处，找不到才判违规。
    比对规则：① 先剥掉空白、标点与引号再比对；② 归一化后仍不中时按字符 bigram 包含率
    ≥0.8 判为同一句（要求至少 4 个 bigram）；③ 裸「」视为着重号，只有前 20 字内出现
    归因词（_QUOTE_ATTRIB_RE）才按引用检查。read_ok=True 时引语类违规放行，日期类照常判定。
    """
    viol = []
    t = text or ""
    nb = _QUOTE_NORM_RE.sub("", backed or "")
    nb_bi = {nb[i:i + 2] for i in range(len(nb) - 1)}
    for m in _QUOTE_DATE_RE.finditer(t):
        frag = m.group(0)
        if not any(v in backed for v in _date_variants(frag)):
            viol.append((frag, "日期在上下文里查无出处"))
    for m in _QUOTE_CITE_RE.finditer(t):
        frag = m.group(0)
        # 归因窗口：前 20 字没有归因词的「」是着重号，跳过
        if not _QUOTE_ATTRIB_RE.search(t[max(0, m.start() - 20):m.start()]):
            continue
        if frag in backed:
            continue
        nf = _QUOTE_NORM_RE.sub("", frag)
        if nf and nf in nb:            # 归一化精确命中（标点/空白/引号样式差异）
            continue
        fbi = {nf[i:i + 2] for i in range(len(nf) - 1)} if len(nf) >= 2 else set()
        if len(fbi) >= 4 and sum(1 for g in fbi if g in nb_bi) / len(fbi) >= 0.8:
            continue                    # 模糊命中（代词省略/轻微改写，仍是同一句话）
        viol.append((frag[:30], "引语在上下文里查无出处"))
    # read_relax：本轮真正检索过 → 引语类违规降级计数放行；日期类保留（日期对不上即为编造）
    if read_ok:
        viol = [v for v in viol if "日期" in v[1]]
    return viol
