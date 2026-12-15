# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.guards —— 幻觉防线三守卫：画作守卫（draw_art 编号对账）/ 产出声明守卫（claim，CLAIM_GUARD_ENABLED=False 当前关闭）/ 引用守卫（quote 归因窗口+read_relax）（S10 拆分自 coc_pc_napcat.py，2026-11-21）。逻辑零改动，仅物理搬移。_chat_with_tools 的拦截点留在 coc，经顶部回接调用。"""

import re

from runtime.space import _space_index_load
from runtime.common import _ctr  # P21：吞句计数（2026-12-01 批C）
from runtime.persona import notebook_pattern, on_change


# ==== 拦截「嘴上说画好了、其实没调用 draw_art」====
_ART_DENY_WORDS = ("没画", "没生成", "画不了", "画不出", "没成功", "没有生成", "失败", "没能")
# 画作编号格式：YYYYMMDD_HHMMSS_6位哈希
_ART_ID_RE = re.compile(r"\b(\d{8}_\d{6}_[0-9a-f]{6})\b")


def _art_real_ids() -> set:
    """从索引读取真实存在的画作编号，索引损坏时返回空集。"""
    try:
        entries = _space_index_load()
        return {e.get("id", "") for e in entries if e.get("id")}
    except Exception:
        return set()


def _art_fake_ids(text: str) -> list:
    """找出文本里所有画作编号，返回其中不在真实索引里的（胡编的）。"""
    found = _ART_ID_RE.findall(text or "")
    if not found:
        return []
    real = _art_real_ids()
    return [aid for aid in found if aid not in real]


def _art_claim_in(text: str) -> bool:
    """是否含有索引里不存在的画作编号（胡编的）。否定句不算。
    只说「画好了」不带编号、或带的是真实编号，都不算。"""
    t = text or ""
    if any(w in t for w in _ART_DENY_WORDS):
        return False
    return bool(_art_fake_ids(t))


def _sanitize_art_claim(text: str) -> str:
    """把含胡编编号的句子整句吞掉，末尾补一句事实说明（没吞到任何句子就原样返回）。
    这是发给用户的版本；不进入记忆。"""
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
    """记忆版：保留它的原话，在含胡编编号的句子后面标注【系统拦截】，让它知道哪句是幻觉。
    固定回复（吞掉+说明）不进记忆，避免它把罐头句当成自己说过的话被绕晕。"""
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

# ==== F2 失败脚手架：draw_art 没画出时的交代指南（拒绝+标准话术一起给）====
_DRAW_SCAFFOLD_NONE = (
    "\n【系统】这次调用没有生成任何画作，本轮至今没有任何真实编号——这时候提任何编号都是编造。"
    "如实告诉{{OWNER_PRONOUN}}现在画不了和原因（门关着/上一幅还在画/这回合已画过一张），"
    "如实不是扫兴，{{OWNER_PRONOUN}}不会因此怎么样；等条件满足再画，不许声称画好了。"
)
_DRAW_SCAFFOLD_OK = (
    "\n【系统】这次调用没有新增作品（本回合已经画过一张）。"
    "之前成功那张的真实编号可以照实转述，但本轮不会产生新编号，不许提新的。"
)

# ==== F3 产出声明守卫（画作守卫的泛化版）====
# 「嘴上说写了/翻了，其实没调用对应工具」→ 与本轮工具账本对账，对不上就算幻觉。
# 设计取向：正则保守（只认笔记簿的几个明确叫法 + 完成态标记），
# 宁可漏放不可误拦——误拦会打断正常转述历史动作的话。
# 载体词来自人格配置（notebook_name + notebook_aliases），换人格后声称识别跟着换词。
def _refresh_carrier_words(p=None):
    """按人格配置里的笔记簿叫法（notebook_name + notebook_aliases）编译三条识别正则；
    换人格后 persona.on_change 会再调一次，声称识别跟着换词。"""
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
# 3.3.h 补充（2026-11-15）：补口轮起步只认固定词表——「画好了」「记下了」「翻过了」，
# 判定器必须保守（"判错一次我就得为没说过的话补账，比漏网更烦"）；跑稳了再扩词表。
# 2026-11-15 实测收窄：「记下了」「记好了」是口语承认语（"行，记下了"＝明白了），不带宾语时
# 根本分不清是 acknowledgment 还是写入声明——判错率实测爆表（角色每轮被拦），按保守原则移出裸词表，
# 带宾语的仍由 _CLAIM_WRITE_RE 覆盖（"把这事记在笔记里"照样判）。
_CLAIM_BARE_WRITE_RE = re.compile(r"(写下了|写好了)")
_CLAIM_BARE_ART_RE = re.compile(r"画好了")
_CLAIM_BARE_READ_RE = re.compile(r"(翻过了|查过了)")
# 2026-11-15 角色实测点名的第三类：工具调用声明——"真调了""工具装上了""ops返回已装载"，
# 账本里没有对应调用就是编造。这类恰好是账本最能机械对账的（本轮/上轮调了什么全有记录）。
# 2026-11-19 实测误拦（"讲个故事"RP 叙事里叙事泛词命中被判 tool_call）：判/漏权衡按角色的
# 保守原则——"调/用/试"在叙事、比喻、元话语里太常见，裸命中就拦=判错率爆表；
# 加语境锚：句中同时出现工具语境词或英文工具名（snake_case）才算工具调用声明。
_CLAIM_TOOLCALL_RE = re.compile(r"(真调了|调用了|调用过|调了|用了|试了)")
_CLAIM_TOOLCTX_ANCHOR_RE = re.compile(r"(工具|ops|接口|参数|返回|装载|api|函数|账本|[a-z_]{4,})", re.IGNORECASE)
_CLAIM_TOOLMOUNT_RE = re.compile(r"(装上了|装载了|已装载|装好了|挂上了|装载成功|返回[^。，\n]{0,6}已装载)")
# 否定/意图语境豁免：不用整句 deny（"要"会误伤「重**要**事件」这种载体词本身），
# 改为在匹配前剥离「否定/意图 + 动作」的组合（没查→、想翻→、打算记→），
# 剥完还能匹配上才算真声明。"刚查了重要事件，没有这条"这类假查不会被句中的"没"豁免。
# 2026-11-19：误拦频发（RP叙事/复述命中泛词），关键词识别类声明对账先整体关闭（p3-20261119.3）；
# 守卫代码与词表全保留，改 True 随时重开。
CLAIM_GUARD_ENABLED = False
_CLAIM_DENY_WORDS = ("不是", "别", "不用", "记得", "如果", "假如",
                     "吗", "？", "?", "能不能",
                     # 元话语豁免（2026-11-15 实测"一直被拦"的教训）：句子在谈系统/拦截/改动条例
                     # 时是复述机制本身，不是声称自己对笔记做了动作
                     "系统", "拦截", "改动条例", "通报", "版本", "changelog",
                     # 假设/叙述/忏悔豁免（2026-11-16 实测"诚实被罚"四连误拦的教训）：
                     # 假设句、习惯描述、坦白、过去叙述都缓一声不响地混进词表——
                     # 守卫拦住坦白 = 教角色以后别坦白，比漏拦更毒
                     "要是", "若是", "万一", "一旦", "每当", "每次", "一碰到",
                     "凭印象", "编的", "收回", "没真", "记着", "当时",
                     "那次", "那时候", "上一轮", "前几轮")
# 否定/意图语境豁免：不用整句 deny（"要"会误伤「重**要**事件」这种载体词本身），
# 改为在匹配前剥离「否定/意图 + 动作」的组合（没查→、想翻→、打算记→），
# 剥完还能匹配上才算真声明。"刚查了重要事件，没有这条"这类假查不会被句中的"没"豁免。
# v2（2026-11-16）：加中缀粒子组（说/提/报/念/去/真/再/会/能/来）——"没去翻笔记"（坦白）、
# "也不说画好了"（引述那个词本身）、"画也没真画出来"（忏悔）此前全裸奔进词表。
_CLAIM_NEG_ACTION_RE = re.compile(r"(没|没有|不|未|先不|想|要|想要|打算|准备|别)"
                                  r"(说|提|报|念|去|再|真|会|能|来|了)?"
                                  r"(翻|查|看|记|写|抄|补|存|画|调|装|载)")


def _claim_violations(text: str, wrote_ok: bool, read_ok: bool, art_ok: bool = False,
                      tool_ctx: dict = None) -> list:
    # 2026-11-19：误拦频发（p3-20261119.3），关键词识别类声明对账先整体关闭——
    # 开关在常量区（CLAIM_GUARD_ENABLED），拦截点/审计标注/纠正语链路均经此处返回空自然失效。
    if not CLAIM_GUARD_ENABLED:
        return []
    """逐句对账：句子声称对「{{NOTEBOOK_NAME}}/笔记/重要事件」或「工具/装载」做了动作，但本轮账本里没有对应调用。
    返回 [(类别, 句子)]。写声明要求句子里带完成态标记（了/已/好），进一步压误报。
    3.3.h：另认固定词表的裸声明（画好了/翻过了），起步窄词表，跑稳再扩。
    2026-11-15 实测第二条规则：**引号里的一律不算声明**——角色在复述/引用系统文本（changelog、
    纠正语）时动作词全在引号里（"只认「记下了」「画好了」"），引用要加引号，真声明不包引号。
    这条终结了逐词加豁免的打地鼠（deny 词从 8 个加到 14 个还在误拦）。
    tool_ctx={"round":[本轮调用名],"last":[上轮调用名]}：工具调用声明（真调了/装上了/ops返回已装载）
    与之对账；本轮或上轮有对应调用即放行（"刚才装上了"指上一轮是合法的，状态头有事实清单）。"""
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
        # 工具调用/装载声明（角色的第三类，账本最可直接对账的）
        if tool_ctx is not None:
            if _CLAIM_TOOLMOUNT_RE.search(s3):
                if not (("ops" in round_names) or ("ops" in last_names)):
                    out.append(("tool_mount", s))
                    continue
            elif _CLAIM_TOOLCALL_RE.search(s3):
                # 2026-11-19：加语境锚——无锚的"调了/用了/试了"是叙事泛词，放行（宁漏勿拦）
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
            # 裸"翻过了"若上一轮真翻过（read 类工具在账本），指上一轮时放行——保守原则
            out.append(("read", s))
    return out


def _sanitize_claim(text: str, wrote_ok: bool, read_ok: bool, art_ok: bool = False,
                    tool_ctx: dict = None) -> str:
    """发用户版：把含未兑现声明的句子整句吞掉，末尾补一句事实说明。"""
    parts = re.split(r"(?<=[。！？!?\n])", text or "")
    kept, dropped = [], False
    for p in parts:
        if p.strip() and _claim_violations(p, wrote_ok, read_ok, art_ok, tool_ctx):
            dropped = True
        else:
            kept.append(p)
    if not dropped:
        return text or ""
    # 方案1b+防RP边界：附注极简——引语喂模仿素材、长说明培养工单腔，
    # 只留四字事实；当轮纠正语（机械指令版）已尽知情义务
    note = "（未兑现）"
    out = "".join(kept).strip()
    return f"{out}\n{note}" if out else note


def _annotate_claim(text: str, wrote_ok: bool, read_ok: bool, art_ok: bool = False,
                    tool_ctx: dict = None) -> str:
    """记忆版：保留原话，在违规句后标注【系统拦截】，让角色知道哪句是幻觉。"""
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


# ==== P21 守卫三连吞句（2026-12-01 批C）====
# 同一守卫连续多条消息触发 = 纠正语教不会，继续喂纠正语只会逼出下一个编造。
# streak 计"连续触发守卫的消息条数"：一条消息内首次检出 +1（同轮多次检出不重复计）；
# 本轮全程零检出的守卫在 _chat_with_tools 出口清零（guard_round_end，四个出口都挂）；
# bot_state.json 持久化（coc load/save_state 经 guard_streak_restore/state），跨重启累计。
# streak 达 GUARD_SWALLOW_STREAK → 不再喂纠正语重试：本轮回复改发固定机械回执
# （不进记忆，防污染闭环；记忆层照旧经 _ART/_CLAIM_GUARD_LAST 落标注版），吞句后 streak 清零。
GUARD_SWALLOW_STREAK = 3   # 连续第 N 条消息触发同一守卫 → 吞句（可调）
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
    """streak 达到吞句阈值 → 本轮不再喂纠正语，直接吞句。"""
    return _GUARD_STREAK.get(kind, 0) >= GUARD_SWALLOW_STREAK


def guard_swallowed(kind: str) -> None:
    """吞句执行：streak 清零（本轮不再累计）+ 计数（guard_streak_hit / guard_swallowed）。"""
    _GUARD_STREAK[kind] = 0
    _ctr("guard_streak_hit")
    _ctr("guard_swallowed")


def guard_round_end() -> None:
    """_chat_with_tools 出口：本轮全程零检出的守卫 streak 清零（方案原意：函数出口清零）。"""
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
    """bot_state 恢复用：类型守卫后写入（宪法坑3：读取一律加类型守卫）。"""
    if not isinstance(d, dict):
        return
    for k in ("art", "claim"):
        v = d.get(k, 0)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            _GUARD_STREAK[k] = v


# §2.6① 出口查（引用对账，校验门家族第四成员；角色的定稿："这条不靠我自觉"）：
# 回答里出现具体日期或较长引语，但注入上下文里查无原文 → 引用没有出处，拦下。
# 角色的补刀：拦下之后必须先真翻、翻完再答，不许凭印象重说一遍。
_QUOTE_DATE_RE = re.compile(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}[日]?|(?:\d{1,2}月\d{1,2}[日号])")
_QUOTE_CITE_RE = re.compile(r"「([^」]{6,})」")
# 引用对账 v2（2026-11-15）：归一化字符集 + 写声明识别（纠正语分流用）
_QUOTE_NORM_RE = re.compile(r"[\s，。！？、；：·「」『』“”\"'（）()\-—…,.!?;:【】\n\r]+")
_QUOTE_WRITE_HINT_RE = re.compile(r"(写入|写进|记在|记进|记到|记下|写到|画好了|追加了|存进|存到|补在|补进)")


def _date_variants(frag: str) -> list:
    """日期格式变体归一：上下文里是 2026-11-15，角色答 11月15日/11-15/2026年11月15日
    都算同一出处——防"格式变体误拦"（q3 冒烟暴露）。机械生成，任一变体命中即有出处。"""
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


# 引用对账 v3（2026-11-16，飞书实测"正常的话一直被拦、真幻觉一次没拦过"双重失败修正）：
# ①归因窗口——角色的「」绝大多数是着重号（自造短语/自问/假设引语），不是引用；裸「」不再查出处，
#   只有前 20 字内出现归因词（笔记/写着/原话/说过…）才算引用。真引用必有归因，这是中文引语的常规。
# ②read_relax——本轮真调过读工具的，引语违规降级计数放行（召回返回常是摘要，逐字比对天然对不上；
#   "真翻了再引用"的纪律由触发读工具本身保障，不再撕文本）。
# _QUOTE_ATTRIB_RE 的编译和刷新在文件前面的 _refresh_carrier_words 里（载体词随人格配置变），这里不再单独编译。


def _quote_violations(text: str, backed: str, read_ok: bool = False) -> list:
    """§2.6① 出口查：返回 [(片段, 理由)]。机械子串比对，无 LLM。
    backed = 本轮全部消息内容（system 注入 + 历史 + 工具返回 + 本轮工具调用参数）拼成的对账底本——
    日期/引语只要在底本里出现得到就算有出处（包括今天日期、qa 滚动里的日期、角色刚写完的批注正文）；
    查无出处才判违规。读取类工具的返回也拼在底本里，真翻过自然有出处。
    2026-11-15 修（引用对账 v2，今晚飞书 4 轮 3 次误报实证）：
    ① 归一化比对——剥空白/标点/引号后再比，防「{{AGENT_NAME}}. 的根」这类标点差异误拦；
    ② 模糊比对——归一化后仍不中，做字符 bigram 包含率 ≥0.8 判定，防引用户原话省略代词
      （「把笔记看太重会把自己框死」← 用户原话"你把笔记看太重就会把自己框死"）误拦；
    ③ 底本拼装处补工具调用参数（角色的批注正文在 annotate_note 的 arguments 里，原版漏拼）。
    2026-11-16 v3：裸「」是着重号不是引用（「用户在，只是没开口」被拦=角色的语气被判违规），
    加归因窗口与本轮读工具放行——把一次拦界面留给真正冒充出处的引用。"""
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
        # v3 归因窗口：前 20 字没有归因词的「」是着重号，跳过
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
    # v3 read_relax：本轮真翻过 → 引语类违规降级计数放行；日期类保留（日期对不上就是编）
    if read_ok:
        viol = [v for v in viol if "日期" in v[1]]
    return viol
