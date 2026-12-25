# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""工具分发的 ops 域、锚点中间层与启动一致性检查。
ops 域按对话空闲时间装载与清空，并生成注入系统提示的工具状态行；锚点中间层把模型给出的描述或序号解析为注册表中的真实锚值，解析失败时返回说明文本。
bot_mode 经 state.get_bot_mode() 现取，_LAST_FC_CALLS 与 chatloop 共享同一 list 对象；依赖方向为 tools.py / bili_host.py → 本文件，单向无环。"""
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
from runtime.tools import SEARCH_TOOLS, BILI_TOOLS, FEISHU_TOOLS, _BILI_TOOL_NAMES, _FEISHU_TOOL_NAMES  # _BILI_TOOL_NAMES/_FEISHU_TOOL_NAMES 供启动一致性检查使用
from runtime.bili_host import _bili_dynamic_tools


# ---------- 工具分发：按域装载 ----------
# 工具不再全量平铺，改为“常驻 core + 按域装载”：
# - 每轮请求只带 core 与 ops；模型调用 ops(domain=...) 后，下一轮并入该域工具定义
# - rp 模式默认并入 game 域；本地只读模式与白名单求交集
# - 新对话（30 分钟无活动）自动回到 core 基线；不支持卸载
# - fail-open：未登记进 core 或域的工具保持常驻，不因分发机制丢失

OPS_IDLE_RESET_SEC = 1800   # 距上次活动超过该秒数视为新对话，已装载域清空

OPS_CORE_TOOLS = (
    "web_search", "read_search_history", "fetch_url",
    "write_note", "write_importante", "read_dream",
    "read_importante", "read_importante_entries",
    "read_notes", "read_note_entries",
    "read_changelog",
    "recall_memory", "recall_sessions",
    "recall_sunk",        # 分层归档记录检索：支持时间与关键词两种方式，常驻
    "read_ledger_span",   # 时间锚：按时间窗读取 L0 原文，摘要条目可沿锚回查，常驻只读
    "read_timeline",      # 时间树：某月逐天目录，先看目录再翻原文，常驻只读
    "read_threads",       # 话题目录：某话题逐条目录，先看目录再按条翻，常驻只读
    "correct_topic",      # 纠正机器标注的 topic（八词内或撤销归档），写工具，只改该字段
    "verdict_feel",       # 确认 feel_ai 草稿（通过即转为正式内容，否则保持草稿），写工具
    "annotate_note",      # 笔记批注：需要随时可用，故常驻
    "revoke_source",      # 来源撤销：需随时可调用，装入域会遗漏（调用仅生成提议，执行由 !销账 完成）
    "read_revoke_log",    # 销账清单：要求可随时查询，常驻只读
    "read_anchor_evolution",  # 锚演化记录：随时查看锚的变动情况，常驻只读，不含建议
    "source_ledger_stats",
    "find_images",        # 收件箱：翻用户以前发的图（不然每次都要重发）
    "view_image",         # 收件箱：回看某张图，图直接进上下文
)

OPS_DOMAINS = {
    "memory": {
        "desc": "记忆深挖：全文读取、钉选/索引改写、前言/人格/守则重写（低频大动作）",
        "tools": ("read_notes_full", "read_importante_full", "write_note_index",
                  "write_importante_index", "rewrite_preface", "rewrite_profile", "rewrite_rules"),
    },
    "game": {
        "desc": "文字游戏：剧情推进、游玩记忆/检查点、空间门",
        "tools": ("play_game", "read_game_memory", "read_game_checkpoint",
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
    "feishu": {
        "desc": "飞书办公：云文档/云盘/表格/素材库(多维表格)/日历，以及主动发卡片",
        "tools": tuple(sorted(_FEISHU_TOOL_NAMES)),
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
    """返回销账状态的一行说明：优先未确认的提议，其次 7 天内最近一次已生效的销账。

    读取 revoke_log.jsonl 尾部；同一批次已有后续 done 记录时，该提议不再算待确认。
    任何异常都返回空串，不影响状态头生成。
    """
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
    """生成每轮注入系统提示的工具状态头：已装载的域、上轮实际调用的工具、房间门状态、
    销账状态与改动条例的引导。

    模型看不到工具表的变更，只能依赖这一行获知装载状态，否则会在域被清空后继续调用已卸载的工具。
    """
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
    # 状态头列出上轮实际调用的工具，用事实校正模型的调用记忆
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
        # 每轮重复注入的高暴露文案会被模型逐字复读，因此该规则文案不放入每轮状态头。
        # 规则告知改由两处事件驱动通道承担：违规当轮的守卫纠正语，以及 changelog 通报。
        "改动条例：想知道「系统这边改了什么」，调 read_changelog（core 常驻）：mode=粗览/详细/历史；"
        "版本更新后的首次启动会自动把全文读给你。"
    )


def _ops_reset_if_idle(now=None):
    """空闲重置判定：距上次活动超过 OPS_IDLE_RESET_SEC 秒时清空已装载域，回到 core 基线。

    清空时把失去的域记入 _OPS_LOST_PENDING，由后续提示告知模型；因为 schema 只能阻止调用
    不存在的工具，无法阻止调用刚刚被清空的工具。函数同时更新最后活动时间。
    """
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
    """返回本次请求应携带的工具定义：core + ops + 已装载域（rp 模式另挂 game 域）。

    本地模式与只读白名单取交集；未登记到 core 或任何域的工具默认保留，避免被分发机制丢弃。
    """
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
    all_tools = SEARCH_TOOLS + BILI_TOOLS + FEISHU_TOOLS
    return [t for t in all_tools if t.get("function", {}).get("name") in names] + [OPS_TOOL_DEF]


def _ops_handle(args: dict, local_mode: bool) -> str:
    """执行 ops 工具：装载指定域或列出域目录；domain 为空或为 list 时返回目录。"""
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


# ---------- 锚解析中间层（不透明标识） ----------
# 行号与画作编号不进入上下文：编号一旦出现在上下文中，模型就可能生成不存在的编号。
# 写入侧回执只保留描述、不带编号，锚记入宿主侧注册表（模型不可见）；
# 引用侧模型只用描述或序数（“我刚写的那条”“第2条”），分发器查注册表解析成真实锚再执行。
# 解析只依据注册表、不依据模型给出的字面，因此不存在的引用必然解析失败。
# 注册表保存稳定身份（摘要/标题）而非易变行号；使用时经当前索引重查行号，避免用旧行号改错行。
# revoke_source(batch='last') 已是同类不透明标识，模型无需知道具体批次号，此处沿用该模式。
# 解析失败的回执区分“注册表无对应项”与“索引中已查不到”，两者需要不同处理。
_ANCHOR_REGISTRY_MAX = 30    # 按轮次衰减：只留近 30 条 + 每类常驻"最近一次写入"
_ANCHOR_REGISTRY: list = []  # 条目 {"ts","tool","kind","desc","ref"}；kind ∈ note_line/imp_line/art_id
_TOOL_META = None            # schema required 与域归属，惰性构建
_OPS_LOST_PENDING = {"domains": None}  # 卸载感知：刚失去的域，下一轮注入一次性 system 消息
_LAST_FC_CALLS: list = []    # 上一轮实际调用过的工具名（状态头据此校正调用记忆）

# 未装载的写类工具可能被绕过装载直接执行，校验拦截时按风险计数
_UNLOADED_WRITE_RISK = {"write_note", "write_importante", "write_note_index",
                        "write_importante_index", "draw_art", "space_door",
                        "write_paper", "rewrite_preface", "rewrite_profile", "rewrite_rules"}


def _tool_meta():
    """返回各工具的必填参数与所属域：把 schema 注册表（SEARCH_TOOLS / BILI_TOOLS）与
    OPS_DOMAINS 合成统一视图，结果缓存在 _TOOL_META。"""
    global _TOOL_META
    if _TOOL_META is None:
        m = {}
        for t in SEARCH_TOOLS + BILI_TOOLS + FEISHU_TOOLS:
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
    """把回执中的行号与编号去掉：锚只保留在注册表，回给模型的文本只留描述。"""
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
    """把描述或序数解析为注册表中的真实锚，返回状态字典。

    只认注册表，不采信模型给出的字面值，因此编造的引用必然落空。返回的 status 为
    ok / ambiguous / registry_miss / index_miss，另含 value、candidates 与 desc。
    note_line 与 imp_line 存的是摘要身份，命中后按当前索引重查现行行号。
    """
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
    """把解析落空的结果转成回执文本，区分注册表中没有该引用与索引重查不到两种情况。"""
    if res["status"] == "registry_miss":
        return ("【解析落空·未执行】注册表里没有能对上这个引用的东西——最近几轮的写入/返回里都没有。"
                "用描述再说一次（比如「今天写的关于××的那条」），或者不带编号自己翻。")
    if res["status"] == "ambiguous":
        return ("【解析歧义·未执行】这个描述对上了好几条，你指哪个：\n- " + "\n- ".join(res["candidates"]))
    return ("【解析落空·未执行】注册表里有「" + (res["candidates"][0] if res["candidates"] else "")
            + "」的记录，但按当前索引重查不到了（可能索引漂移没跟上）。"
            "用 read_notes 按关键词搜一下那条还在不在。")


def _anchor_apply_ref(func_name: str, args: dict):
    """解析 args.ref 指向的引用并回填真实参数。

    返回 None 表示无需解析或已回填、可继续执行；返回字符串表示解析落空，该文本作为
    执行结果，不再调用工具。
    """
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
                if func_name == "view_art":
                    # 注册表落空不算失败：space_view_art 自己能按「最近/第N张/关键词」再解析一次
                    return None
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
                if res["status"] == "ok":
                    _ctr("anchor_resolved")
                    args["art_id"] = res["value"]
                # 落空：保留原字面描述，交给 space_view_art 的关键词解析
    return None


def _startup_tool_consistency_check():
    """启动时双向核对 schema 注册表与分发分支，发生漂移时在启动日志中报出，不等待运行期才暴露。

    统计本文件与 chatloop.py 中被 func_name == "..." 匹配到的工具名，再加上 bili 动态工具与 ops。
    检查失败只记日志，不影响启动。
    """
    try:
        # 分发分支分为两处：本文件的 _ops_handle 与 runtime/chatloop.py 中的执行分支。
        # 两文件拼接后比对，与原先读取单一文件时的语义一致。
        _here = os.path.dirname(os.path.abspath(__file__))
        src = ""
        for _p in (os.path.abspath(__file__), os.path.join(_here, "chatloop.py")):  # chatloop.py 与本文件同目录，含另一处执行分支
            with open(_p, "r", encoding="utf-8") as f:
                src += f.read()
        dispatched = set(re.findall(r'func_name\s*==\s*"(\w+)"', src))
        dispatched |= set(_BILI_TOOL_NAMES) | set(_FEISHU_TOOL_NAMES) | {"ops"}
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
