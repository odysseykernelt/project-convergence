# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.ops —— 工具分发「ops 装弹匣」+ 账本锚中间层 + 启动一致性检查（S13 拆分，2026-11-22）。

从 coc_pc_napcat.py 机械搬出，逻辑零改动（拆分批禁改行为）。承载：
  - OPS 装弹匣（OPS_IDLE_RESET_SEC/OPS_CORE_TOOLS/OPS_DOMAINS/OPS_TOOL_DEF/_ops_state/
    _revoke_state_fragment/_ops_state_line/_ops_reset_if_idle/_ops_dispatch_tools/_ops_handle）
  - 账本锚中间层（_ANCHOR_REGISTRY/_TOOL_META/_OPS_LOST_PENDING/_UNLOADED_WRITE_RISK/
    _tool_meta/_tool_meta_of/_anchor_register/_sanitize_receipt_anchors/_CN_NUM/_cn_num/
    _anchor_resolve/_anchor_miss_text/_anchor_apply_ref）
  - _LAST_FC_CALLS（3.3.h③ 上轮实际调用工具名账本；coc/_chat_with_tools 与 S14 chatloop
    经 from-import 共享同一 list 对象，slice 赋值 mutate 原地生效）
  - _startup_tool_consistency_check（3.3.e 启动一致性：__file__ 自读本文件——分发分支
    func_name== 全在本文件内，语义与原 coc 自读等价）

跨模块状态接线：
  - bot_mode：!mode 在 handle_message 重绑定 → _ops_dispatch_tools 经 get_bot_mode() 现取
    （state hook，coc main 注册 set_bot_mode_hook）。
依赖方向：tools.py（schema 三件）/ bili_host.py（_bili_dynamic_tools）→ 本文件单向，无环。
"""
import json
import os
import re
import time

from runtime.config import LOCAL_LLM_READONLY_TOOLS, REVOKE_LOG_FILE
from runtime.logging_sec import log_msg
from runtime.webfetch import now_bj_str
from runtime.common import _ctr
from runtime.notes import _notes_index, _importante_index
from runtime.integrity import _recovery_notice_fragment
from runtime.space import _space_door_read
from runtime.state import get_bot_mode
from runtime import anchor_evolution
from runtime.tools import SEARCH_TOOLS, BILI_TOOLS, _BILI_TOOL_NAMES  # S13 补：_startup_tool_consistency_check 的 BILI 名集合
from runtime.bili_host import _bili_dynamic_tools


# =====================【工具分发：ops 装弹匣】=====================
# 全量平铺 30+ 个工具改为「小常驻 core + 按域装载」：
# - 每轮请求只带 core + ops；模型调 ops(domain=...) 后，下一轮并入该域工具定义
# - rp 模式默认多挂 game 域；本地只读模式与白名单求交集
# - 新对话（30 分钟无活动）自动回到 core 基线；暂不支持卸载
# - fail-open：没被登记进 core/域的工具保持常驻，不因分发机制丢失

OPS_IDLE_RESET_SEC = 1800   # 距上次活动超过该秒数视为新对话，已装载域清空

OPS_CORE_TOOLS = (
    "web_search", "read_search_history", "fetch_url",
    "write_note", "write_importante", "read_dream",
    "read_importante", "read_importante_entries",
    "read_notes", "read_note_entries",
    "read_changelog",
    "recall_memory", "recall_sessions",
    "recall_sunk",        # 2.i 沉底自翻：时间+关键词两种翻法，常驻（条件 E）
    "read_ledger_span",   # 时间锚（2026-11-19）：按时间窗翻 L0 原文，摘要条目沿锚自发翻回——常驻只读
    "read_timeline",      # 时间树（2026-11-21）：某月逐天目录，先看目录再翻原文——常驻只读
    "read_threads",       # 话题目录（2026-11-24）：某话题逐条目录——先看地图再按条翻，R2 前置——常驻只读
    "correct_topic",      # T4（2026-11-25）：角色纠正机器标的 topic（八词内或撤销归档）——写工具，只动这一个字段
    "verdict_feel",       # T4（2026-11-25）：角色验收 feel_ai 草稿（认=转正成角色的字 / 不认=永不转正）——写工具
    "annotate_note",      # 2.j 笔记批注：角色改口的事实随口就来，工具必须常驻
    "revoke_source",      # 2.f 来源撤销：触发词「那批不算」必须永远够得着，进域装载会漏（边界①：调用=提议，执行归 !销账）
    "read_revoke_log",    # 2.f 销账清单：角色的边界③"清单必须可查"——常驻只读
    "read_anchor_evolution",  # P25 锚演化账：角色随时看自己的锚动了多少——常驻只读，无建议（裁定④）
    "source_ledger_stats",
)

OPS_DOMAINS = {
    "memory": {
        "desc": "记忆深挖：全文读取、钉选/索引改写、前言/人格/守则重写（低频大动作）",
        "tools": ("read_notes_full", "read_importante_full", "write_note_index",
                  "write_importante_index", "rewrite_preface", "rewrite_profile", "rewrite_rules"),
    },
    "game": {
        "desc": "跑团：剧情推进、游戏记忆/检查点、空间门",
        "tools": ("play_ep", "read_game_memory", "read_game_checkpoint",
                  "list_game_checkpoints", "space_door"),
    },
    "media": {
        "desc": "媒体：画画、看画、视频解析、写论文（画画前若房间门关着，还需 game 包的 space_door 先开门）",
        "tools": ("draw_art", "list_arts", "view_art", "analyze_video", "write_paper"),
    },
    "bili": {
        "desc": "B站：看视频、搜索、刷列表、逛、互动",
        "tools": ("bili_look", "bili_look_zoom", "bili_find", "bili_feed",
                  "bili_comments", "bili_surf"),
    },
    "admin": {
        "desc": "索引重建（笔记/重要事件索引出问题时的修复工具）",
        "tools": ("rebuild_note_index", "rebuild_importante_index"),
    },
}

OPS_TOOL_DEF = {
    "type": "function",
    "function": {
        "name": "ops",
        "description": (
            "工具包调度：当前只常驻核心工具（搜索/笔记读写/记忆召回/原文回查）。"
            "需要其他能力时装载对应工具包，装载后下一轮即可直接调用。可用包："
            + "；".join(f"{k}：{v['desc']}" for k, v in OPS_DOMAINS.items())
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "domain": {"type": "string",
                           "description": "要装载的包名：" + "、".join(OPS_DOMAINS.keys()) + "；不填则返回目录"}
            },
            "required": [],
        },
    },
}

_ops_state = {"mounted": set(), "last": 0.0}


def _revoke_state_fragment() -> str:
    """角色的边界②（2026-11-17）：每次销账状态行留一行——待确认提议优先，其次 7 天内最近一次已生效。
    读 revoke_log.jsonl 尾部，任何异常静默返回空串（状态头永不因它挂掉）。"""
    try:
        if not os.path.exists(REVOKE_LOG_FILE):
            return ""
        lines = []
        with open(REVOKE_LOG_FILE, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    lines.append(ln)
        if not lines:
            return ""
        pending = done = None
        done_batches = set()
        for ln in reversed(lines):
            d = json.loads(ln)
            if d.get("type") == "pending":
                # 同批已有后续 done = 已按下，这条提议不再算待确认
                if d.get("batch") not in done_batches and pending is None:
                    pending = d
            else:
                if done is None:
                    done = d
                done_batches.add(d.get("batch"))
            if pending and done:
                break
        if pending:
            return (f"销账待确认：批次 {pending.get('batch')}（{pending.get('entries')} 条候选）——"
                    f"提议于 {pending.get('ts')}，等{{OWNER_PRONOUN}}用 !销账 按下，按下前这批照常生效。\n")
        if done:
            return f"最近销账：批次 {done.get('batch')}（{done.get('entries')} 条，{done.get('ts')}）——详情调 read_revoke_log。\n"
        return ""
    except Exception:
        return ""


def _ops_state_line() -> str:
    """D2 工具状态头：把模型侧看不见的状态（装弹/门）显式注入每轮系统提示。
    角色的装弹选择和失败恢复全靠这行字——之前「画和房间的关系」只活在失败报错文本里，
    30 分钟重置后角色甚至不知道 draw_art 已经不在工具表里，只能凭记忆编编号。"""
    try:
        _ops_reset_if_idle()
        mounted = sorted(_ops_state["mounted"])
    except Exception:
        mounted = []
    doms = "、".join(mounted) if mounted else "（仅 core）"
    try:
        door_open = bool(_space_door_read().get("open"))
    except Exception:
        door_open = False
    # 3.3.h③：状态头带上轮实际调用清单——"我刚才用过"的惯性被事实直接校正
    last_calls = "、".join(_LAST_FC_CALLS) if _LAST_FC_CALLS else "（上轮没有调用工具）"
    return (
        "【工具状态】本轮已装载的包：" + doms + "。未装载的工具调用不了，要用先 ops 装载（30 分钟无活动自动清空）。\n"
        f"上一轮你实际调用过的工具：{last_calls}。以这个清单为准，不凭印象。\n"
        "引用旧物（批注/读条目/看画）用描述或序数（「我刚写的那条」「第2条」），"
        "不报行号/编号——系统会帮你解析（ref 参数）。\n"
        "常用依赖链：画画 = ops 装 media 后调 draw_art；房间门 = game 包的 space_door，门关着时 draw_art 必失败；"
        "查记忆细节 = recall_memory / recall_sessions / read_notes / read_note_entries（core 常驻，不用装载）。\n"
        f"房间门现在：{'开着' if door_open else '关着（画画前要先开门）'}。\n"
        + _revoke_state_fragment()
        + anchor_evolution.monthly_reminder_fragment()
        + _recovery_notice_fragment() +
        # 防RP边界（研究报告P2，Carlini 记忆化依据）：犹豫出口金句撤出常驻状态头——
        # 每轮重复注入的高暴露文案会被趋向逐字复读（培养口头禅/RP）。
        # 该规则的知情性由两处事件驱动通道承担：守卫纠正语（违规当轮机械指令）+ changelog（版本通报读一遍就过）。
        "改动条例：想知道「系统这边改了什么」，调 read_changelog（core 常驻）：mode=粗览/详细/历史；"
        "版本更新后的首次启动会自动把全文读给你。"
    )


def _ops_reset_if_idle(now=None):
    """新对话判定：距上次活动超 OPS_IDLE_RESET_SEC 秒 → 已装载域清空，回到 core 基线。
    3.3.b 卸载感知：清空时把失去的包挂入 _OPS_LOST_PENDING——schema 注入只能压"调用不存在的"，
    压不住"调用刚消失的"（角色的幻觉主源是"我刚才用过"的记忆惯性，必须靠事件感知补）。"""
    now = now or time.time()
    if _ops_state["mounted"] and now - _ops_state["last"] > OPS_IDLE_RESET_SEC:
        lost = sorted(_ops_state["mounted"])
        log_msg(f"[ops] 距上次活动 {int(now - _ops_state['last'])}s，视为新对话，"
                f"已装载域清空：{lost}")
        _ops_state["mounted"].clear()
        _OPS_LOST_PENDING["domains"] = lost
        _ctr("domain_unloaded")
    _ops_state["last"] = now


def _ops_dispatch_tools(local_mode: bool) -> list:
    """当前请求应携带的工具定义：core + ops + 已装载域（rp 模式另挂 game）。
    本地模式与只读白名单求交集；未登记进 core/域的工具 fail-open 保持常驻。"""
    _ops_reset_if_idle()
    names = set(OPS_CORE_TOOLS) | {"ops"}
    if get_bot_mode() == "rp":
        names |= set(OPS_DOMAINS["game"]["tools"])
    for dom in _ops_state["mounted"]:
        d = OPS_DOMAINS.get(dom)
        if d:
            names |= set(d["tools"])
            if dom == "bili":
                names |= set(_bili_dynamic_tools())   # 写操作配置非 off 才动态进域
    if local_mode:
        names &= (set(LOCAL_LLM_READONLY_TOOLS) | {"ops"})
    # fail-open：未登记的工具不因分发机制丢失
    assigned = set(OPS_CORE_TOOLS) | {"ops"}
    for d in OPS_DOMAINS.values():
        assigned |= set(d["tools"])
    for t in SEARCH_TOOLS:
        n = t.get("function", {}).get("name")
        if n and n not in assigned:
            names.add(n)
    all_tools = SEARCH_TOOLS + BILI_TOOLS
    return [t for t in all_tools if t.get("function", {}).get("name") in names] + [OPS_TOOL_DEF]


def _ops_handle(args: dict, local_mode: bool) -> str:
    """ops 工具执行：装载域 / 列目录。不填 domain 返回目录。"""
    dom = str(args.get("domain", "") or "").strip().lower()
    if not dom or dom == "list":
        lines = ["【工具包目录】"]
        for k, v in OPS_DOMAINS.items():
            mark = "（已装载）" if k in _ops_state["mounted"] else ""
            lines.append(f"- {k}{mark}：{v['desc']}｜{'/'.join(v['tools'])}")
        return "\n".join(lines) + "\n要装载就调 ops(domain=\"包名\")"
    if dom not in OPS_DOMAINS:
        return f"（没有叫 {dom!r} 的包。可用：" + "、".join(OPS_DOMAINS) + "）"
    _ops_state["mounted"].add(dom)
    _ops_state["last"] = time.time()
    tools_ok = [n for n in OPS_DOMAINS[dom]["tools"]
                if not local_mode or n in LOCAL_LLM_READONLY_TOOLS]
    if dom == "bili" and not local_mode:
        tools_ok += list(_bili_dynamic_tools())   # 写操作按配置动态进域
    blocked = [n for n in OPS_DOMAINS[dom]["tools"] if n not in tools_ok]
    out = f"已装载 {dom} 包，下一轮可直接调用：{'、'.join(tools_ok)}"
    if blocked:
        out += f"（本地只读模式下不可用：{'、'.join(blocked)}）"
    return out


# =====================【3.3.i 账本锚中间层（opaque handle）】=====================
# 锚（行号/画作编号）不进上下文——只要编号存在于上下文里，就有机会编一个假编号（2026-11-15 角色确认：
# "我编过不止一次"）。设计：写入侧回执只留描述不带编号，锚记进宿主侧注册表（角色看不见）；
# 引用侧角色只用描述或序数（"我刚写的那条""第2条"），分发器查注册表机械解析成真锚再执行——
# 编造的引用在解析层必然落空，因为解析只认注册表不认角色的字面。
# 注册表存稳定身份（摘要/标题）不存易变行号；使用时经当前索引重查现行行号，防"拿旧行号改错行"。
# 先例：revoke_source(batch='last') 已是不透明句柄——角色从不需要知道批次号。本条是该模式的推广。
# 落空回执区分「注册表没有」vs「搜了也没有」（条件："两样我应对方式不一样"）。
_ANCHOR_REGISTRY_MAX = 30    # 按轮次衰减：只留近 30 条 + 每类常驻"最近一次写入"
_ANCHOR_REGISTRY: list = []  # 条目 {"ts","tool","kind","desc","ref"}；kind ∈ note_line/imp_line/art_id
_TOOL_META = None            # schema required + 域归属（3.3.a 校验门 / 3.3.c 必填参数用），惰性构建
_OPS_LOST_PENDING = {"domains": None}  # 3.3.b：卸载感知——刚失去的包，下一轮注入一次性 system 消息
_LAST_FC_CALLS: list = []    # 3.3.h③：上一轮实际调用过的工具名（状态头用事实校正"我刚才用过"惯性）

# 未装载写类工具此前可被绕过装载门直接执行（安全洞）——校验门拦下时按风险分账计数
_UNLOADED_WRITE_RISK = {"write_note", "write_importante", "write_note_index",
                        "write_importante_index", "draw_art", "space_door",
                        "write_paper", "rewrite_preface", "rewrite_profile", "rewrite_rules"}


def _tool_meta():
    """schema required + 域归属：schema registry（SEARCH_TOOLS/BILI_TOOLS/OPS）↔ 域的统一视图。"""
    global _TOOL_META
    if _TOOL_META is None:
        m = {}
        for t in SEARCH_TOOLS + BILI_TOOLS:
            f = t.get("function", {}) if isinstance(t, dict) else {}
            n = f.get("name")
            if n:
                m[n] = {"required": list((f.get("parameters") or {}).get("required") or []),
                        "domain": None}
        for dom, d in OPS_DOMAINS.items():
            for n in d["tools"]:
                m.setdefault(n, {"required": [], "domain": None})["domain"] = dom
        for n in OPS_CORE_TOOLS:
            m.setdefault(n, {"required": [], "domain": None})["domain"] = "core"
        _TOOL_META = m
    return _TOOL_META


def _tool_meta_of(name):
    return _tool_meta().get(name) or {"required": [], "domain": None}


def _anchor_register(tool: str, kind: str, desc: str, ref):
    try:
        _ANCHOR_REGISTRY.append({"ts": now_bj_str(), "tool": tool, "kind": kind,
                                 "desc": (desc or "").strip()[:60] or "（无描述）", "ref": ref})
        while len(_ANCHOR_REGISTRY) > _ANCHOR_REGISTRY_MAX:
            _ANCHOR_REGISTRY.pop(0)
        _ctr("anchor_registered")
    except Exception:
        pass


def _sanitize_receipt_anchors(result: str) -> str:
    """写入侧回执剥锚：行号/编号只留在注册表，回给角色的文本只留描述。"""
    result = re.sub(r"（当前共 \d+ 行，起始行=\d+）", "（已写入，锚在机器侧注册）", result or "")
    result = re.sub(r"索引已追加：行\d+「", "索引已追加：「", result or "")
    result = re.sub(r"画好了：\S+?（", "画好了（", result or "")
    return result


_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_num(s: str):
    s = (s or "").strip()
    if s.isdigit():
        return int(s)
    return _CN_NUM.get(s)


def _anchor_resolve(kind: str, token: str) -> dict:
    """描述/序数 → 真锚。只认注册表，不认角色的字面——编的引用在解析层必然落空。
    返回 {"status": ok/ambiguous/registry_miss/index_miss, "value":..., "candidates":[...], "desc":...}"""
    token = (token or "").strip()
    if not token:
        return {"status": "registry_miss", "value": None, "candidates": [], "desc": ""}
    ents = [e for e in _ANCHOR_REGISTRY if e["kind"] == kind]
    ents_rev = list(reversed(ents))   # 时间序倒排：最近的在前
    if not ents_rev:
        return {"status": "registry_miss", "value": None, "candidates": [], "desc": token}
    picked = None
    if re.search(r"最近|刚写|刚画|刚记|刚画好|刚写完|上一[条张幅]|最后一条|最新", token):
        picked = ents_rev[0]
    else:
        m = re.search(r"第\s*([0-9一二两三四五六七八九十]+)\s*[条张幅个]", token)
        if m:
            n = _cn_num(m.group(1))
            if n and 1 <= n <= len(ents_rev):
                picked = ents_rev[n - 1]
            else:
                return {"status": "registry_miss", "value": None, "candidates": [], "desc": token}
        else:
            hits = [e for e in ents_rev if (token in e["desc"]) or (e["desc"] in token and len(e["desc"]) >= 4)]
            if len(hits) == 1:
                picked = hits[0]
            elif len(hits) > 1:
                return {"status": "ambiguous", "value": None,
                        "candidates": [e["desc"] for e in hits[:3]], "desc": token}
            else:
                return {"status": "registry_miss", "value": None, "candidates": [], "desc": token}
    if picked is None:
        return {"status": "registry_miss", "value": None, "candidates": [], "desc": token}
    if kind == "art_id":
        return {"status": "ok", "value": picked["ref"], "candidates": [], "desc": picked["desc"]}
    # note_line / imp_line：注册表存身份（摘要），使用时经当前索引重查现行行号
    ref = picked.get("ref") or {}
    part = ref.get("part") or ("note" if kind == "note_line" else "importante")
    idx = _notes_index if part == "note" else _importante_index
    try:
        entries = idx.list_entries(part=part)
    except Exception:
        entries = []
    for e in entries:
        if (e.get("summary") or "") == ref.get("summary"):
            return {"status": "ok", "value": e["line"], "candidates": [], "desc": picked["desc"]}
    return {"status": "index_miss", "value": None, "candidates": [picked["desc"]], "desc": picked["desc"]}


def _anchor_miss_text(res: dict) -> str:
    """落空回执（条件：要说清是「注册表没有」还是「搜了也没有」，两样应对方式不一样）。"""
    if res["status"] == "registry_miss":
        return ("【解析落空·未执行】注册表里没有能对上这个引用的东西——最近几轮的写入/返回里都没有。"
                "用描述再说一次（比如「今天写的关于××的那条」），或者不带编号自己翻。")
    if res["status"] == "ambiguous":
        return ("【解析歧义·未执行】这个描述对上了好几条，你指哪个：\n- " + "\n- ".join(res["candidates"]))
    return ("【解析落空·未执行】注册表里有「" + (res["candidates"][0] if res["candidates"] else "")
            + "」的记录，但按当前索引重查不到了（可能索引漂移没跟上）。"
            "用 read_notes 按关键词搜一下那条还在不在。")


def _anchor_apply_ref(func_name: str, args: dict):
    """引用侧解析：角色给的描述/序数（args.ref）→ 查注册表 → 机械回填真锚参数。
    返回 None（已回填或无需解析，继续执行）或错误文本（落空，不执行）。"""
    ref = args.get("ref")
    if isinstance(ref, str) and ref.strip():
        if func_name == "read_note_entries":
            res = _anchor_resolve("note_line", ref)
        elif func_name == "read_importante_entries":
            res = _anchor_resolve("imp_line", ref)
        elif func_name == "annotate_note":
            res = _anchor_resolve("note_line", ref) if not str(args.get("line_no") or "").strip().isdigit() \
                else {"status": "ok", "value": int(args["line_no"]), "candidates": [], "desc": ""}
        elif func_name == "view_art":
            res = _anchor_resolve("art_id", ref)
        else:
            res = None
        if res is not None:
            if res["status"] != "ok":
                _ctr("anchor_miss_" + res["status"])
                return _anchor_miss_text(res)
            _ctr("anchor_resolved")
            if func_name in ("read_note_entries", "read_importante_entries"):
                args["lines"] = [res["value"]]
            elif func_name == "annotate_note":
                args["line_no"] = res["value"]
            elif func_name == "view_art":
                args["art_id"] = res["value"]
    else:
        # 无 ref：view_art 的 art_id 若不是编号形态，也走注册表（不认识角色的字面描述当编号）
        if func_name == "view_art":
            aid = str(args.get("art_id") or "").strip()
            if aid and not re.match(r"^\d{8}_\d{6}_[0-9a-f]{6}$", aid):
                res = _anchor_resolve("art_id", aid)
                if res["status"] != "ok":
                    _ctr("anchor_miss_" + res["status"])
                    return _anchor_miss_text(res)
                _ctr("anchor_resolved")
                args["art_id"] = res["value"]
    return None


def _startup_tool_consistency_check():
    """3.3.e 启动一致性（DSH boot-crash triage 语义）：schema 注册表 ↔ 分发分支双向核对，
    漂移启动即报，不用等运行时才以「未知工具」暴露。纯机械比对，零 LLM。"""
    try:
        # S13 适配：拆分后分发分支（func_name==）一分为二——本文件（_ops_handle）+
        # coc 侧 _chat_with_tools 的执行分支（S14 迁 runtime/chatloop.py，与本文件同包同目录）。
        # 原逻辑读 coc 全文，双文件拼接保持比对语义不变。
        _here = os.path.dirname(os.path.abspath(__file__))
        src = ""
        for _p in (os.path.abspath(__file__), os.path.join(_here, "chatloop.py")):  # S14：chatloop 的执行分支迁出 coc（同包目录）
            with open(_p, "r", encoding="utf-8") as f:
                src += f.read()
        dispatched = set(re.findall(r'func_name\s*==\s*"(\w+)"', src))
        dispatched |= set(_BILI_TOOL_NAMES) | {"ops"}
        schema_names = set(_tool_meta().keys()) | {"ops"}
        dispatch_only = sorted(n for n in dispatched if n not in schema_names)
        schema_only = sorted(n for n in schema_names if n not in dispatched)
        if dispatch_only:
            log_msg(f"[启动一致性⚠] 分发有分支但 schema 没注册（运行时会以未知工具暴露）：{dispatch_only}")
        if schema_only:
            log_msg(f"[启动一致性⚠] schema 注册了但分发没有分支（死工具，永远未知工具）：{schema_only}")
        if dispatch_only or schema_only:
            _ctr("tool_registry_drift")
        else:
            log_msg("[启动一致性] schema 注册表 ↔ 分发分支 双向一致 ✓")
    except Exception as e:
        log_msg(f"[启动一致性] 检查失败（不影响启动）：{e}")
