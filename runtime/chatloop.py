# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.chatloop —— Function Calling 工具循环 _chat_with_tools。

循环流程：装载工具清单 → 分发执行工具调用 → 事实校验（画作编号/产出声明/引用出处）→
锚注册与回执改写 → 必要时强制写入 → 返回最终文本。另含每轮清空外部 URL 追踪集合的
reset_external_url_tracker 与行号列表钳制 _clamp_line_numbers。
"""
import asyncio
import json
import re

import source_ledger          # 来源记录：视觉识别/文字游戏等外部接口的成败流水（source_ledger.jsonl）

from runtime.config import (MODEL, MODEL_THINK, SEARCH_MAX_ROUND, SPACE_PAPER_FILE,
                            SPACE_PROMPT_TAIL, SPACE_WINDOW_FILE)
from runtime.logging_sec import log_msg
from runtime.llm import llm_post, _net_probe, _backup_ready, llm_last_local
from runtime.webfetch import web_search, read_search_history, fetch_url, _external_urls_in_turn
from runtime.space import (space_door_set, space_draw_art, space_list_arts, space_view_art_raw,
                           space_write_paper, _space_door_read, _space_tail, _SP_ART_LOCK)
from runtime.inbox import find_images, list_images_text, view_image_data
from runtime.feishu_work import handle_tool_call as feishu_work_call
from runtime import text_game
from runtime.text_game import read_game_memory, read_game_checkpoint, list_game_checkpoints
from runtime.probe import read_dreams
from runtime.common import _ctr, _clamp_int
from runtime.notes import (_notes_index, _importante_index, _auto_rebuild_index, annotate_note,
                           append_note, append_importante, read_notes, read_importante,
                           read_notes_full, read_importante_full, TXT_FULL_READ_MAX_CHARS)
from runtime.tiered import (tiered_memory, read_changelog, recall_memory, recall_sunk,
                            read_threads_text, read_l3_facts_text,
                            revoke_source, read_revoke_log,
                            rewrite_preface, rewrite_profile, rewrite_rules)
from runtime.diary import QA_ROLLING_FILE, recall_sessions
from runtime.guards import (_art_claim_in, _art_fake_ids, _annotate_art_claim, _sanitize_art_claim,
                            _ART_GUARD_LAST, _claim_violations, _annotate_claim, _sanitize_claim,
                            _CLAIM_GUARD_LAST, _quote_violations, _QUOTE_WRITE_HINT_RE,
                            _DRAW_SCAFFOLD_NONE, _DRAW_SCAFFOLD_OK, _CLAIM_READ_TOOLS,
                            _GUARD_SWALLOW_RECEIPT,  # 守卫连续三次拦截
                            guard_round_begin, guard_round_end, guard_trip,
                            guard_should_swallow, guard_swallowed)
from runtime.ops import (_ops_dispatch_tools, _ops_handle, _ops_state, _OPS_LOST_PENDING,
                         _UNLOADED_WRITE_RISK, _LAST_FC_CALLS, OPS_DOMAINS,
                         _anchor_apply_ref, _anchor_miss_text, _anchor_register, _anchor_resolve,
                         _sanitize_receipt_anchors, _tool_meta_of)
from runtime.tools import analyze_video, _BILI_TOOL_NAMES
from runtime.bili_host import _bili_note_session, _bili_tool_execute
from runtime.state import get_loop
from runtime import ledger_anchor, anchor_evolution


# _external_urls_in_turn / track_external_url 定义在 runtime/webfetch.py，
# 经顶部 from-import 共享同一 set 对象，本文件 .clear() 与迭代照常生效


def reset_external_url_tracker() -> None:
    """每轮 AI 调用开始时清空外部 URL 追踪器"""
    _external_urls_in_turn.clear()


# ---------- 工具入口钳制 ----------
# _clamp_int 定义在 runtime/common.py，经顶部 from-import 导入


def _clamp_line_numbers(lines, max_n: int = 20) -> list:
    """read_note_entries / read_importante_entries 的行号列表钳制：
    只保留正整数、去重保序、最多 max_n 个，避免超长列表造成资源占用。"""
    if not isinstance(lines, list):
        return []
    out, seen = [], set()
    for x in lines:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v < 1 or v in seen:
            continue
        seen.add(v)
        out.append(v)
        if len(out) >= max_n:
            break
    return out


def _chat_with_tools(messages: list, temperature: float = 0.5, force_note=False, note_ctx: dict = None) -> str:
    """带 Function Calling 的模型调用：执行工具并循环，返回最终文本。
    force_note=True 时强制 write_note；传字符串（如 "write_importante"）时强制调用该工具；
    强制轮未调用工具时会补一条指令再强制一次（最多 2 次），避免只声明未写入。"""
    force_tool = force_note if isinstance(force_note, str) else ("write_note" if force_note else None)
    _ART_GUARD_LAST["fired"] = False
    _ART_GUARD_LAST["memory_text"] = None
    _CLAIM_GUARD_LAST["fired"] = False
    _CLAIM_GUARD_LAST["memory_text"] = None
    guard_round_begin()   # 本轮 dirty 标记清零（streak 清零在各出口做）
    # 每轮 AI 调用开始时清空外部来源 URL 追踪器
    reset_external_url_tracker()
    _avail_tools = set()    # 本轮请求实际携带的工具名：纠正语只能指向本轮确实可用的工具
    _rej_count = {}         # 同一工具名连续被校验门拒绝的次数（本次调用内）
    _round_call_names: list = []   # 本轮实际调用的工具名（收尾写进 _LAST_FC_CALLS）
    _tool_ctx = {"round": _round_call_names, "last": _LAST_FC_CALLS}  # 工具声明比对所用的本轮/上轮调用记录
    search_count = 0
    art_count = 0            # 一回合最多画一张，避免一次对话里连着画很多
    art_ok = False           # 本轮 draw_art 是否真的成功产出（用于拦截画作声明）
    art_retry = 0            # 画作幻觉重来次数（最多 1 次）
    claim_retry = 0          # 产出声明幻觉重来次数（最多 1 次）
    quote_retry = 0          # 引用校验重试次数（最多 1 次）
    read_used = False        # 本轮是否真的执行过读取类工具（"翻了/查了"比对用）
    wrote_note = False
    force_attempts = 0
    need_force = bool(force_tool)
    # 走本地回退模型时按只读白名单过滤（ops 分发：core + 已装载域 + ops 调度器）
    # 调用方（如飞书收图）可能在首条消息里就带了图片 → 直接切到支持图片的 MODEL
    _img_in_ctx = any(
        isinstance(m.get("content"), list)
        and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
        for m in (messages or []) if isinstance(m, dict)
    )
    # 轮数 = 搜索额度 + 8 轮固定往返（绘图/看图类多步任务需要更多往返）
    for _ in range(SEARCH_MAX_ROUND + 8):
        _local_mode = llm_last_local() or (not _net_probe() and not _backup_ready())
        _mode = "forced" if (need_force and not _local_mode) else "auto"
        if _mode == "forced":
            force_attempts += 1
        need_force = False
        _payload_tools = _ops_dispatch_tools(_local_mode)
        _avail_tools = {t.get("function", {}).get("name", "")
                        for t in _payload_tools if isinstance(t, dict)}
        # 卸载感知：刚清空的包在下一轮上下文写一条一次性 system 消息，列出失去的工具。
        # （messages 本轮内持久、轮间不持久，因此该消息天然只出现一次）
        if _OPS_LOST_PENDING.get("domains"):
            _lost = _OPS_LOST_PENDING["domains"]
            _lost_tools = sorted(t for d in _lost
                                 for t in (OPS_DOMAINS.get(d, {}).get("tools") or ()))
            messages.append({"role": "system", "content": (
                "【工具变动】距上一段对话已超过 30 分钟，以下包已自动卸载，这些工具现在调不了："
                + "、".join(_lost_tools)
                + "。需要时先调 ops(domain=\"包名\") 重新装载——装载之前不要凭「我刚才用过」的记忆去调它们。"
                  "刚失去的包：" + "、".join(_lost))})
            _OPS_LOST_PENDING["domains"] = None
            _ctr("unload_notified")
        payload = {
            "model": MODEL if _img_in_ctx else MODEL_THINK,
            "messages": messages,
            "temperature": temperature,
            "tools": _payload_tools,
            "tool_choice": ({"type": "function", "function": {"name": force_tool}}
                            if _mode == "forced" else "auto"),
        }
        try:
            # 带图请求禁止落本地纯文本模型：本地分支会把图片替换成 "[图片]" 后编造画面
            data = llm_post(payload, 80, allow_local=not _img_in_ctx)
        except Exception as e:
            guard_round_end()   # 异常出口同样清零
            return f"【AI异常】{e}"
        choice = data.get("choices", [{}])[0]
        msg = choice.get("message", {})
        tool_calls = msg.get("tool_calls")
        # 诊断日志：记录每轮 tool_choice 模式 / finish_reason / 实际请求的工具，便于排查仅声明未调用的情况
        try:
            _names = [tc.get("function", {}).get("name", "?") for tc in (tool_calls or [])]
            log_msg(f"[FC] mode={_mode} finish={choice.get('finish_reason')} "
                    f"tool_calls={_names}" + (" local=readonly" if _local_mode else ""))
        except Exception:
            pass
        if not tool_calls:
            # 强制轮却没调用工具 → 补一条强硬指令，再强制一次（最多 2 次）
            if _mode == "forced" and not wrote_note and force_attempts < 2:
                messages.append({
                    "role": "system",
                    "content": f"⚠️你刚才没有调用 {force_tool} 工具，文件不会有任何变化。"
                               f"现在必须真正调用 {force_tool}，把内容写下来；"
                               "只调用工具，不要用文字假装写了。",
                })
                need_force = True
                continue
            _final_text = msg.get("content", "") or ""
            # 拦截「胡编编号」：本轮没有成功的 draw_art，文本里却出现索引中不存在的画作编号
            if not art_ok and _art_claim_in(_final_text):
                _reason = f"引用了不存在的画作编号 {','.join(_art_fake_ids(_final_text))}"
                _streak = guard_trip("art")   # 本轮首次检出计 1 条 streak
                if guard_should_swallow("art"):
                    # 连续拦截：同一守卫连续第 N 条消息触发、纠正语已无效，改为丢弃回复并返回固定回执。
                    # 用户收到固定机械回执；记忆层仍落标注版（_ART_GUARD_LAST 机制不变）。
                    log_msg(f"[画作幻觉] 连续{_streak}条消息触发，不再喂纠正语——吞句改发机械回执")
                    _ART_GUARD_LAST["fired"] = True
                    _ART_GUARD_LAST["memory_text"] = _annotate_art_claim(_final_text)
                    _final_text = _GUARD_SWALLOW_RECEIPT
                    guard_swallowed("art")
                elif art_retry < 1:
                    art_retry += 1
                    log_msg(f"[画作幻觉] 未调用 draw_art 却{_reason}，已拦下让它重来")
                    # 纠正语按工具可用性改写：draw_art 不在本轮工具表里时，"真正调用 draw_art"
                    # 是模型无法执行的指令，只会引出下一个编造的编号
                    if "draw_art" in _avail_tools:
                        _fix = "要么现在真正调用 draw_art 画一张，要么如实说明。不要再引用不存在的编号。"
                    else:
                        _fix = ("画画的工具 draw_art 此刻不在你的工具表里（ops 的包 30 分钟无活动会清空）。"
                                "先调用 ops 装载 media 包，下一轮再调 draw_art；装载好之前不许提任何编号。")
                    messages.append({"role": "assistant", "content": _final_text})
                    messages.append({"role": "user", "content": (
                        "【系统拦截】你刚才提到的画作编号在房间索引里不存在，"
                        "这一轮系统也没有收到任何 draw_art 调用，画并没有生成。"
                        "请重新回答：" + _fix)})
                    continue
                else:
                    log_msg(f"[画作幻觉] 重来后仍未调用 draw_art（{_reason}），已把含胡编编号的话吞掉")
                    _ART_GUARD_LAST["fired"] = True
                    _ART_GUARD_LAST["memory_text"] = _annotate_art_claim(_final_text)
                    _final_text = _sanitize_art_claim(_final_text)
                    _ctr("guard_art_blocked")   # 守卫拦截计数
            # 产出声明比对：声称"记了/翻了/调了/装上了"但本轮没有对应工具调用时拦下重来（最多 1 次）
            _viol = _claim_violations(_final_text, wrote_note, read_used, art_ok, _tool_ctx)
            if _viol:
                _streak = guard_trip("claim")   # 本轮首次检出计 1 条 streak
            if _viol and guard_should_swallow("claim"):
                # 连续拦截（声明守卫当前由 CLAIM_GUARD_ENABLED=False 关闭，代码保留，开启即生效）
                log_msg(f"[声明幻觉] 连续{_streak}条消息触发，不再喂纠正语——吞句改发机械回执")
                _CLAIM_GUARD_LAST["fired"] = True
                _CLAIM_GUARD_LAST["memory_text"] = _annotate_claim(_final_text, wrote_note, read_used, art_ok, _tool_ctx)
                _final_text = _GUARD_SWALLOW_RECEIPT
                guard_swallowed("claim")
            elif _viol and claim_retry < 1:
                claim_retry += 1
                _ctr("guard_claim_blocked")   # 守卫拦截计数
                _kinds = "、".join(sorted({k for k, _ in _viol}))
                log_msg(f"[声明幻觉] 未调用对应工具却声称已{_kinds}（{'；'.join(s[:30] for _, s in _viol[:3])}），拦下重来")
                messages.append({"role": "assistant", "content": _final_text})
                # 错误回执采用机械指令，不邀请对话：给"如实改口"选项会产生无调用记录支撑的改口声明，
                # 这类声明能通过守卫并落盘，因此只提供调用工具这一条出路。
                # 分流：写声明走写路径纠正（"对应工具"有歧义，会诱导模型改调 read_notes，
                # 使写任务漂移成读任务并复读上一答）；读/调类维持通用文本。
                if any(k in ("write", "bare_write") for k, _ in _viol):
                    messages.append({"role": "user", "content": (
                        "【系统】上一条回复声称写进{{NOTEBOOK_NAME}}/重要事件，但这一轮没有任何写工具调用，已丢弃。"
                        "真的调用 write_note（或 write_importante）写入，拿到写入成功的返回再回答；"
                        "写的内容就是用户本轮让你记的那件事，别丢。"
                        "不要道歉、不要复述刚才的话、不要解释。")})
                else:
                    messages.append({"role": "user", "content": (
                        "【系统】上一条回复未通过账本核对，已丢弃。"
                        "直接调用对应工具，拿到返回再回答。"
                        "不要道歉、不要复述刚才的话、不要解释。")})
                continue
            elif _viol:
                log_msg(f"[声明幻觉] 重来后仍含未兑现声明，发用户/进记忆均为干净版，标注版只进审计日志")
                _ctr("claim_gap")   # 漏网计数，用于月度趋势与人工核查日志
                _CLAIM_GUARD_LAST["fired"] = True
                _CLAIM_GUARD_LAST["memory_text"] = _annotate_claim(_final_text, wrote_note, read_used, art_ok, _tool_ctx)
                _final_text = _sanitize_claim(_final_text, wrote_note, read_used, art_ok, _tool_ctx)
            # 引用核对：日期/引语在上下文中查无出处时拦下，要求先真实检索。
            # 比对底本需拼入工具调用参数：刚通过 annotate_note 写下的批注正文在 arguments 里，
            # 不拼进来会把刚写的字当成无出处引用
            _q_backed = "\n".join(
                str(m.get("content") or "") +
                "".join(str(((tc.get("function") or {}).get("arguments")) or "")
                        for tc in (m.get("tool_calls") or []))
                for m in messages if isinstance(m, dict))
            _qviol = _quote_violations(_final_text, _q_backed, read_used)
            if _qviol and quote_retry < 1:
                quote_retry += 1
                _ctr("guard_quote_blocked")
                _is_write = any(_QUOTE_WRITE_HINT_RE.search(s) for s, _ in _qviol)
                if _is_write:
                    # 写声明走写路径纠正：让模型真的调用写工具，避免被"先真实检索"引到读路径，
                    # 导致写任务丢失并复读上一答
                    log_msg(f"[引用对账] 写声明无账本（引用层），拦下要求真写：{'；'.join(s for s, _ in _qviol[:3])}")
                    messages.append({"role": "assistant", "content": _final_text})
                    messages.append({"role": "user", "content": (
                        "【系统】你声称已经写进了{{NOTEBOOK_NAME}}/重要事件，但这一轮系统没有收到任何写工具调用，这条回复已丢弃。"
                        "真的调用 write_note（或 write_importante）把内容写进去，拿到写入成功的返回后再回答；"
                        "不打算真写就一个字都不提写。写的内容就是用户本轮让你记的那件事，别丢。")})
                else:
                    log_msg(f"[引用对账] 未翻先引（{'；'.join(f'{s}·{r}' for s, r in _qviol[:3])}），拦下要求先真翻")
                    messages.append({"role": "assistant", "content": _final_text})
                    messages.append({"role": "user", "content": (
                        "【系统】你刚才引用了上下文里没有出处的具体日期或原话，已丢弃。"
                        "先调用读取类工具（read_notes / read_importante / read_note_entries / recall_memory）"
                        "真正查证，拿到返回后再回答；不许凭印象重说一遍，翻不到就说翻不到；"
                        "查证完把用户原本要办的事办完。不要道歉、不要复述刚才的话、不要解释。")})
                continue
            if _qviol:
                _ctr("quote_gap")   # 漏网计数：重来一次后仍无出处的引用，另由审计日志记录
                log_msg(f"[引用对账] 重来后仍有无出处引用（{'；'.join(s for s, _ in _qviol[:3])}），计数放行")
            _LAST_FC_CALLS[:] = _round_call_names   # 空轮表示上一轮没有调用工具
            guard_round_end()   # 本轮零检出的守卫 streak 清零
            return _final_text
        # 执行工具调用
        messages.append(msg)  # 保留 assistant 的 tool_calls 消息
        _round_imgs = []    # 本轮工具产出的图片（base64），等全部 tool 消息落完再统一追加
        for tc in tool_calls:
            func_name = tc.get("function", {}).get("name", "")
            try:
                args = json.loads(tc.get("function", {}).get("arguments", "{}"))
            except Exception:
                args = {}
            _tool_img = ""      # 工具结果附带要直接给模型看的图（base64，目前只有 view_art 用）
            # 闭世界校验：工具名不在本轮 _avail_tools 中时不执行任何逻辑。
            # 幻觉调用不经过任何上游校验，因此必须先做闭世界校验再分发，
            # 否则未装载的写类工具可被绕过装载检查直接执行。
            if func_name not in _avail_tools:
                _ctr("tool_not_found")
                if func_name in _UNLOADED_WRITE_RISK:
                    _ctr("unloaded_exec_blocked")
                _rej_count[func_name] = _rej_count.get(func_name, 0) + 1
                dom = _tool_meta_of(func_name).get("domain")
                avail = "、".join(sorted(n for n in _avail_tools if n)) or "（无）"
                if _rej_count.get(func_name, 0) >= 2:
                    _ctr("gate_repeat")   # 连拒升级：同名工具第二次被拒
                    head = f"⛔第二次拒绝同一个名字：停止重试「{func_name}」——重试不会变，它不在这轮工具表里。"
                else:
                    head = f"【工具未装载·未执行】「{func_name}」不在本轮工具表里，什么都没有执行。"
                if dom and dom != "core":
                    body = (f"它属于「{dom}」包：先调 ops(domain=\"{dom}\") 装载，下一轮就能调。"
                            "如果装载后仍不行，说明是历史改名/不存在的名字，改用当前可用清单里的工具。")
                elif dom == "core":
                    body = "它不是 core 常驻工具，也可能是历史改名/已下架——改用当前可用清单里最接近的工具。"
                else:
                    body = "这个名字在 schema 里不存在——可能从来没有过。"
                result = f"{head}\n现在可用的：{avail}\n{body}"
                log_msg(f"[校验门] {func_name} 未装载被拒（第{_rej_count.get(func_name, 0)}次）")
                messages.append({"role": "tool", "tool_call_id": tc.get("id"), "content": result})
                continue
            # 必填参数校验：缺少 required 参数时返回结构化错误，
            # 不再静默以空值执行、让工具函数自行猜测
            _missing = [k for k in _tool_meta_of(func_name)["required"]
                        if args.get(k) is None
                        or (isinstance(args.get(k), str) and not args.get(k).strip())]
            if _missing:
                _ctr("param_missing")
                result = (f"【缺必填参数·未执行】{func_name} 缺少必填参数：" + "、".join(_missing)
                          + "。补上后重新调用；不确定就如实说不确定，不要编。")
                log_msg(f"[必填参数] {func_name} 缺 {_missing}，拒绝执行")
                messages.append({"role": "tool", "tool_call_id": tc.get("id"), "content": result})
                continue
            _round_call_names.append(func_name)
            # 引用侧：描述/序数（ref）经注册表解析成真实锚；解析落空则不执行
            _ref_err = _anchor_apply_ref(func_name, args)
            if _ref_err is not None:
                messages.append({"role": "tool", "tool_call_id": tc.get("id"), "content": _ref_err})
                continue
            _bili_note_session(messages)   # bili 工具使用：识别当前会话（群号/私聊 QQ），其他工具不受影响
            if func_name == "ops":
                result = _ops_handle(args, _local_mode)
                log_msg(f"[ops] domain={args.get('domain', '')!r} mounted={sorted(_ops_state['mounted'])}")
            elif func_name == "web_search":
                search_count += 1
                if search_count > SEARCH_MAX_ROUND:
                    result = "搜索次数已达上限，请基于已有信息回答"
                else:
                    result = web_search(args.get("query", ""), refresh=bool(args.get("refresh")))
                    log_msg(f"[搜索] query={args.get('query','')!r} refresh={bool(args.get('refresh'))} 轮次={search_count}")
            elif func_name == "read_search_history":
                try:
                    _sh_recent = int(args.get("recent", 0) or 0)
                except Exception:
                    _sh_recent = 0
                result = read_search_history(_sh_recent, args.get("query", ""))
                log_msg(f"[搜索账本] read_search_history recent={_sh_recent} query={args.get('query','')!r} 返回 {len(result)} 字")
            elif func_name == "fetch_url":
                result = fetch_url(args.get("url", ""))
            elif func_name == "write_note":
                if note_ctx is not None and note_ctx.get("limit_reached"):
                    result = "【系统】今日通过空闲询问写{{NOTEBOOK_NAME}}的次数已用完（每天上限 5 次），本次不再写入。请改用 [发消息] 或 [不发]。"
                    log_msg("[{{NOTEBOOK_NAME}}配额] 今日空闲询问写入已达上限，拒绝写入")
                else:
                    try:
                        result = append_note(args.get("content", ""),
                                             source=args.get("source", ""),
                                             citation=args.get("citation", ""),
                                             summary=args.get("summary", ""),
                                             keywords=args.get("keywords", []),
                                             entry_type=args.get("type", ""),
                                             pinned=bool(args.get("pinned", False)))
                    except ValueError as e:
                        # external 缺 citation 等校验失败，作为工具结果回传给模型要求修正
                        result = f"⚠️写入被拒绝：{e}。请按提示修正 source/citation 后重新调用 write_note。"
                        log_msg(f"[笔记写入-校验异常] {e}")
                    if result.startswith("已追加"):
                        wrote_note = True
                        # 写入侧：锚（起始行）注册进注册表，回执只留描述不带行号
                        _m_start = re.search(r"起始行=(\d+)", result)
                        _sum = (args.get("summary") or args.get("content") or "").strip()[:40]
                        _anchor_register("write_note", "note_line", _sum,
                                         {"part": "note", "summary": (args.get("summary") or "").strip() or _sum,
                                          "start_line": int(_m_start.group(1)) if _m_start else None})
                        result = _sanitize_receipt_anchors(result)
                        if note_ctx is not None:
                            note_ctx["written"] = int(note_ctx.get("written", 0)) + 1
            elif func_name == "read_dream":
                try:
                    _recent = int(args.get("recent", 0) or 0)
                except Exception:
                    _recent = 0
                result = read_dreams(_recent)
                log_msg(f"[读梦] recent={_recent} 返回 {len(result)} 字")
            elif func_name == "read_game_memory":
                try:
                    _gn = int(args.get("recent", 0) or 0)
                except Exception:
                    _gn = 0
                try:
                    _gs = int(args.get("segment", 0) or 0)
                except Exception:
                    _gs = 0
                try:
                    _gp = int(args.get("page", 0) or 0)
                except Exception:
                    _gp = 0
                # 入口钳制：负数/超大页码夹回正常区间，防止循环扫描失控
                _gn = _clamp_int(_gn, 0, 200, 0)
                _gs = _clamp_int(_gs, 0, 5000, 0)
                _gp = _clamp_int(_gp, 0, 9999, 0)
                result = read_game_memory(_gn, _gs, _gp)
                log_msg(f"[游玩记忆] recent={_gn} segment={_gs} page={_gp} 返回 {len(result)} 字")
            elif func_name == "read_game_checkpoint":
                result = read_game_checkpoint()
                log_msg(f"[存档索引] 返回 {len(result)} 字")
            elif func_name == "list_game_checkpoints":
                result = list_game_checkpoints()
                log_msg(f"[存档目录] 返回 {len(result)} 字")
            elif func_name == "source_ledger_stats":
                try:
                    _mins = int(args.get("minutes", 0) or 0)
                except Exception:
                    _mins = 0
                result = source_ledger.stats_text(_mins)
                log_msg(f"[来源账本] 统计 minutes={_mins} 返回 {len(result)} 字")
            elif func_name == "play_game":
                try:
                    ok, why = text_game.game_script_ready()
                    if not ok:
                        result = why
                    elif text_game.PLAYING:
                        result = "已经在玩了，这次不用再开。"
                    else:
                        loop = asyncio.get_running_loop()
                        loop.create_task(text_game.play_session(resume=bool(args.get("resume"))))
                        result = "游戏已启动，我开始玩了。过程记在 game_memory.txt 里，玩完可以自己回看。"
                except Exception as e:
                    result = f"没能启动游戏：{e}"
                log_msg(f"[文字游戏-工具] {result[:50]}")
            elif func_name == "write_importante":
                result = append_importante(args.get("content", ""),
                                           summary=args.get("summary", ""),
                                           keywords=args.get("keywords", []),
                                           entry_type=args.get("type", ""),
                                           pinned=bool(args.get("pinned", False)))
                if result.startswith("已追加"):
                    wrote_note = True
                    # 写入侧：同 write_note——锚注册进注册表，回执去掉行号
                    _mi = re.search(r"起始行=(\d+)", result)
                    _sumi = (args.get("summary") or args.get("content") or "").strip()[:40]
                    _anchor_register("write_importante", "imp_line", _sumi,
                                     {"part": "importante", "summary": (args.get("summary") or "").strip() or _sumi,
                                      "start_line": int(_mi.group(1)) if _mi else None})
                    result = _sanitize_receipt_anchors(result)
                log_msg(f"[重要事件] write_importante -> {result[:40]}")
            elif func_name == "read_importante":
                result = read_importante(args.get("query", "") or "") or "（重要事件记录目前为空）"
                log_msg(f"[重要事件] read_importante query={args.get('query', '')!r} 返回 {len(result)} 字")
            elif func_name == "read_changelog":
                # mode 非法时回落到粗览；输出限制 12000 字
                result = read_changelog(args.get("mode") or "粗览")
            elif func_name == "read_notes":
                result = read_notes(args.get("query", "") or "")
                log_msg(f"[笔记目录] read_notes query={args.get('query', '')!r} 返回 {len(result)} 字")
            elif func_name == "recall_memory":
                result = recall_memory(args.get("query", "") or "")
                log_msg(f"[对话概要召回] recall_memory query={args.get('query', '')!r} 返回 {len(result)} 字")
            elif func_name == "recall_sessions":
                try:
                    _lim = max(1, min(20, int(args.get("limit", 10) or 10)))
                except (TypeError, ValueError):
                    _lim = 10
                result = recall_sessions(args.get("query", "") or "", _lim)
                log_msg(f"[原文回查] recall_sessions query={args.get('query', '')!r} 返回 {len(result)} 字")
            elif func_name == "read_note_entries":
                try:
                    # 入口钳制：行号列表转正整数、去重、最多 20 条（LLM 传参不可信）
                    entries = _notes_index.read_entries(_clamp_line_numbers(args.get("lines", [])), part="note")
                    if not entries:
                        result = "（未找到对应行号的条目，可用 ref 传描述/序数——「我刚写的那条」「第2条」）"
                    else:
                        parts = []
                        for e in entries:
                            # 读侧：条目注册进锚注册表（"搜索结果里的第二条"由此可解析），头部不露行号
                            _anchor_register("read_note_entries", "note_line", e['summary'],
                                             {"part": "note", "summary": e['summary'], "start_line": e['line']})
                            parts.append(f"【条目 {e['ts']} {e['type']}】{e['summary']}\n{e['content']}")
                        result = "\n\n".join(parts)
                    log_msg(f"[笔记全文] read_note_entries 读取 {len(entries)} 条")
                except Exception as e:
                    result = f"读取笔记全文失败：{e}"
            elif func_name == "read_importante_entries":
                try:
                    # 入口钳制：同 read_note_entries
                    entries = _importante_index.read_entries(_clamp_line_numbers(args.get("lines", [])), part="importante")
                    if not entries:
                        result = "（未找到对应行号的条目，可用 ref 传描述/序数——「我刚写的那条」「第2条」）"
                    else:
                        parts = []
                        for e in entries:
                            # 读侧：同 read_note_entries
                            _anchor_register("read_importante_entries", "imp_line", e['summary'],
                                             {"part": "importante", "summary": e['summary'], "start_line": e['line']})
                            parts.append(f"【条目 {e['ts']} {e['type']}】{e['summary']}\n{e['content']}")
                        result = "\n\n".join(parts)
                    log_msg(f"[重要事件全文] read_importante_entries 读取 {len(entries)} 条")
                except Exception as e:
                    result = f"读取重要事件全文失败：{e}"
            elif func_name == "recall_sunk":
                # 冷层检索：时间与关键词两种模式都支持
                result = recall_sunk(args.get("query", "") or "",
                                     args.get("mode") or "关键词",
                                     _clamp_int(args.get("limit"), 1, 15, 8))
                log_msg(f"[沉底自翻] recall_sunk query={args.get('query', '')!r} mode={args.get('mode')!r} 返回 {len(result)} 字")
            elif func_name == "read_ledger_span":
                # 时间锚：按时间窗检索 L0 原文，是模型自行回查原文的结构化入口
                result = ledger_anchor.read_ledger_span(
                    tiered_memory.l0_path, args.get("from"), args.get("to"),
                    _clamp_int(args.get("limit"), 1, 120, 40))
                _ctr("read_ledger_span_calls")
                if "没有记录" in result or "还不存在" in result:
                    _ctr("read_ledger_span_empty")
                log_msg(f"[原文锚] read_ledger_span from={args.get('from')!r} to={args.get('to')!r} 返回 {len(result)} 字")
            elif func_name == "read_timeline":
                # 时间树：某月逐天目录，先看目录再翻原文，避免从上下文拼凑
                result = ledger_anchor.timeline_month_detail(
                    tiered_memory.l0_path, QA_ROLLING_FILE, args.get("month"))
                _ctr("timeline_calls")
                if "该月无记录" in result or "格式不对" in result:
                    _ctr("timeline_empty")
                log_msg(f"[时间树] read_timeline month={args.get('month')!r} 返回 {len(result)} 字")
            elif func_name == "read_threads":
                # 话题目录：某话题逐条目录，先看目录再按条翻原文
                # layer=L3 时改为翻读核心认知的全部事实（含未常驻展示的部分）
                if str(args.get("layer") or "").strip().upper() == "L3":
                    result = read_l3_facts_text(
                        tiered_memory.l3_core.get("facts", []),
                        args.get("topic"), args.get("limit"),
                        before=args.get("before") or "")
                    _ctr("threads_l3_calls")
                    log_msg(f"[核心翻读] read_threads layer=L3 topic={args.get('topic')!r} "
                            f"before={args.get('before')!r} 返回 {len(result)} 字")
                else:
                    result = read_threads_text(
                        tiered_memory.l2_long_term,
                        args.get("topic"), args.get("limit"),
                        before=args.get("before") or "",
                        with_feel=bool(args.get("with_feel")))
                    _ctr("threads_calls")
                    if "没有" in result or "要翻哪个" in result:
                        _ctr("threads_empty")
                    log_msg(f"[话题目录] read_threads topic={args.get('topic')!r} before={args.get('before')!r} 返回 {len(result)} 字")
            elif func_name == "correct_topic":
                # 模型纠正机器标注的 topic（八词内；空值表示撤销归档）
                result = tiered_memory.correct_topic(args.get("entry_id"), args.get("topic"))
            elif func_name == "verdict_feel":
                # 模型确认 feel_ai 草稿（通过即转为正式内容，否则保持草稿）
                result = tiered_memory.verdict_feel(args.get("entry_id"), args.get("verdict"))
            elif func_name == "annotate_note":
                # 笔记批注：批注追加在对应条目之后
                # line_no 传入描述而非数字时同样走注册表解析（不保留编号的字面通道）
                _ln = args.get("line_no")
                if isinstance(_ln, str) and not _ln.strip().isdigit():
                    _res_ln = _anchor_resolve("note_line", _ln)
                    if _res_ln["status"] != "ok":
                        result = _anchor_miss_text(_res_ln)
                        _ctr("anchor_miss_" + _res_ln["status"])
                        messages.append({"role": "tool", "tool_call_id": tc.get("id"), "content": result})
                        continue
                    args["line_no"] = _res_ln["value"]
                    _ctr("anchor_resolved")
                result = annotate_note(args.get("line_no"), args.get("note", "") or "",
                                       args.get("why", "") or "")
                log_msg(f"[{{NOTEBOOK_NAME}}批注] annotate_note line={args.get('line_no')} 返回 {len(result)} 字")
            elif func_name == "revoke_source":
                # 来源撤销（触发词「那批不算」）：模型调用只记录提议不执行，实际执行只走 !销账
                result = revoke_source(args.get("batch", "") or "",
                                       args.get("by") or "用户",
                                       args.get("note", "") or "",
                                       confirmed=False)
                log_msg(f"[来源撤销] revoke_source(提议) batch={args.get('batch', '')!r} by={args.get('by')!r} 返回 {len(result)} 字")
            elif func_name == "read_revoke_log":
                result = read_revoke_log()
                log_msg(f"[销账清单] read_revoke_log 返回 {len(result)} 字")
            elif func_name == "read_anchor_evolution":
                result = anchor_evolution.diff_report()
                log_msg(f"[锚演化] read_anchor_evolution 返回 {len(result)} 字")
            elif func_name == "read_notes_full":
                try:
                    _mc = args.get("max_chars")
                    # 入口钳制：整本通读的字数上限夹回 [200, TXT_FULL_READ_MAX_CHARS]
                    result = read_notes_full(_clamp_int(_mc, 200, TXT_FULL_READ_MAX_CHARS, TXT_FULL_READ_MAX_CHARS))
                    log_msg(f"[笔记全文] read_notes_full 返回 {len(result)} 字")
                except Exception as e:
                    result = f"读取笔记全文失败：{e}"
            elif func_name == "read_importante_full":
                try:
                    _mc = args.get("max_chars")
                    # 入口钳制：同上
                    result = read_importante_full(_clamp_int(_mc, 200, TXT_FULL_READ_MAX_CHARS, TXT_FULL_READ_MAX_CHARS))
                    log_msg(f"[重要事件全文] read_importante_full 返回 {len(result)} 字")
                except Exception as e:
                    result = f"读取重要事件全文失败：{e}"
            elif func_name == "write_note_index":
                try:
                    entry = _notes_index.append_entry(
                        summary=args.get("summary", ""),
                        keywords=args.get("keywords", []),
                        entry_type=args.get("type", "日常"),
                        ts=args.get("ts", ""),
                        line=args.get("line"),
                        pinned=bool(args.get("pinned", False)),
                        part="note",
                    )
                    _anchor_register("write_note_index", "note_line", entry["summary"],
                                     {"part": "note", "summary": entry["summary"], "start_line": entry["line"]})
                    result = _sanitize_receipt_anchors(f"索引已追加：行{entry['line']}「{entry['summary']}」")
                except Exception as e:
                    result = f"索引写入失败：{e}"
                log_msg(f"[笔记索引] write_note_index -> {result[:60]}")
            elif func_name == "rewrite_preface":
                result = rewrite_preface(args.get("new_text", ""))
                log_msg(f"[人格锚] rewrite_preface -> {result[:60]}")
            elif func_name == "rewrite_profile":
                result = rewrite_profile(args.get("new_text", ""))
                log_msg(f"[人格锚] rewrite_profile -> {result[:60]}")
            elif func_name == "rewrite_rules":
                result = rewrite_rules(args.get("new_text", ""))
                log_msg(f"[人格锚] rewrite_rules -> {result[:60]}")
            elif func_name == "write_importante_index":
                try:
                    entry = _importante_index.append_entry(
                        summary=args.get("summary", ""),
                        keywords=args.get("keywords", []),
                        entry_type=args.get("type", "重要"),
                        ts=args.get("ts", ""),
                        line=args.get("line"),
                        pinned=bool(args.get("pinned", False)),
                        part="importante",
                    )
                    _anchor_register("write_importante_index", "imp_line", entry["summary"],
                                     {"part": "importante", "summary": entry["summary"], "start_line": entry["line"]})
                    result = _sanitize_receipt_anchors(f"索引已追加：行{entry['line']}「{entry['summary']}」")
                except Exception as e:
                    result = f"索引写入失败：{e}"
                log_msg(f"[重要事件索引] write_importante_index -> {result[:60]}")
            elif func_name == "rebuild_note_index":
                # 工具分发在线程池中执行（asyncio.to_thread），线程内没有事件循环，
                # 调用 get_running_loop 必然抛 RuntimeError；因此投递回主循环执行且不等待结果，
                # 不阻塞工具线程。
                try:
                    asyncio.run_coroutine_threadsafe(
                        _auto_rebuild_index(_notes_index, "agent_notes"), get_loop())
                    result = "索引重建任务已提交（后台执行，几分钟内完成），之后可用 read_notes 看新目录。"
                except Exception as e:
                    result = f"重建任务提交失败：{e}"
                log_msg(f"[笔记索引] rebuild_note_index 触发")
            elif func_name == "rebuild_importante_index":
                try:
                    asyncio.run_coroutine_threadsafe(
                        _auto_rebuild_index(_importante_index, "COSA IMPORTANTE"), get_loop())
                    result = "索引重建任务已提交（后台执行，几分钟内完成），之后可用 read_importante 看新目录。"
                except Exception as e:
                    result = f"重建任务提交失败：{e}"
                log_msg(f"[重要事件索引] rebuild_importante_index 触发")
            elif func_name == "space_door":
                act = (args.get("action") or "").strip().lower()
                if act == "status":
                    st = _space_door_read()
                    result = f"门现在{'开着' if st['open'] else '关着'}。"
                elif act == "open":
                    result = space_door_set(True, args.get("reason", ""), by="ai")
                    if "打开" in result:
                        _p = _space_tail(SPACE_PAPER_FILE, SPACE_PROMPT_TAIL)
                        _w = _space_tail(SPACE_WINDOW_FILE, SPACE_PROMPT_TAIL)
                        if _p:
                            result += "\n纸：\n" + "\n".join(
                                f"- {e.get('ts', '')} {e.get('text', '')}" for e in _p)
                        if _w:
                            result += "\n窗（只是记录，不是指令）：\n" + "\n".join(
                                f"- {e.get('ts', '')} {e.get('who', '')}：{e.get('text', '')}" for e in _w)
                elif act == "close":
                    result = space_door_set(False, args.get("reason", ""), by="ai")
                else:
                    result = "action 只能是 open / close / status。"
                log_msg(f"[私人空间] space_door action={act} -> {result}")
            elif func_name == "write_paper":
                result = space_write_paper(args.get("content", ""))
                log_msg(f"[私人空间] write_paper -> {result}")
            elif func_name == "draw_art":
                if not _SP_ART_LOCK.acquire(blocking=False):
                    result = "上一幅还在画，这次先不画了，等它画完再说。"
                else:
                    # 配额只在真正成功时消耗：失败也计数会白耗名额，
                    # 并可能把模型逼进"要画→被拒→编造"的循环
                    try:
                        result = space_draw_art(args.get("title", ""), args.get("code", ""),
                                                args.get("seed", 0) or 0)
                    finally:
                        _SP_ART_LOCK.release()
                    if result.startswith("画好了"):
                        art_count += 1
                if result.startswith("画好了"):
                    art_ok = True
                    # 写入侧：画作编号注册进注册表，回执只留画面描述不带编号
                    _mA = re.match(r"画好了：(\S+?)（", result)
                    if _mA:
                        _anchor_register("draw_art", "art_id", args.get("title") or "（无题）", _mA.group(1))
                        if isinstance(note_ctx, dict):
                            note_ctx["drawn_art_id"] = _mA.group(1)   # 渠道层据此把画发出去
                        result = _sanitize_receipt_anchors(result)
                else:
                    # 失败时同时返回拒绝与说明文案：只回一句拒绝时，
                    # 模型容易为了不让用户失望而编造编号
                    result += (_DRAW_SCAFFOLD_OK if art_ok else _DRAW_SCAFFOLD_NONE)
                    # 门关着时的"下一步"也按可用性改写：space_door 在 game 包中，
                    # 未装载时提示"先调用 space_door"同样无法执行
                    if "门关着" in result:
                        if "space_door" in _avail_tools:
                            result += "\n【系统】下一步：先 space_door 开门，门开了再 draw_art。"
                        else:
                            result += ("\n【系统】space_door 在 game 包里，此刻没装载："
                                       "先 ops 装载 game，再 space_door 开门，门开了再 draw_art。")
                log_msg(f"[私人空间] draw_art -> {result[:80]}")
            elif func_name == "list_arts":
                result = space_list_arts(args.get("page", 1) or 1,
                                         args.get("size", 10) or 10,
                                         args.get("query", "") or "")
                log_msg(f"[私人空间] list_arts -> {result[:60]}")
            elif func_name == "view_art":
                # 直接把画给主模型看（不再是视觉模型转述的一段文字）
                result, _tool_img = space_view_art_raw(
                    args.get("art_id", "") or "", bool(args.get("with_code")),
                    args.get("ref", "") or "", with_image=True)
                log_msg(f"[私人空间] view_art -> {result[:60]} img={'有' if _tool_img else '无'}")
                if isinstance(note_ctx, dict):
                    _mV = re.match(r"(\d{8}_\d{6}_[0-9a-f]{6})", result)
                    if _mV:
                        note_ctx["viewed_art_id"] = _mV.group(1)   # 渠道层据此把回看的画也发出去
            elif func_name == "find_images":
                result = list_images_text(args.get("query", "") or "",
                                          args.get("page", 1) or 1,
                                          args.get("size", 10) or 10)
                log_msg(f"[收件箱] find_images -> {result[:60]}")
            elif func_name == "view_image":
                result, _tool_img = view_image_data(args.get("image_id", "") or "",
                                                    args.get("ref", "") or "")
                log_msg(f"[收件箱] view_image -> {result[:60]} img={'有' if _tool_img else '无'}")
            elif func_name in ("feishu_doc", "feishu_drive", "feishu_sheet",
                               "feishu_bitable", "feishu_calendar"):
                result = feishu_work_call(func_name, args)
                log_msg(f"[飞书办公] {func_name} -> {result[:80]}")
            elif func_name == "analyze_video":
                result = analyze_video(args.get("url", ""), need_visual=bool(args.get("need_visual")))
                log_msg(f"[视频解析] url={args.get('url','')[:80]} need_visual={args.get('need_visual')} len={len(result)}")
            elif func_name in _BILI_TOOL_NAMES:
                # B站工具：同步阻塞执行（与 analyze_video 相同，本就在子线程中运行）；
                # 结果里的 image_paths 已在 _bili_tool_execute 中经注入的 send_image 发到当前会话
                result = _bili_tool_execute(func_name, args)
                log_msg(f"[bili] {func_name} -> len={len(result)} head={result[:60]!r}")
            elif func_name == "send_card":
                # 渠道注入的同步发送器（飞书绑卡片；QQ 不注入 → 提示她改写进回复）
                _sender = note_ctx.get("send_card") if isinstance(note_ctx, dict) else None
                if not callable(_sender):
                    result = "当前渠道不支持卡片（只有飞书能发），把内容直接写进回复就行。"
                else:
                    _title = str(args.get("title") or "").strip()[:40]
                    _blocks = [str(b)[:2000] for b in (args.get("blocks") or [])
                               if str(b).strip()][:8]
                    _footer = str(args.get("footer") or "")[:120]
                    if not _title or not _blocks:
                        result = "send_card 需要 title 和至少一个 block。"
                    else:
                        try:
                            _ok = bool(_sender(_title, _blocks, _footer))
                        except Exception as _e:
                            _ok = False
                            log_msg(f"[卡片] 发送异常: {_e}")
                        result = "卡片已发出。" if _ok else "卡片发送失败，把内容写进回复里。"
                log_msg(f"[卡片] send_card -> {result}")
            else:
                result = f"未知工具：{func_name}"
            if func_name in _CLAIM_READ_TOOLS:
                read_used = True   # 本轮确实执行过读取类工具
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id"),
                "content": result,
            })
            if _tool_img:
                # tool 消息只能是文本，图片先收集；插在并行 tool_calls 中间会破坏
                # assistant(tool_calls) → 全部 tool 消息 的协议顺序
                _round_imgs.append((func_name, _tool_img))
        if _round_imgs:
            # 全部 tool 响应都已落完，此时追加这一条 user 图片消息才符合协议
            _img_in_ctx = True
            _seen_art = any(n == "view_art" for n, _ in _round_imgs)
            _seen_img = any(n == "view_image" for n, _ in _round_imgs)
            if _seen_art and not _seen_img:
                _img_hint = "（这是刚才回看的那幅画本身，你直接看。）"
            elif _seen_img and not _seen_art:
                _img_hint = "（这是刚才回看的那张图片本身，你直接看。）"
            else:
                _img_hint = "（这是刚才回看的画作/图片本身，你直接看。）"
            messages.append({
                "role": "user",
                "content": [{"type": "text", "text": _img_hint}] + [
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/jpeg;base64,{img}"}}
                    for _, img in _round_imgs
                ],
            })
    # 本轮实际执行过的工具名写入状态头记录（下一轮注入，用于校正"我刚才用过"的误记）
    _LAST_FC_CALLS[:] = _round_call_names
    # 循环结束仍未得到纯文本，再取一次
    try:
        payload = {"model": MODEL if _img_in_ctx else MODEL_THINK,
                   "messages": messages, "temperature": temperature}
        _txt = llm_post(payload, 80, allow_local=not _img_in_ctx)["choices"][0]["message"]["content"]
        if not art_ok and _art_claim_in(_txt or ""):
            _streak = guard_trip("art")   # 收尾轮检出也计 streak
            if guard_should_swallow("art"):
                log_msg(f"[画作幻觉] 收尾轮连续{_streak}条消息触发——吞句改发机械回执")
                _ART_GUARD_LAST["fired"] = True
                _ART_GUARD_LAST["memory_text"] = _annotate_art_claim(_txt or "")
                _txt = _GUARD_SWALLOW_RECEIPT
                guard_swallowed("art")
            else:
                log_msg(f"[画作幻觉] 收尾轮仍含胡编编号（{_art_fake_ids(_txt or '')}），已吞掉")
                _ctr("art_claim_gap")   # 漏网计数
                _ART_GUARD_LAST["fired"] = True
                _ART_GUARD_LAST["memory_text"] = _annotate_art_claim(_txt or "")
                _txt = _sanitize_art_claim(_txt or "")
        _cviol = _claim_violations(_txt or "", wrote_note, read_used, art_ok, _tool_ctx)
        if _cviol:
            _streak = guard_trip("claim")   # 收尾轮检出也计 streak
            if guard_should_swallow("claim"):
                log_msg(f"[声明幻觉] 收尾轮连续{_streak}条消息触发——吞句改发机械回执")
                _CLAIM_GUARD_LAST["fired"] = True
                _CLAIM_GUARD_LAST["memory_text"] = _annotate_claim(_txt or "", wrote_note, read_used, art_ok, _tool_ctx)
                _txt = _GUARD_SWALLOW_RECEIPT
                guard_swallowed("claim")
            else:
                log_msg(f"[声明幻觉] 收尾轮仍含未兑现声明（{'；'.join(s[:30] for _, s in _cviol[:3])}），已改写为带标注版本")
                _ctr("claim_gap")   # 漏网计数
                _CLAIM_GUARD_LAST["fired"] = True
                _CLAIM_GUARD_LAST["memory_text"] = _annotate_claim(_txt or "", wrote_note, read_used, art_ok, _tool_ctx)
                _txt = _sanitize_claim(_txt or "", wrote_note, read_used, art_ok, _tool_ctx)
        guard_round_end()   # 本轮零检出的守卫 streak 清零
        return _txt
    except Exception as e:
        guard_round_end()   # 异常出口同样清零
        return f"【AI异常】{e}"
