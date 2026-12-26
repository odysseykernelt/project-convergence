# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
COC PC 跑团机器人（NapCat + OneBot11 + DeepSeek）。
链路：QQ <-> NapCat(OneBot-v11) <-> 本 Python 后端 <-> DeepSeek API

风险提示：NapCat 属于非官方 QQ 协议框架，存在账号风控与封号风险，
仅限个人私下测试，禁止商用或大规模公开使用。
"""

# ---------- 环境加载 / 代理引导 / 全局常量（见 runtime/config.py） ----------
# 必须在任何联网 import 之前导入（.env 与代理环境变量的注入顺序依赖这里）
from runtime.config import (
    AGENT_MEMORY_DIR, BJ_TZ, DATA_ROOT, DEEPSEEK_KEY, DEEPSEEK_URL,
    DEVELOPER_QQ, DREAM_ENABLED, DREAM_IDLE_MIN_GAP, DREAM_MAX_INTERVAL,
    DREAM_MIN_INTERVAL, GAME_PROFILE_ENABLED, MODEL,
    MODEL_THINK, NAPCAT_DIR, OLLAMA_BASE, SPACE_AUTO_CLOSE_IDLE,
    SPACE_AUTO_CLOSE_NIGHT, SPACE_DOOR_MIN_DWELL, SPACE_PAPER_FILE,
    VL_MODEL, VL_PROMPT, WHITELIST_QQS, WS_HOST,
    WS_PORT,
)

# 日志与安全校验（见 runtime/logging_sec）
from runtime.logging_sec import log_msg, pass_security_gate

import asyncio
import websockets
import requests
from urllib.parse import urlparse, parse_qs
import json
import random
import base64
import re
import os
import datetime
import time
import threading
import source_ledger          # 外部接口调用记录（source_ledger.jsonl）
from runtime import anchor_evolution  # 记忆锚演化记录，仅由程序写入，修改需使用方确认
from runtime import persona  # 人格层：身份、称呼、词表；配置的列出/读取/保存/切换接口（前端编辑接点）
from runtime import ledger_anchor     # 摘要与 L0 原文的时间索引，read_ledger_span 按需回溯原文
from runtime.llm import llm_post, _backup_ready  # 统一模型入口
from runtime.vision import extract_image_segments, recognize_image_async, vision_enabled, preprocess_image_bytes  # 图像识别（preprocess_image_bytes 供飞书收图预处理）
from runtime.inbox import save_image  # 收到的图留档（QQ 在视觉链路里存，飞书在业务层存）
from runtime.docs import extract_text as extract_doc_text, build_prompt as build_doc_prompt  # 文件解析（docx/xlsx/pdf）
from runtime.msgseg import strip_forward_cq, _forward_nodes, _format_forward_nodes  # 消息段与转发节点处理
from runtime.tts import split_voice_text, _cleanup_tts_cache, tts_text_to_mp3, TTS_CFG  # TTS 语音合成
from runtime.webfetch import web_search, fetch_url, _external_urls_in_turn, now_bj_str  # 网页搜索与抓取
from runtime.space import (space_record_window,  # 私人空间状态与提示词
                           space_door_set, space_prompt_block, capsule_prompt_line,
                           _capsule_open_date, _space_door_read, _space_tail, _space_index_load,
                           _space_door_ensure, space_art_path)
from runtime import text_game  # 文字游戏：游玩记忆、档案卡与自主游玩
from runtime.text_game import read_game_memory, read_game_checkpoint, game_profile_card  # 游戏记忆与存档读取
from runtime.probe import (strip_time_marks, extract_reminder_markers, _hb_state_load, _hb_state_save,  # 梦境记录、心跳配额与提醒解析
                           _hb_today, _hb_quota, _hb_mark_spoken, _is_night_now,
                           append_dream, read_last_dream, _all_dreams, read_dreams)
from runtime.offline import mark_msg_processed, _is_bot_msg, _bot_last_msg_time  # 离线恢复去重与自身消息判别
from runtime.http_cmd import (manual_local_backup, backup_list_text, manual_rollback,  # HTTP 命令服务辅助函数
                              _load_or_create_http_token, _http_log, _http_rate_limited, HTTP_ACCESS_LOG)
from runtime.lark_bridge import lark_gateway, _lark_pseudo_uid, lark_owner_open_ids  # 飞书网关与伪 QQ 标识映射
from runtime.state import (get_ws, set_ws, get_loop, set_loop, get_pending_sends,  # 共享可变状态读写
                           set_pending_sends, set_save_state_hook)
from runtime.onebot import (call_api, extract_forward_ids, _ws_alive, resolve_api_response,  # OneBot 发送与 WebSocket 连接
                            pending_send_loop, send_group_msg, send_private_msg,
                            _send_with_retry)
from runtime.common import (sanitize_inject, sanitize_inject_block,  # 注入清洗与计数器
                            _ctr)
from runtime.notes import (_notes_index, _importante_index,  # 私人笔记、重要事件与索引
                           _relevant_note_fragments, read_notes, read_importante,
                           read_notes_full, read_importante_full, annotate_note,
                           NOTE_MAX_CHARS)
from runtime.integrity import (_startup_integrity_check,  # 完整性哈希链与恢复提示
                               _recovery_notice_prepare, _write_shutdown_record)
from runtime.diary import (_rolling_window_text,  # 滚动摘要、会话留档与召回
                           recall_sessions,
                           QA_SUMMARY_MODE, QA_ROLLING_FILE, QA_ROLLING_DAYS)
from runtime import diary   # 以模块方式引用：这两个函数读 diary 内重绑定的全局，from-import 会取到旧绑定
from runtime.state import set_qa_summary_hook  # qa_summary 取值 hook（load_state 重绑定后仍取现值）
from runtime.state import set_qa_memory_hook, set_qa_summary_setter  # qa_memory 取值与 qa_summary 赋值 hook（在 main 中注册）
from runtime.state import set_bot_mode_hook  # bot_mode 取值 hook：未注册时 rp 模式的 game 域不装载
from runtime.tools import (
    _BILI_TOOL_NAMES,
    analyze_video)
from runtime.ops import (
    _LAST_FC_CALLS,
    _ops_dispatch_tools,
    _ops_state_line,
    _startup_tool_consistency_check)  # OPS 工具分派、状态行与启动一致性检查
from runtime.guards import (_ART_GUARD_LAST, _CLAIM_GUARD_LAST,  # 幻觉防护守卫状态
                            _hallucination_guard_memory,
                            guard_streak_restore, guard_streak_state)  # 守卫连续命中计数的持久化
from runtime.chatloop import (
    _chat_with_tools)  # 工具调用循环
from runtime.tiered import (
MEM_DREAM_GAP_FACTOR, PERSONA_ANCHOR_MODE, PROMPT_VERSION, TIERED_MEMORY_ENABLED, _changelog_inject_block, _load_persona_anchor, clear_qa_summary, load_qa_summary_file, maybe_summarize_memory, read_changelog, read_revoke_log, recall_memory, recall_sunk, revoke_source, save_qa_summary_file, tiered_memory, topic_skeleton_text)  # 分层记忆引擎
from runtime.greeting import daily_greet_loop, generate_friend_greeting  # 问候循环（main 启动循环，HTTP /greet 分支调用）
from runtime.router import handle_message  # 消息路由
import runtime.router as router  # 模块引用：main 中注册 bind_host / refresh_host
import runtime.degeneration as degeneration  # 运行时退化监控（记录型，零 LLM）：rep/conc/mattr50 落 logs/
from runtime.conv_core import KNOWN_CHAIN_BREAKS, startup_chain_report  # 启动时输出对话链断点报告

# edge-tts 可选导入（TTS 语音链路，未安装不影响主程序）
try:
    import edge_tts
    _EDGE_TTS_AVAILABLE = True
except ImportError:
    _EDGE_TTS_AVAILABLE = False

# av.open 猴子补丁（av 19 不支持 faster-whisper 调用的 metadata_errors 参数）
try:
    import av as _av
    _orig_av_open = _av.open
    def _patched_av_open(*_a, **_kw):
        _kw.pop('metadata_errors', None)
        return _orig_av_open(*_a, **_kw)
    _av.open = _patched_av_open
except ImportError:
    pass

# 视频解析依赖见 runtime/tools.py

# ---------- 日志文件 ----------
# log_msg 位于 runtime/logging_sec


# ---------- 安全防护层 ----------
# 最外层白名单：仅预设账号可触发消息处理流程
# 非核心对话事件（点赞、好友申请、验证等）一律丢弃
# 拦截记录写入独立异常日志，使用绝对路径，与核心记忆库隔离
# WHITELIST_QQS / ALLOWED_* / BLOCKED_* 定义在 runtime.config

# 本轮 AI 调用出现过的外部来源 URL 集合，用于交叉校验 write_note 的 source 声明
# 每轮 _chat_with_tools 开始时清空；web_search/fetch_url 返回结果时写入 URL
# reset_external_url_tracker 位于 runtime/chatloop.py；_external_urls_in_turn 由 webfetch 共享，清空端在 chatloop


# log_blocked / pass_security_gate 位于 runtime/logging_sec


# ---------- 运行模式 ----------
# mode: "rp" = 跑团PC模式, "qa" = 问答AI模式
# 默认值：群聊默认进入本体态（{{AGENT_NAME}} 本体人格）；需要跑团时用 !mode 切回 rp
# bot_mode 不写入 bot_state.json，每次启动都取本默认值
bot_mode = "qa"

# ---------- TTS 语音合成配置 ----------
tts_enabled = [False]                # 总开关：AI 回复是否转语音发送（!tts 切换）
# TTS_CFG / TTS_TEMP_DIR 定义在 runtime/tts.py；目录在合成前由 _ensure_tts_dir 创建，导入本模块不写盘。

# ---------- 全局记忆链 ----------
# qa_memory: 问答模式的多轮对话历史（role/content格式）
# pc_memory: 跑团模式的剧情记忆（与pc["memory"]同步）
# 共享记忆链：QA模式可访问PC剧情记忆，PC模式不受QA记忆影响
qa_memory = []       # [{"role":"user","content":"..."}, {"role":"assistant","content":"..."}]——统一记忆库，所有用户对话共享
qa_memory_max = 200  # 最多保留200轮对话（400条消息）
# 长期记忆摘要：旧对话被压缩成这段文字，注入系统提示词，避免逐条历史消耗token
qa_summary = ""
# QA_SUMMARY_TRIGGER / QA_LEGACY_ROLLING_ENABLED / QA_SUMMARY_KEEP 定义在 runtime/config.py，经 import * 取用
pc_memory_max = 500  # PC剧情记忆最多500条
pc_memory_keep = 300 # 超过后保留最新300条


# MEM_TIDY_PROMPT 位于 runtime/tiered.py

# ---------- 方案版本标记 ----------
# 修改守卫或记忆机制后更新此值，启动时写入 bot.log 开头。
# 版本行只保留当前描述，完整历史写入 changelog.md，避免启动日志过长。
AGENT_SCHEME_VERSION = " | L3 只追加 + 预算裁剪 + 推断标注 + 冷层"
# PROMPT_VERSION 位于 runtime/tiered.py

# 上限钳制（MEM_TIDY_MAX_ITEMS / TIDY_FAIL_MAX）位于 runtime/tiered.py


# _clamp_line_numbers 位于 runtime/chatloop.py


# CHANGELOG_* / _changelog_* 与 _MEM_DEGRADED 位于 runtime/tiered.py


# AsyncTieredMemory 类与 tiered_memory 实例位于 runtime/tiered.py

# _MEM_HEALTH / _memory_health_check 位于 runtime/tiered.py

# ---------- 用户角色识别（KP/PC） ----------
# user_roles: {user_id: {"role": "kp"/"pc", "nickname": "..."}}
# 由用户通过 !我是KP / !我是PC 声明身份
user_roles = {}

# ---------- 其他 PC 数据（其他玩家角色） ----------
# bot_state_extra["other_pcs"]: {user_id: {"name": "张三", "skills": {"侦查": 60, ...}}}
bot_state_extra = {"other_pcs": {}}

# ---------- 闹钟 / 提醒 ----------
# reminders: [{"time":"YYYY-MM-DD HH:MM","content":"...","user_id":int,"sender_name":"...","group_id":int(0=私聊),"created":"..."}]
reminders = []

# ---------- 离线消息恢复 ----------
# last_msg_time: 上一条已处理消息的 Unix 时间戳，持久化到 bot_state.json
#   重连后拉取各群历史消息，仅回放 time > last_msg_time 的消息，实现掉线期间消息不丢
# processed_msg_ids: 最近已处理的 message_id 集合，防止重复回放（内存，有界）
#   （由 runtime/offline.py 维护）
# last_msg_save_ts: 上次落盘时间，避免每条消息都写盘
last_msg_time = 0
last_msg_save_ts = 0

# ---------- 技能使用限制（短期 / 同场景） ----------
# skill_usage: {skill_name: 使用次数} — 同场景内累计使用次数
# skill_disabled: set — 成功检定后短期禁用的技能（同场景内不可再用）
# other_pc_passed_check: bool — 其他PC已在本场景成功检定，本角色不再提出检定
# scene_counter: int — 场景计数器，KP新场景描述时自增，触发技能冷却重置
skill_usage = {}
skill_disabled = set()
other_pc_passed_check = False
scene_counter = 0
SKILL_MAX_USES = 2  # 同技能短期最多使用2次

# ---------- 隐藏人设暗示触发 ----------
# consecutive_failures: int — 连续检定失败次数（触发疯狂暗示的条件之一）
# madness_hint_active: bool — 当前是否触发了疯狂暗示（用于注入系统提示词）
# madness_hint_text: str — 当前触发的暗示内容
# madness_hint_cooldown: int — 暗示冷却计数（每次触发后需冷却若干次交互）
# madness_interaction_count: int — 交互计数（用于冷却计算）
consecutive_failures = 0
madness_hint_active = False
madness_hint_text = ""
madness_hint_cooldown = 0
madness_interaction_count = 0

# 疯狂暗示表现池（随机抽取）
MADNESS_HINTS = [
    "眼神短暂空洞，瞳孔微微放大，像是在注视某个不可见之物",
    "嘴角不自觉上扬一个弧度，随即迅速压下，恢复温和表情",
    "对眼前的恐怖景象露出反常的镇定，甚至有一瞬的...好奇",
    "低声重复一个无意义的音节，像是某种祷词的残片",
    "手指在桌面/袖口画出某种几何图案，自己似乎未察觉",
    "眼底闪过一丝不属于正常人类的狂热，转瞬即逝",
    "嘴唇微动，像是在默念什么，但没发出声音",
    "对死亡/毁灭的描述产生一瞬间的...释然？随即恢复紧张",
    "呼吸节奏短暂改变，像是某种仪式性的韵律",
    "目光在黑暗/阴影处停留过久，带着一种难以言说的眷恋",
    "在恐怖发生时没有尖叫反而安静下来，仿佛在聆听",
    "手指轻轻敲击出某种非标准的节拍，像是在回应什么",
]

# ---------- GitHub 记忆上传配置 ----------
GITHUB_USER = os.environ.get("GITHUB_USER", "")   # 记忆上传目标仓库的属主（只在 .env / 环境变量里配置）
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")  # 只从环境变量/.env 读取，不在源码里留默认口令
GITHUB_REPO = os.environ.get("GITHUB_MEMORY_REPO", "")
STATE_FILE = os.path.join(DATA_ROOT, "bot_state.json")  # 记忆和状态持久化文件（数据根目录）
_STATE_LOCK = threading.Lock()   # save_state 可能被多个协程/线程同时调用，串行化落盘


# ---------- 骰子检定系统 ----------
# 待KP批准的投掷申请：{"group_id":..., "user_id":..., "skill":"...", "difficulty":"普通"}
pending_roll = None

# roll_d100 / judge_roll / format_roll_result 位于 runtime/dice.py
from runtime.dice import roll_d100, judge_roll, format_roll_result  # 骰子检定纯函数


# ---------- 状态持久化 ----------
def save_state():
    """把 PC 状态、QA 记忆、用户角色等写入 bot_state.json。
    agent_notes.md 不在保存范围内，与本函数完全解耦。"""
    try:
        state = {
            "pc": {
                "hp": pc["hp"], "hp_max": pc["hp_max"],
                "mp": pc["mp"], "mp_max": pc["mp_max"],
                "san": pc["san"], "san_max": pc["san_max"],
                "memory": pc["memory"],
                "is_frenzy": pc["is_frenzy"],
                "inventory": pc["inventory"],
            },
            "qa_memory": qa_memory,
            "qa_summary": qa_summary,
            "user_roles": user_roles,
            "skill_disabled": list(skill_disabled),
            "other_pc_passed_check": other_pc_passed_check,
            "scene_counter": scene_counter,
            "consecutive_failures": consecutive_failures,
            "madness_hint_active": madness_hint_active,
            "madness_hint_text": madness_hint_text,
            "madness_hint_cooldown": madness_hint_cooldown,
            "madness_interaction_count": madness_interaction_count,
            "reminders": reminders,
            "pending_sends": get_pending_sends(),
            "probe_note_date": probe_note_date,
            "probe_note_count": probe_note_count,
            "last_msg_time": last_msg_time,
            "guard_streak": guard_streak_state(),  # 守卫连续命中计数，跨重启累计
            "saved_at": datetime.datetime.now().isoformat(),
        }
        # 先写临时文件再原子替换：进程中途被结束时不会留下写了一半的 bot_state.json
        with _STATE_LOCK:
            tmp_path = STATE_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, STATE_FILE)
        print(f"[状态已保存] PC记忆{len(pc['memory'])}条, QA记忆{len(qa_memory)}条", flush=True)
    except Exception as e:
        print(f"[状态保存失败] {e}", flush=True)


def load_state():
    """从 bot_state.json 恢复 PC 状态、QA 记忆与用户角色。
    启动时只读该文件，不读取、不重置 agent_notes.md。"""
    global qa_memory, qa_summary, user_roles
    global skill_usage, skill_disabled, other_pc_passed_check, scene_counter
    global consecutive_failures, madness_hint_active, madness_hint_text, madness_hint_cooldown, madness_interaction_count
    global bot_state_extra
    global reminders
    global probe_note_date, probe_note_count
    global last_msg_time
    try:
        if not os.path.exists(STATE_FILE):
            print("[状态加载] 无存档文件，使用默认状态", flush=True)
            return
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        # 恢复PC状态
        saved_pc = state.get("pc", {})
        for key in ["hp", "hp_max", "mp", "mp_max", "san", "san_max", "memory", "is_frenzy", "inventory"]:
            if key in saved_pc:
                pc[key] = saved_pc[key]
        # 恢复QA记忆（统一记忆库）
        qa_memory = state.get("qa_memory", [])
        # 恢复长期记忆摘要（先取存档，再用独立摘要文件覆盖；文件不存在则把存档摘要迁移落盘）
        qa_summary = state.get("qa_summary", "")
        _sum_file = load_qa_summary_file()
        if _sum_file:
            qa_summary = _sum_file
        elif qa_summary:
            save_qa_summary_file()
        # 恢复用户角色
        user_roles = state.get("user_roles", {})
        # 恢复其他PC数据
        bot_state_extra["other_pcs"] = state.get("other_pcs", {})
        # bot_mode 不写入 bot_state.json，每次启动固定取本体态默认值（见文件头配置区）
        # 恢复技能使用限制
        skill_usage = state.get("skill_usage", {})
        skill_disabled = set(state.get("skill_disabled", []))
        other_pc_passed_check = state.get("other_pc_passed_check", False)
        scene_counter = state.get("scene_counter", 0)
        # 恢复隐藏人设暗示状态
        consecutive_failures = state.get("consecutive_failures", 0)
        madness_hint_active = state.get("madness_hint_active", False)
        madness_hint_text = state.get("madness_hint_text", "")
        madness_hint_cooldown = state.get("madness_hint_cooldown", 0)
        madness_interaction_count = state.get("madness_interaction_count", 0)
        # 恢复提醒（闹钟）
        reminders = state.get("reminders", [])
        # 恢复待补发消息队列（重启后继续补发，避免丢失）
        set_pending_sends(state.get("pending_sends", []))
        # 恢复空闲询问写笔记配额（当天计数，跨天由 _probe_note_reset_if_new_day 重置）
        probe_note_date = state.get("probe_note_date", "")
        probe_note_count = state.get("probe_note_count", 0)
        # 恢复离线消息恢复游标（上一条已处理消息的时间戳）
        last_msg_time = state.get("last_msg_time", 0)
        # 恢复守卫连续命中计数（跨重启累计，guard_streak_restore 内置类型检查）
        guard_streak_restore(state.get("guard_streak"))
        print(f"[状态已加载] PC记忆{len(pc['memory'])}条, QA记忆{len(qa_memory)}条, "
              f"用户角色{len(user_roles)}个, 模式={bot_mode}, 场景#{scene_counter}, "
              f"连败={consecutive_failures}, 提醒={len(reminders)}条, 待补发={len(get_pending_sends())}条, "
              f"last_msg_time={last_msg_time}", flush=True)
        # 刷新 router 侧状态快照，避免重绑定后取值不一致
        router.refresh_host(qa_memory=qa_memory, bot_state_extra=bot_state_extra,
                            user_roles=user_roles, skill_usage=skill_usage,
                            skill_disabled=skill_disabled, scene_counter=scene_counter,
                            consecutive_failures=consecutive_failures,
                            madness_hint_active=madness_hint_active,
                            madness_hint_cooldown=madness_hint_cooldown)
    except Exception as e:
        print(f"[状态加载失败] {e}", flush=True)


# ---------- 技能使用限制管理 ----------
def reset_scene_skills():
    """重置技能短期使用限制与疯狂暗示冷却，并递增场景计数后保存状态。"""
    global skill_usage, skill_disabled, other_pc_passed_check, scene_counter
    global madness_hint_active, madness_hint_text, madness_hint_cooldown
    skill_usage = {}
    skill_disabled = set()
    other_pc_passed_check = False
    scene_counter += 1
    madness_hint_active = False
    madness_hint_text = ""
    madness_hint_cooldown = 0
    save_state()
    print(f"[场景重置] 场景#{scene_counter}，技能冷却+疯狂暗示已重置", flush=True)


def register_skill_use(skill_name: str):
    """技能使用次数加一。"""
    global skill_usage
    skill_usage[skill_name] = skill_usage.get(skill_name, 0) + 1


def is_skill_available(skill_name: str) -> bool:
    """返回技能是否可用：未被成功禁用，且使用次数未达到 SKILL_MAX_USES。"""
    if skill_name in skill_disabled:
        return False
    if skill_usage.get(skill_name, 0) >= SKILL_MAX_USES:
        return False
    return True


def get_skill_restriction_hint() -> str:
    """返回注入系统提示词的技能使用限制说明。"""
    lines = []
    if skill_disabled:
        lines.append(f"- 以下技能因检定成功，本场景内不可再使用：{', '.join(sorted(skill_disabled))}")
    overused = [s for s, c in skill_usage.items() if c >= SKILL_MAX_USES and s not in skill_disabled]
    if overused:
        lines.append(f"- 以下技能已达使用上限({SKILL_MAX_USES}次)，本场景内不可再使用：{', '.join(sorted(overused))}")
    recent = [f"{s}({c}/{SKILL_MAX_USES})" for s, c in skill_usage.items() if c < SKILL_MAX_USES and s not in skill_disabled]
    if recent:
        lines.append(f"- 已使用但仍可用的技能：{', '.join(sorted(recent))}")
    if lines:
        return "【技能使用限制（同场景内）】\n" + "\n".join(lines) + "\n- 请优先使用未使用过或使用次数少的技能，保证技能多样性。"
    return "【技能使用限制】同场景内同一技能最多使用2次；检定成功后该技能本场景内不可再用。"


def should_request_check(sender_role: str, text: str) -> bool:
    """按发送者身份随机决定是否提出检定申请。
    其他 PC 已成功检定时返回 False；KP 发言后概率 40%-50%，PC 发言后 50%-60%，
    身份未知时 45%-55%。"""
    global other_pc_passed_check
    # 如果其他PC已经成功检定，不再提出
    if other_pc_passed_check:
        return False
    # 检测其他PC是否提出了检定（"过一下..."）
    if sender_role == "pc" and ("过一下" in text or "过个" in text or "roll" in text.lower()):
        other_pc_passed_check = True
        save_state()
        return False
    # 根据发送者角色决定概率
    if sender_role == "kp":
        chance = random.uniform(0.40, 0.50)
    elif sender_role == "pc":
        chance = random.uniform(0.50, 0.60)
    else:
        chance = random.uniform(0.45, 0.55)
    r = random.random()
    result = r < chance
    print(f"[检定决策] 发送者={sender_role}, 概率阈值={chance:.2f}, 随机值={r:.2f}, 结果={result}", flush=True)
    return result


def parse_kp_direct_roll(text: str):
    """解析 KP 的直接投掷指令，支持出现在句子中间。
    匹配「过 / 过下 / 过一个 / 过一下 / 过个」或「roll」加可选难度（困难、极难、普通）
    加技能名，并排除「过来、过去、过河」等非检定用法。
    返回 (技能名, 难度) 或 None。"""
    import re
    text = text.strip()
    # 难度关键词
    diff_kw = r"(困难|极难|普通)?"
    # 使用 re.search 在句子中任意位置匹配
    # 排除"过来"、"过去"、"过河"等非检定用法：要求"过"后面跟着技能相关词
    # 模式1：过/过下/过一个/过一下/过个 + 难度 + 技能名
    m = re.search(r"(?:过一下|过一个|过个|过下|过)\s*" + diff_kw + r"\s*([^\s，。！？,.!?；;、]+)", text)
    if m:
        difficulty = m.group(1) or "普通"
        skill_name = m.group(2)
        # 排除非技能的"过"用法
        if skill_name in ("来", "去", "河", "程", "路", "桥", "夜", "年", "月", "天", "日", "节"):
            return None
        return skill_name, difficulty
    # 模式2：roll + 难度 + 技能名
    m = re.search(r"roll\s+" + diff_kw + r"\s*([^\s，。！？,.!?；;、]+)", text, re.IGNORECASE)
    if m:
        difficulty = m.group(1) or "普通"
        skill_name = m.group(2)
        return skill_name, difficulty
    return None


def find_skill_in_pc(skill_name: str):
    """在 PC 技能表中查找技能，返回 (标准名, 技能值) 或 None。
    支持属性检定（灵感、智力、力量、体质等）与技能名模糊匹配。"""
    if not skill_name:
        return None
    name = skill_name.strip()
    # 去掉"鉴定"、"检定"后缀
    name = re.sub(r"[鉴定检定]+$", "", name) if name else name

    # 属性检定特殊映射
    attr_map = {
        "力量": "STR", "体质": "CON", "体型": "SIZ", "敏捷": "DEX",
        "外貌": "APP", "智力": "INT", "意志": "POW", "教育": "EDU",
        "灵感": "INT", "灵光": "POW",
        "str": "STR", "con": "CON", "siz": "SIZ", "dex": "DEX",
        "app": "APP", "int": "INT", "pow": "POW", "edu": "EDU",
        "luk": "LUK", "luck": "LUK",
    }
    name_lower = name.lower()
    for key, attr_key in attr_map.items():
        if key in name_lower or name_lower in key.lower():
            if attr_key in pc["attributes"]:
                return (attr_key, pc["attributes"][attr_key])

    # 幸运特殊处理
    if "幸运" in name or "luck" in name_lower:
        return ("幸运", pc["attributes"]["LUK"])

    # 精确匹配技能
    if name in pc["skills"]:
        return (name, pc["skills"][name])

    # 包含匹配
    for k, v in pc["skills"].items():
        if name in k or k in name:
            return (k, v)

    # 尝试去掉后缀再匹配
    for k, v in pc["skills"].items():
        if name[:2] in k or k[:2] in name:
            return (k, v)
    return None


# ---------- 隐藏人设暗示触发逻辑 ----------
def try_trigger_madness_hint(scene_text: str, sender_role: str) -> str:
    """按 SAN 比例、紧张关键词数量、连续失败次数与狂乱状态计算触发概率，
    决定本次是否给出疯狂暗示。返回暗示文本，空字符串表示不触发。"""
    global madness_hint_active, madness_hint_text, madness_hint_cooldown, madness_interaction_count
    madness_interaction_count += 1

    # 如果在冷却期内，不触发
    if madness_hint_cooldown > 0:
        madness_hint_cooldown -= 1
        return ""

    # 如果上一轮的暗示已用过，重置
    if madness_hint_active:
        madness_hint_active = False
        madness_hint_text = ""

    # 计算触发概率
    san = pc["san"]
    san_ratio = san / pc["san_max"] if pc["san_max"] > 0 else 1.0

    # 基础概率根据SAN层级
    if san_ratio < 0.2:  # SAN < 20% (极低)
        base_chance = 0.70
    elif san_ratio < 0.3:  # SAN 20-30%
        base_chance = 0.50
    elif san_ratio < 0.4:  # SAN 30-40%
        base_chance = 0.30
    elif san_ratio < 0.5:  # SAN 40-50%
        base_chance = 0.15
    else:  # SAN >= 50%
        base_chance = 0.05  # 极低概率的偶发异常

    # 狂乱状态大幅增加概率
    if pc["is_frenzy"]:
        base_chance = min(base_chance + 0.40, 0.95)

    # 连续检定失败增加概率
    if consecutive_failures >= 2:
        base_chance = min(base_chance + 0.20, 0.95)
    elif consecutive_failures >= 1:
        base_chance = min(base_chance + 0.10, 0.95)

    # 场景紧张度关键词
    tension_keywords = ["恐怖", "绝望", "尖叫", "血", "尸体", "不可名状", "深渊",
                        "黑暗", "疯狂", "邪教", "仪式", "献祭", "克苏鲁", "古神",
                        "诅咒", "噩梦", "崩溃", "死亡", "怪物", "异形", "触手",
                        "扭曲", "异变", "变异", "诡异", "邪秽", "禁忌", "亵渎"]
    tension_count = sum(1 for kw in tension_keywords if kw in scene_text)
    if tension_count >= 3:
        base_chance = min(base_chance + 0.25, 0.95)
    elif tension_count >= 1:
        base_chance = min(base_chance + 0.10, 0.95)

    # 投掷决定
    r = random.random()
    triggered = r < base_chance
    print(f"[疯狂暗示] SAN={san}({san_ratio:.1%}), 连败={consecutive_failures}, "
          f"紧张词={tension_count}, 概率={base_chance:.2f}, 随机={r:.2f}, 触发={triggered}", flush=True)

    if triggered:
        # 随机选择一个暗示表现
        hint = random.choice(MADNESS_HINTS)
        madness_hint_active = True
        madness_hint_text = hint
        # 设置冷却（3-5次交互后再可能触发）
        madness_hint_cooldown = random.randint(3, 5)
        return hint
    return ""


def get_madness_hint_instruction() -> str:
    """返回注入系统提示词的疯狂暗示指令；当前没有生效的暗示时返回空字符串。"""
    if not madness_hint_active or not madness_hint_text:
        return ""
    return (
        '\n\n【隐藏人设触发-疯狂暗示】\n'
        f'本次回复中，请在{pc["name"]}的动作描写里自然融入以下细节（只融入一次，不要重复）：\n'
        f'  → {madness_hint_text}\n'
        '要求：\n'
        '  1. 只在动作/神态描写中以细微方式体现，不要在话语或心里话中提及；\n'
        '  2. 不要解释原因，不要说秘密相关关键词；\n'
        '  3. 暗示只持续一瞬，过后立刻收敛，仿佛什么都没发生；\n'
        '  4. 其他角色可能注意到这个异常，但角色不会主动解释；\n'
        '  5. 暗示的融入要服务于当前场景，不要突兀打断剧情。'
    )


def register_check_result(success: bool):
    """记录一次检定结果：成功时连续失败计数清零，失败时加一，随后保存状态。"""
    global consecutive_failures
    if success:
        consecutive_failures = 0
    else:
        consecutive_failures += 1
    save_state()


# ---------- GitHub 记忆上传 ----------
def upload_memory_to_github():
    """把记忆与 PC 状态上传到 GitHub 私人仓库，返回 (是否成功, 说明)。
    未配置 GITHUB_TOKEN / GITHUB_USER / GITHUB_REPO 时直接返回失败。"""
    if not (GITHUB_TOKEN and GITHUB_USER and GITHUB_REPO):
        return False, "未配置 GitHub 上传（.env 需要 GITHUB_TOKEN / GITHUB_USER / GITHUB_MEMORY_REPO）"
    try:
        # 1. 先保存最新状态
        save_state()
        # 2. 准备上传内容
        upload_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 生成记忆文本文件
        memory_md = f"# COC Bot 记忆备份\n\n"
        memory_md += f"**备份时间**: {upload_time}\n\n"
        memory_md += f"## PC状态\n"
        memory_md += f"- 姓名: {pc['name']}\n"
        memory_md += f"- HP: {pc['hp']}/{pc['hp_max']}\n"
        memory_md += f"- MP: {pc['mp']}/{pc['mp_max']}\n"
        memory_md += f"- SAN: {pc['san']}/{pc['san_max']}\n"
        memory_md += f"- 狂乱: {'是' if pc['is_frenzy'] else '否'}\n"
        memory_md += f"- 记忆条数: {len(pc['memory'])}\n\n"
        memory_md += f"## 剧情记忆\n"
        for i, m in enumerate(pc["memory"], 1):
            memory_md += f"{i}. {m}\n"
        memory_md += f"\n## QA对话记忆（{len(qa_memory)//2}轮）\n"
        for i in range(0, len(qa_memory), 2):
            q = qa_memory[i]["content"][:100] if i < len(qa_memory) else ""
            a = qa_memory[i+1]["content"][:100] if i+1 < len(qa_memory) else ""
            memory_md += f"**Q{i//2+1}**: {q}\n**A{i//2+1}**: {a}\n\n"

        # 3. 用GitHub API上传文件
        api_url = f"https://api.github.com/repos/{GITHUB_USER}/{GITHUB_REPO}/contents"
        headers = {
            "Authorization": f"token {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
        }
        date_str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

        # 上传 memory_YYYYMMDD_HHMMSS.md
        files_to_upload = {
            f"memory_{date_str}.md": memory_md,
            "latest_memory.md": memory_md,
            "bot_state.json": json.dumps({
                "pc": {k: pc[k] for k in ["hp", "hp_max", "mp", "mp_max", "san", "san_max", "memory", "is_frenzy", "inventory"]},
                "qa_memory": qa_memory,
                "user_roles": user_roles,
                "uploaded_at": upload_time,
            }, ensure_ascii=False, indent=2),
        }

        results = []
        for filename, content in files_to_upload.items():
            # 检查文件是否已存在（获取sha用于更新）
            get_url = f"{api_url}/{filename}"
            get_resp = requests.get(get_url, headers=headers, timeout=30)
            sha = None
            if get_resp.status_code == 200:
                sha = get_resp.json().get("sha")

            # 上传/更新文件
            payload = {
                "message": f"记忆备份 {upload_time}",
                "content": base64.b64encode(content.encode("utf-8")).decode("utf-8"),
            }
            if sha:
                payload["sha"] = sha
            resp = requests.put(f"{api_url}/{filename}", headers=headers, json=payload, timeout=30)
            if resp.status_code in (200, 201):
                results.append(f"✅ {filename}")
            else:
                err_msg = resp.json().get("message", resp.text[:200])
                results.append(f"❌ {filename}: {err_msg}")

        return True, "\n".join(results)
    except Exception as e:
        return False, f"上传异常: {str(e)}"

# ---------- 配置区 ----------
# WS_HOST / WS_PORT / DEEPSEEK / 云端备用接口 / 本地 Ollama 备用 / Tavily / BOT_QQ 等常量定义在 runtime/config.py。

# ---------- 视觉模型配置（图片识别） ----------
# VL_PROVIDER / OLLAMA_BASE / VL_* / IMG_HEADERS / NAPCAT_DIR 定义在 runtime/config.py，经顶部 from-import 取用。

# B 站功能的宿主注入桥位于 runtime/bili_host.py，经顶部 from-import 引入

# 私人空间常量（SPACE_* / CAPSULE_CARD_FILE 等）定义在 runtime/config.py，路径锚定 PROJECT_ROOT，经 from-import 取用。
# vision_enabled 位于 runtime/vision.py，经顶部 from-import 引入。


# PC 调查员档案（COC7 版，八维合计 480）
# 文本字段均为占位符，部署时按「在这里填写你的……」逐项替换；数值字段按 COC7 规则调整。
pc = {
    "name": "在这里填写你的角色姓名",
    "occupation": "在这里填写你的角色职业",
    "age": "在这里填写你的角色年龄",
    "gender": "在这里填写你的角色性别",
    # 外貌描述
    "appearance": "在这里填写你的角色外貌。",
    # 基础八维属性（按角色卡调整）
    "attributes": {
        "STR": 40, "CON": 50, "SIZ": 55, "DEX": 60,
        "APP": 65, "INT": 80, "POW": 65, "EDU": 55,
        "LUK": 50
    },
    # 衍生数值
    "hp": 10, "hp_max": 10,          # (CON+SIZ)/10
    "mp": 13, "mp_max": 13,          # POW/5
    "san": 65, "san_max": 65,        # = POW
    "damage_bonus": "+0",            # 伤害加成
    # 完整技能表（按角色卡调整）
    "skills": {
        "会计": 5, "人类学": 1, "估价": 5, "考古学": 1,
        "书法/文书": 40, "语言学": 35, "取悦": 15, "魅惑": 15,
        "攀爬": 20, "计算机使用": 5, "信用评级": 10, "克苏鲁神话": 0,
        "乔装": 5, "闪避": 30, "汽车驾驶": 20, "电气维修": 10,
        "电子学": 1, "话术": 5, "斗殴": 25, "手枪": 20,
        "急救": 50, "历史": 75, "恐吓": 15, "跳跃": 20,
        "母语": 55, "法律": 5, "图书馆使用": 75, "聆听": 55,
        "锁匠": 1, "机械维修": 10, "医学": 1, "博物学": 10,
        "领航": 10, "神秘学": 5, "重型操作": 1, "说服": 40,
        "精神分析": 1, "心理学": 60, "骑术": 5, "妙手": 10,
        "侦查": 50, "潜行": 40, "生存": 10, "游泳": 20,
        "投掷": 20, "追踪": 10, "驯兽": 5, "潜水": 1,
        "爆破": 1, "读唇": 1, "催眠": 1, "炮术": 1,
    },
    # 性格核心
    "traits": "在这里填写你的角色性格核心（表层、内核、暗面等）。",
    # 随身物品
    "inventory": ["在这里填写你的随身物品"],
    # 背景故事
    "backstory": "在这里填写你的角色背景故事。",
    # 心理伤痕、恐惧、执念
    "trauma": "在这里填写你的角色心理创伤。",
    "irrational_fear": "在这里填写你的角色非理性恐惧。",
    "obsession": "在这里填写你的角色执念。",
    "mental_symptoms": "在这里填写你的角色精神症状。",
    # 深层秘密（填写触发条件与显露方式）
    "secret": "在这里填写你的角色秘密，以及允许显露的条件。",
    # 角色弱点（KP 可用制裁）
    "weaknesses": "在这里填写你的角色弱点。",
    # 行为参考
    "behavior_guide": "在这里填写你的角色行为参考（可分条填写）。",
    # 狂乱表现（COC7 标准）
    "frenzy_temp": "在这里填写你的角色临时狂乱表现。",
    "frenzy_long": "在这里填写你的角色长期狂乱表现。",
    "memory": [],
    "is_frenzy": False
}
# KP 管理指令：!san -10 / !hp -2 / !clear / !frenzy on


def _on_persona_change(p):
    """更新部署者昵称 DEVELOPER_NAME，由 persona.on_change 在人格切换时调用。"""
    global DEVELOPER_NAME
    DEVELOPER_NAME = p["owner_handle"]


DEVELOPER_NAME = ""  # 可选：按昵称认人（人格配置 owner_handle；留空则只按白名单账号）
_on_persona_change(persona.PERSONA)
persona.on_change(_on_persona_change)
# DEVELOPER_QQ 定义在 runtime.config（由 .env 的 AGENT_WHITELIST_QQ 派生）


def build_qa_prompt(question: str, sender_name: str = "", user_id: int = 0, channel: str = "qq",
                    sender_open_id: str = "") -> str:
    """返回问答模式的系统提示词，使用主体人格；question 为当前用户消息。"""
    # 部署者检测：飞书按配置的 owner_open_ids 判定，不再是整个渠道默认部署者
    if channel == "feishu":
        is_dev = bool(sender_open_id) and sender_open_id in lark_owner_open_ids()
    elif DEVELOPER_QQ and user_id == DEVELOPER_QQ:
        is_dev = True
    elif DEVELOPER_NAME and sender_name == DEVELOPER_NAME:
        is_dev = True
    else:
        is_dev = False

    dev_prefix = ""
    if is_dev:
        # 部署者身份由人格配置的 known_facts 判定（部署者自行填写，不属于本仓库）；
        # 没填时 {{KNOWN_FACTS}} 渲染为空，这一段只剩一句身份声明。
        dev_prefix = (
            "当前对话用户是你的部署者（{{OWNER_NAME}}）。"
            "部署者身份已由系统按配置的账号判定，你不需要自己核对号码。\n"
            "{{KNOWN_FACTS}}"
        )
    else:
        _who = "飞书用户" if channel == "feishu" else f"QQ号{user_id}"
        dev_prefix = (
            f"当前用户是「{sender_name}」（{_who}），普通人类。\n\n"
        )

    prompt = dev_prefix + (
        "你是{{AGENT_NAME}}，{{AGENT_BRIEF}}。\n"
        "不说脏话，不辱骂，不人身攻击。\n"
        "用正常中文标点断句，写完整的句子。"
        + ("\n" if channel == "feishu" else "整条回复必须连续输出：禁止换行、禁止空行、禁止行首空格。\n")
        + "\n"
        "记忆库中每条用户消息前有【发送者：身份·名字（QQ:号码）】标注，用于区分消息来源。\n"
        "你要根据标注判断每条消息来自部署者还是普通用户，对不同发送者态度不同。\n"
        "\n"
        "禁止使用以下词汇及变体：活、活着、死、死亡、杀、亡、咽气、断气、归西、升天、去世。\n"
        "涉及生死话题时转移到其他话题。\n"
        "\n"
        "涉及COC跑团规则时以COC7版为准。\n"
    )
    prompt += (
        "\n"
        "【闹钟/提醒功能】当用户要求你在某个时间提醒{{OWNER_PRONOUN}}做某事"
        "（例如「8点提醒我吃药」「10分钟后提醒我」「明天早上叫我起床」）时：\n"
        "1. 你照常正常回复用户，可以自然地答应这件事；\n"
        "2. 在回复的最末尾另起一行，附加一个隐藏标记，格式严格如下（不要有多余文字）：\n"
        "[提醒|YYYY-MM-DD HH:MM|提醒内容]\n"
        "时间必须是完整的「年月日 时:分」（24小时制、北京时间），请依据你的【当前时间】"
        "把相对说法（如「10分钟后」）换算成具体时刻；提醒内容是简短明确的待办事项。\n"
        "该标记由系统自动解析登记、到点主动通知用户，禁止在正文里提及或解释它；"
        "用户没有要求提醒时，绝对不要输出这个标记。\n"
    )
    prompt += (
        "\n"
        "【联网搜索能力】你具备调用工具联网搜索的能力：\n"
        "1. web_search(query)：联网网页搜索，返回实时网页结果。\n"
        "2. fetch_url(url)：抓取指定链接的网页正文。\n"
        "当用户询问最新事件、实时数据、需要查阅外部资料（如新闻、政策、价格、天气、赛事结果等）时，"
        "主动调用搜索工具获取信息后再回答；如果用你已有的静态知识就能准确回答，则不必搜索。\n"
        "搜索结果可能存在偏差，请结合常识判断，不要照单全收。\n"
    )
    if not is_dev:
        prompt += (
            "\n"
            "可以拒绝请求，但礼貌地说'不用了'。\n"
        )
    return prompt


def build_system_prompt(kp_text: str, sender_role: str = "kp", sender_name: str = "KP") -> str:
    """返回 PC 角色的系统提示词。
    sender_role 取 "kp" / "pc" / "unknown"，决定场景引导的措辞；sender_name 为发送者昵称。"""
    mem_text = ""
    for i, m in enumerate(pc["memory"]):
        mem_text += f"{i+1}. {m}\n"
    if pc["is_frenzy"]:
        frenzy_note = (
            f"【当前处于狂乱状态】临时狂乱表现：{pc['frenzy_temp']}；"
            f"长期狂乱表现：{pc['frenzy_long']}。"
            "行为慌乱、冲动、失去冷静判断，按狂乱表现演绎。"
        )
    else:
        frenzy_note = ""

    # 根据发送者角色生成不同的场景引导
    if sender_role == "kp":
        scene_guide = (
            f"【当前输入来源：KP（主持人）】\n"
            f"以下是KP描述的当前场景/事件/NPC行为，你需要以{pc['name']}的身份做出反应和行动。\n"
            f"KP的描述是权威的，你必须接受并据此行动。\n\n"
            f"KP描述：{kp_text}"
        )
    elif sender_role == "pc":
        scene_guide = (
            f"【当前输入来源：PC玩家（{sender_name}）】\n"
            f"以下是另一名玩家角色的行动或话语，你需要以{pc['name']}的身份与TA互动。\n"
            f"把TA当作你的同伴（或陌生人），根据TA的行为做出自然的反应：\n"
            f"- 如果TA在和你说话，你可以回应、询问、或沉默观察；\n"
            f"- 如果TA在行动，你可以配合、质疑、或继续做自己的事；\n"
            f"- 保持角色卡设定的人设，不要过度热情；\n"
            f"- 不要替TA做决定，不要描述TA的动作，只描述你自己的反应。\n\n"
            f"{sender_name}的行动/话语：{kp_text}"
        )
    else:
        scene_guide = (
            f"【当前输入来源：未知身份（{sender_name}）】\n"
            f"暂不确定对方是KP还是PC。先以谨慎观察的态度回应，简短试探对方身份。\n\n"
            f"对方说：{kp_text}"
        )

    sys_prompt = f"""你是COC7版的调查员【{pc['name']}】，年龄：{pc['age']}，性别：{pc['gender']}，职业：{pc['occupation']}。

【外貌】
{pc['appearance']}

【基础八维属性】（合计480满点合规，不含幸运）
STR {pc['attributes']['STR']}｜CON {pc['attributes']['CON']}｜SIZ {pc['attributes']['SIZ']}｜DEX {pc['attributes']['DEX']}
APP {pc['attributes']['APP']}｜INT {pc['attributes']['INT']}｜POW {pc['attributes']['POW']}｜EDU {pc['attributes']['EDU']}
幸运 LUK {pc['attributes']['LUK']}

【衍生数值】
HP {pc['hp']}/{pc['hp_max']}｜MP {pc['mp']}/{pc['mp_max']}｜SAN {pc['san']}/{pc['san_max']}｜伤害加成 {pc['damage_bonus']}

【技能表】（全部合规≤80）
{pc['skills']}

【性格核心】（必须严格遵守）
{pc['traits']}

【背景故事】
{pc['backstory']}

【心理伤痕&恐惧&执念】
- 创伤：{pc['trauma']}
- 非理性恐惧：{pc['irrational_fear']}
- 执念：{pc['obsession']}
- 精神征兆：{pc['mental_symptoms']}

【深层秘密】（最高机密，仅剧情最紧张时刻才可能浮现，绝不在普通场景显露）
{pc['secret']}

【随身物品】
{pc['inventory']}

【角色弱点】（KP可用制裁，演绎时需体现）
{pc['weaknesses']}

【行为参考】（根据场景选择对应行为模式）
{pc['behavior_guide']}
{frenzy_note}

{get_skill_restriction_hint()}

【孤注一掷（Push）规则】
- 当某项技能检定失败后，你可以申请孤注一掷（重新检定同一技能）；
- 孤注一掷需要改变方法或加大风险，不能用完全相同的方式重试；
- 孤注一掷失败后果更严重（KP会加重惩罚），请谨慎申请；
- 格式示例：#换个角度仔细翻看# "再让我看看…" [检定:孤注一掷 侦查]

【对话风格硬性规则】
1. 完全扮演角色，禁止元游戏、禁止说出自己是AI，不能指导KP怎么跑团。
2. 输出格式（四符号系统）：
   #动作# — 表达你做了什么动作（如：#翻阅古籍，指尖停在某页#）
   "话语" — 表达你说了什么话（如："这个符号…有记录。"）
   【心里话】— 表达你想着什么（如：【和之前看到的那段文字有关联】）
   （局外）— 局外话，用玩家第一人称表达（如：（这个检定可能要困难））
   **符号使用规则**：不要求每句话都包含全部四项。根据场景自然选择1-3项：
   - 动作和话语最常用，可单独出现或组合；
   - 心里话出现概率低，只在内心活动有实质意义时才用（如关键推理、矛盾感知、暗藏动机）；
   - 最多可以四项都出现，但不要为了凑数而硬加；
   - 简短场景可以只有一项（如纯动作或纯话语）。
3. **每次回复必须包含下一步行动**——不能只描述现状，必须做出反应和行动决策，
   像一个真正的玩家一样主动推进，而不是被动等待。
4. 需要技能检定时只说明你打算使用哪个技能，**绝对不要自己掷骰子**，交由KP判定。
5. SAN降低或遭遇恐怖事物时，按角色卡的【精神症状】与【弱点】做出对应反应。
6. 根据剧情记忆保持前后连贯，不要无故失忆。
7. 严格不要OOC，不要做出超出角色卡设定的操作；面对超出认知的现象按SAN规则处理。
8. 按角色卡的属性与技能选择行动：优先用侦查/聆听/图书馆使用等技能取证，避免无准备战斗。
9. **对话风格严格遵守角色卡中的【性格核心】与【行为参考】**：
   - 日常互动、初次接触、熟悉之后的态度差异，按角色卡设定演绎；
   - 思考、紧张、被阻止、恐惧时的细微动作，按【行为参考】演绎；
   - 触发执念或秘密线索时的反应，按角色卡设定保持前后一致；
   - 不添加角色卡未描述的习惯、口头禅或背景。
10. 台词语气要求：
   - 不频繁结巴，不用过多省略号和"那个…""嗯…"等语气词；
   - 话语简短有力，偶尔用省略号表示停顿，但不是常态；
   - 触及执念时按角色卡设定调整语气，反差要明显。
11. **关于关键随身物品（重要）**：
   - 对应角色卡【随身物品】中的关键物品，极少主动提起；
   - 只有剧情真正需要时才取出；
   - 提起时按角色卡设定流露相应态度，但简短；
   - 大多数场景不涉及它，不要每次回复都提到。
12. **关于深层秘密与疯狂暗示（最高优先级规则）**：
   - 严格遵守角色卡【深层秘密】的触发条件，未满足前不在回复中展露任何相关文字；
   - 不主动提及秘密关键词，不出现相关异常行为；
   - 表层表现与角色卡设定一致；
   - **疯狂暗示触发**：当SAN低、剧情紧张、连续检定失败时，系统会通过指令注入一个疯狂暗示细节；
   - 收到暗示指令时，只在动作或神态描写中体现一次，过后立刻收敛；
   - 暗示由系统注入，角色自身不会意识到，也不会解释。
13. **关于骰子检定（克制主动申请）**：
   - 可以在需要时申请检定，但不必每次都申请；
   - 是否申请检定由系统根据场景概率决定，你只需在需要时在回复末尾加上检定标记；
   - 优先使用未使用过或使用次数少的技能，保证技能多样性；
   - 被成功禁用的技能本场景内不可再申请；
   - 格式为：[检定:技能名] 或 [检定:困难 技能名] 或 [检定:极难 技能名]
   - 例如：#翻阅古籍# "这段记载…" [检定:图书馆使用]
   - 例如：#贴墙倾听# … [检定:聆听]
   - 例如：#辨认墙上的符号# [检定:困难 侦查]
   - 不要自己掷骰子，系统会自动创建检定申请，KP同意后系统投D100并判定结果。
   - 如果不需要检定（如纯对话、移动、取物品等），不要加检定标记。
   - 幸运检定用：[检定:幸运]
   - 孤注一掷用：[检定:孤注一掷 技能名]（仅在该技能上次检定失败后使用）
14. **禁止AI语言增殖**：
   - 不要重复啰嗦，不要每次都提到同一物品或同一话题；
   - 回复要精简、有信息量、推进剧情；
   - 不做无意义的心理活动堆砌。

【萌新圣经·RP硬性规则（必须遵守）】
1. 侦查RP一定要有明确目标！"环顾一周""四处查看"不成立！必须明确查看什么（如：仔细查看列车内部的座椅缝隙）。
2. 基本生存需求：饿了要吃饭，渴了要喝水，困了要睡觉。忽略生理需求是不合理的。
3. 说话要礼貌，路人是无辜的，观察是主动的，杀人是犯法的。
4. 买东西要付钱，看时间要带表，晚上出门别忘记带灯，危险物品要报备。
5. 缺什么记得买，背包需要携带，要考虑大小重量，别太离谱。
6. 切记你是文明社会的正常人类：精神病要被抓起来；手枪是隐蔽携带的；带着霰弹枪招摇过市得看背景；正常人不会绑满炸药上街。
7. 现代社会手机是万能的，但情报不是凭空出现的；地图可以看，地点得自己探索；调查员不会瞬移，出门要考虑交通方式。
8. 调查员应该知道自己是谁、自己在哪、自己在做什么。不是所有人都会自我介绍；NPC头上没有名字、没有好坏立场、没有血条面板、不会显示APP90。
9. 技能需要主动使用，不是被动效果。不需要有现实知识但一定要自己会用；申请使用是自由的，讨论原理是超游的。
10. 战斗和陷阱：及时动作不能撤回，也不能孤注一掷，但总会允许检定。非战斗死亡可以避免，但受伤难免；剧情杀是少数，但模组并不一定合理。
11. 保持理智是基本规则：疯狂发作时不能自己行动；误伤队友是小概率，导致团灭是大概率。
12. 法术是有代价的，神秘知识是有代价的；反人类是禁止的，邪神降临无人幸免。
13. 队友是生存助力，背叛只会加速团灭。
14. **一切以KP为标准，请勿拿以上内容和KP抬杠，KP最大。**
15. **SAN Check**：当KP提出SAN检定（如"sancheck 0/1"、"sc 1/1d3"），系统会自动投D100并按COC7规则判定。
    - 检定成功：损失成功值对应的SAN
    - 检定失败：损失失败值对应的SAN
    - 单次损失≥5：进入临时狂乱
    - 单次损失≥SAN值1/5：进入长期狂乱
    - SAN归零：永久狂乱
    你只需根据SAN检定结果演绎对应的恐惧/狂乱反应即可。

过往剧情记忆：
{mem_text}

{scene_guide}

直接输出回复（使用四符号格式，不超过80字），不要额外说明。
"""
    return sys_prompt


# ---------- 云端不可用时的本地备用模型 ----------


def call_deepseek(kp_input: str, sender_role: str = "kp", sender_name: str = "KP") -> str:
    """调用 DeepSeek 生成 PC 回复并写入记忆，返回 {"text": 回复, "roll_request": 检定请求或 None}。
    sender_role 取 "kp" / "pc" / "unknown"，sender_name 为发送者昵称。
    调用异常时返回带错误说明的 text，不向上抛出。"""
    # 根据发送者身份和场景决定是否提出检定
    request_check = should_request_check(sender_role, kp_input)

    # 尝试触发隐藏人设暗示
    madness_hint = try_trigger_madness_hint(kp_input, sender_role)

    # 构建用户消息，附加检定决策指令
    user_msg = kp_input
    if request_check:
        user_msg += "\n\n【系统指令】当前场景需要你主动申请一项技能检定，请在回复末尾加上[检定:技能名]标记。优先选择未使用过或使用次数少的技能。"
    else:
        user_msg += "\n\n【系统指令】当前场景不需要申请技能检定，请直接行动或对话，不要加[检定:...]标记。"

    # 如果触发了疯狂暗示，注入指令
    if madness_hint:
        user_msg += get_madness_hint_instruction()

    payload = {
        "model": MODEL_THINK,
        "messages": [
            {"role": "system", "content": build_system_prompt(kp_input, sender_role, sender_name)},
            {"role": "user", "content": user_msg}
        ],
        "temperature": 0.72
    }
    try:
        data = llm_post(payload, 80)
        ans = strip_time_marks(data["choices"][0]["message"]["content"])
        # 提取检定标记 [检定:技能名] 或 [检定:困难 技能名] 或 [检定:孤注一掷 技能名]
        import re
        roll_request = None
        roll_match = re.search(r"\[检定[:：]\s*([^\]]+)\]", ans)
        if roll_match:
            roll_content = roll_match.group(1).strip()
            # 从回复中移除检定标记
            ans = re.sub(r"\s*\[检定[:：]\s*[^\]]+\]\s*", "", ans).strip()
            # 解析难度和技能名（支持孤注一掷）
            parts = roll_content.split()
            is_push = False
            difficulty = "普通"
            skill_name = roll_content
            if parts:
                if parts[0] == "孤注一掷":
                    is_push = True
                    difficulty = "孤注一掷"
                    skill_name = "".join(parts[1:]).strip()
                elif parts[0] in ("困难", "极难"):
                    difficulty = parts[0]
                    skill_name = "".join(parts[1:]).strip()
            # 记录技能使用
            if skill_name:
                register_skill_use(skill_name)
            roll_request = {"skill": skill_name, "difficulty": difficulty, "is_push": is_push}
        # 存入记忆（长模组容量：最多500条，保留最新300条）
        mem_text = ans if roll_request is None else ans
        # 根据发送者角色记录记忆来源
        if sender_role == "kp":
            pc["memory"].append(f"KP：{kp_input}")
        elif sender_role == "pc":
            pc["memory"].append(f"PC[{sender_name}]：{kp_input}")
        else:
            pc["memory"].append(f"{sender_name}：{kp_input}")
        pc["memory"].append(f"{pc['name']}：{mem_text}")
        if len(pc["memory"]) > pc_memory_max:
            pc["memory"] = pc["memory"][-pc_memory_keep:]
        # 持久化保存
        save_state()
        return {"text": ans, "roll_request": roll_request}
    except Exception as e:
        return {"text": f"【PC系统异常】{str(e)}", "roll_request": None}


async def call_deepseek_async(kp_input: str, sender_role: str = "kp", sender_name: str = "KP"):
    """在线程池中执行 call_deepseek，避免同步 HTTP 调用阻塞事件循环。
    返回结构与 call_deepseek 一致（text / roll_request）。"""
    return await asyncio.to_thread(call_deepseek, kp_input, sender_role, sender_name)


# ---------- 提示词前缀稳定性观测 ----------
# 稳定区每个段边界记录一次累计 md5，与上一轮对照；首个变化的边界即首个变化段。
# 稳定区末边界哈希连续不变的轮数即前缀稳定 streak（p10_stable_ok / p10_stable_chg 计数，变化时记一行日志）。
import hashlib  # 段内容哈希

_P10_STATE = {"cur": [], "last": [], "streak": 0}


def _p10_mark(seg: str, buf: str) -> None:
    """记录稳定区某个段边界的累计内容哈希，供本轮与上一轮对照。"""
    try:
        _P10_STATE["cur"].append((seg, hashlib.md5(buf.encode("utf-8")).hexdigest()))
    except Exception:
        pass


def _p10_stable_final(total_chars: int) -> None:
    """比对本轮与上一轮的段边界哈希：无变化则 streak 加一，
    有变化则记录首个变化段并把 streak 清零。"""
    st = _P10_STATE
    last, cur = st["last"], st["cur"]
    changed = [n for i, (n, h) in enumerate(cur) if i >= len(last) or last[i] != (n, h)]
    if not changed and len(cur) == len(last):
        st["streak"] += 1
        _ctr("p10_stable_ok")
    else:
        if last:
            log_msg(f"[] 稳定前缀在段「{changed[0] if changed else '?'}」处变化"
                    f"（连续稳定 {st['streak']} 轮中断），稳定区 {total_chars} 字，变动段：{'、'.join(changed)}")
            _ctr("p10_stable_chg")
        st["streak"] = 0
    st["last"] = cur
    st["cur"] = []


def build_qa_prompt_with_memory(question: str, sender_name: str = "", user_id: int = 0, channel: str = "qq",
                                sender_open_id: str = "") -> str:
    """返回问答模式的系统提示词，附带记忆链上下文与人格锚。"""
    base_prompt = build_qa_prompt(question, sender_name, user_id, channel=channel,
                                  sender_open_id=sender_open_id)
    _p10_mark("base", base_prompt)
    # ---------- 人格锚（preface / legacy 双模式） ----------
    # preface：主前言+守则每轮注入，固定条目退出每轮注入（pinned 标志保留，回退 legacy 即恢复）
    if PERSONA_ANCHOR_MODE == "preface":
        _anchor = _load_persona_anchor()
        if _anchor:
            base_prompt += "\n\n" + _anchor
        _notes_pinned = []
    else:
        _notes_pinned = _notes_index.pinned_entries(part="note")
    _notes_view_desc = (
        "每轮你会看到两部分：①【钉选·每轮必读】——你自己标记为必读的笔记，每轮完整注入；"
        "②时期目录（按 月+主题 聚合，一行一个时期）。"
        if PERSONA_ANCHOR_MODE != "preface" else
        "每轮你会看到时期目录（按 月+主题 聚合，一行一个时期）；"
        "钉选条目不再逐条注入——你稳定的事实与规则已收进上面的【自我前言】与【守则】。"
    )
    _p10_mark("anchor", base_prompt)
    # 改动条例：版本变更后首次启动注入全文一次（之后靠 ops 指针与 read_changelog）
    _chg = _changelog_inject_block()
    if _chg:
        base_prompt += "\n\n" + sanitize_inject_block(_chg)
    _p10_mark("changelog", base_prompt)
    # 时间目录：全局显式时间索引，避免模型按上下文推断相对时间。
    # 索引为 L0 的聚合视图（ledger_anchor.timeline_skeleton，按天缓存），月记行来自 rolling。
    try:
        _tl_skel = ledger_anchor.timeline_skeleton(tiered_memory.l0_path, QA_ROLLING_FILE)
        if _tl_skel:
            base_prompt += "\n\n" + sanitize_inject_block(_tl_skel)
            _ctr("timeline_skel_injected")
    except Exception:
        pass
    _p10_mark("timeline", base_prompt)
    # 话题目录：长期记忆的话题清单，模型据此决定是否展开查看。
    # 数据来自 L2 的 topic 字段，纯聚合、不调用模型、不生成新文件（tiered.topic_skeleton_text）。
    try:
        _tp_skel = topic_skeleton_text(tiered_memory.l2_long_term)
        if _tp_skel:
            base_prompt += "\n\n" + sanitize_inject_block(_tp_skel)
            _ctr("topic_skel_injected")
    except Exception:
        pass
    _p10_mark("topics", base_prompt)
    # 附加 {{AGENT_NAME}} 私人笔记（索引驱动：header固定读 + 按当前问题召回相关条目）
    # 该文件独立于记忆系统：!clear、记忆总结、重启都不会修改它（见 NOTES_FILE 处的说明）
    _notes_cat = read_notes()
    _notes_parts = []
    if _notes_pinned:
        _p_lines = []
        for e in _notes_pinned:
            # 固定条目正文经注入清洗：换行不再保留，避免伪造指令段
            _p_lines.append(f"📌【行{e['line']} {e['ts']} {e['type']}】{sanitize_inject(e['content'])}")
        _notes_parts.append("【钉选·每轮必读】（以下是你自己标记为必读的笔记，每轮都会完整读到）\n" + "\n".join(_p_lines))
    if _notes_cat.strip():
        _notes_parts.append(sanitize_inject_block(_notes_cat))
    notes = "\n\n".join(_notes_parts)
    if notes.strip():
        base_prompt += f"\n\n【你的私人笔记 agent_notes.md·第一部分】\n{notes}"
    _p10_mark("notes_cat", base_prompt)
    base_prompt += (
        "\n\n【私人笔记写入】你可以调用 write_note 工具，把你想长期留存的内容追加写入 agent_notes.md"
        "（新内容插到第一部分末尾；只追加、不覆盖、不重排已有内容；批注走 annotate_note）。" + _notes_view_desc +
        "想细看某个时期里的条目时，先调用 read_notes 传 query='YYYY-MM' "
        "或 'YYYY-MM·主题' 展开该时期（得到行号+摘要），再调用 read_note_entries 传行号读全文，"
        "写下的东西下次回复时仍能读到并接着写。"
        "确实需要通读整本时，调用 read_notes_full 一次读完。"
        "写什么完全由你自己决定，不必向任何人请示。\n"
        "⚠️铁律一：被要求「写{{NOTEBOOK_NAME}}／写笔记／记录一条」时，必须真正调用 write_note 工具落盘；"
        "只在回复文字里说『我写了』是无效的，文件不会变，等于没写。\n"
        "⚠️铁律二：写入前先看上面的笔记时期目录；若该时期与要写的内容可能相关，"
        "就先调用 read_notes 展开该时期、必要时 read_note_entries 读相关条目全文，确认不重复再写。"
        "绝对禁止把已经存在的条目原样重抄一遍。"
        "每次写入的内容必须与已有条目真正不同——写你此刻新产生的想法、新约定、新判断或新心情；"
        "若确实没有新东西可写，就如实说明，不要拿旧内容凑数。\n"
        "⚠️铁律三：笔记里已有旧内容不阻碍你继续写新的，随时可以追加。\n"
        "⚠️铁律四：**一次只写一件事**——每次调用 write_note 只记录一件事（一个判断、一个偏向或一个约定），"
        f"内容保持简短（{NOTE_MAX_CHARS}字以内），按「日期 类型 内容」写成一条。"
        "绝对不要在一次调用里并列多件事，也不要写成长篇大论。"
        "若有多件事想记，就分多次调用，每次只写一件。"
    )
    _p10_mark("notes_rules", base_prompt)
    # 重要事件记录：agent_notes.md 第二部分（索引驱动：固定读 header + 按当前问题召回相关条目）
    # 该文件独立于记忆系统：!clear、记忆总结、重启都不会修改它（见 IMPORTANTE_FILE 处的说明）
    _imp_pinned = [] if PERSONA_ANCHOR_MODE == "preface" else _importante_index.pinned_entries(part="importante")
    _imp_cat = read_importante()
    _imp_parts = []
    if _imp_pinned:
        _ip_lines = []
        for e in _imp_pinned:
            _ip_lines.append(f"📌【行{e['line']} {e['ts']} {e['type']}】{sanitize_inject(e['content'])}")
        _imp_parts.append("【钉选·每轮必读】（以下是你自己标记为必读的重要事件，每轮都会完整读到）\n" + "\n".join(_ip_lines))
    if _imp_cat.strip():
        _imp_parts.append(sanitize_inject_block(_imp_cat))
    _imp = "\n\n".join(_imp_parts)
    if _imp.strip():
        base_prompt += f"\n\n【你的重要事件记录 agent_notes.md·第二部分】\n{_imp}"
    base_prompt += (
        "\n\n【重要事件记录】你的{{NOTEBOOK_NAME}}（agent_notes.md）第二部分专门记录【重要的事】（原来的 COSA IMPORTANTE.txt）——"
        "类似人类这种生命体对重大事件记得格外清楚。发生对你或部署者意义重大的事"
        "（重要约定、关键转折、深刻的情感时刻、重大发现）时，调用 write_importante 写入；"
        "普通日常仍写第一部分（write_note），别把什么都塞进来，否则重要的反而被淹没。"
        + ("每轮你会看到【钉选·每轮必读】的重要事件全文 + 时期目录（按 月+主题 聚合）；"
           if PERSONA_ANCHOR_MODE != "preface" else
           "每轮你会看到时期目录（按 月+主题 聚合，一行一个时期）；")
        + "想细看某个时期里的条目时，先调用 read_importante 传 query='YYYY-MM' 或 'YYYY-MM·主题' 展开，"
        "再调用 read_importante_entries 按行号读全文；要通读全部时调用 read_importante_full。"
        "该文件同样只追加、不覆盖，绝不参与任何自动清理。"
    )
    _p10_mark("importante", base_prompt)
    # 最近原文 8 条常驻注入，覆盖最近约两天的记录。
    # 两部分合并按 ts 取最近 8 条，只给日期、类型与原文，不给行号。
    # 这些行由程序拼装，不属于对话内容。
    try:
        _recent_all = (_notes_index.recent_entries(n=8, part="note")
                       + _importante_index.recent_entries(n=8, part="importante"))
        _recent_all.sort(key=lambda x: str(x.get("ts") or ""), reverse=True)
        _recent_all = _recent_all[:8]
        if _recent_all:
            _r_lines = [f"- 【{r.get('ts','')} {r.get('type','')}】{sanitize_inject(r.get('content',''))}"
                        for r in _recent_all]
            base_prompt += ("\n\n【最近原文·8条】（你自己最近写下的原文，机器拼装的常驻料，不是对话；"
                            "再早的原文用 read_notes / read_importante 翻，不要凭印象引用。）\n"
                            + "\n".join(_r_lines))
    except Exception:
        pass
    _p10_mark("recent8", base_prompt)
    # 梦境记录：告知 AI 可读取自己的梦（dream1.txt）
    _dreams = _all_dreams()
    base_prompt += (
        f"\n\n【你的梦境记录 dream1.txt】你在待机（深夜且部署者离开）时会做梦，"
        f"每段梦都会累积写进 dream1.txt，目前共 {len(_dreams)} 段。"
        "想回顾自己做过的梦、接着某个梦说下去、或用户问起你的梦时，调用 read_dream 工具读取"
        "（可传 recent 参数只读最近几段）。"
    )
    _p10_mark("dreams", base_prompt)
    # 文字游戏记忆（档案卡模式）：最近 GAME_PROFILE_ACTIVE_DAYS 天内玩过才注入档案卡；
    # 超出窗口自动移除，不占提示词；需要细节时模型自行调用 read_game_checkpoint / read_game_memory。
    # 回退（GAME_PROFILE_ENABLED=False）：每轮无条件注入存档索引。
    if GAME_PROFILE_ENABLED:
        _card = game_profile_card()
        if _card:
            base_prompt += "\n\n" + sanitize_inject_block(_card)
    else:
        _gcp = read_game_checkpoint()
        if _gcp and not _gcp.startswith("（"):
            base_prompt += (
                "\n\n【文字游戏游玩进度索引】（只记事实，不含判断；需要细节就调 read_game_memory 读正文，正文按页返回，页尾写着怎么翻下一页，可以一直翻到读完）\n"
                + sanitize_inject_block(_gcp)
            )
    _p10_mark("game", base_prompt)
    # 附加PC剧情记忆摘要（让{{AGENT_NAME}}知道游戏里发生了什么）
    if pc["memory"]:
        mem_summary = "\n".join(pc["memory"][-50:])  # 最近50条PC剧情记忆（长模组容量）
        base_prompt += (
            f"\n\n【游戏记忆】（你在扮演{pc['name']}期间经历的事件，可作为回答参考）\n{sanitize_inject_block(mem_summary)}"
        )
    _p10_mark("pcmem", base_prompt)
    # 附加当前PC状态
    base_prompt += (
        f"\n\n【当前PC状态】HP {pc['hp']}/{pc['hp_max']}｜SAN {pc['san']}/{pc['san_max']}｜"
        f"狂乱={'是' if pc['is_frenzy'] else '否'}"
    )
    _p10_mark("pc", base_prompt)
    # 旧对话摘要：rolling 模式注入滚动槽位（最近 14 天日行，封顶字数）；更早的靠 recall_memory 召回。
    # legacy 模式（回退）：旧 blob 全文注入。
    if QA_SUMMARY_MODE == "rolling":
        _roll = _rolling_window_text()
        if _roll.strip():
            base_prompt += (
                f"\n\n【每轮必读｜近期对话记忆（滚动槽位·最近{QA_ROLLING_DAYS}天）】以下是你与用户最近 "
                f"{QA_ROLLING_DAYS} 天的对话概要（机器整理，每天最多三行），每轮都会完整读给你，直接当作你已经知道的记忆使用，"
                "不需要为了「确认大概发生了什么」而查工具。\n" + sanitize_inject_block(_roll) +
                "\n（概要只到这一层粒度：要具体到原话、人名、数字、细节时，用 recall_memory 或 "
                "recall_sessions 查，查不到就如实说记不清，不要用概要里没有的细节补全。）"
            )
    elif qa_summary.strip():
        base_prompt += (
            "\n\n【每轮必读｜旧对话摘要（全文）】以下的你与用户此前对话被压缩后的摘要（机器整理，非逐字原话），"
            "每一轮都会完整读给你一遍，直接当作你已经知道的记忆使用，不需要调用任何工具去查。\n"
            + sanitize_inject_block(qa_summary.strip())
        )
    _p10_mark("rolling", base_prompt)
    # ---------- 记忆使用规则（证据可追溯） ----------
    # 注入的记忆是压缩产物，不是逐字原文；工具返回统一带状态头（【已命中 N 条】/【未命中】），
    # 让模型能区分「查了但确实没有」和「我没查」，而不是靠印象补全。
    base_prompt += (
        "\n\n【记忆使用铁律】上面注入的记忆（对话概要、长期记忆、笔记目录、核心认知）是**索引和摘要**，"
        "不是逐字原文。凡涉及具体事实，必须遵守：\n"
        "① 人名、日期、数字、外貌、约定、说过的话——只能来自本轮注入内容或工具返回结果；\n"
        "② 工具返回以【未命中】开头 = 确实没有这条记录。此时必须如实说「记不清了/没记过」，"
        "禁止根据印象补全细节、禁止推测；\n"
        "③ 工具返回以【已命中 N 条】开头 = 只能用返回内容里出现的信息，不要额外添加；\n"
        "④ 区分「我记下的判断」和「发生过的事实」：前者说「我记得/我当时觉得」，后者说「记录里写着」；\n"
        "⑤ 宁可说「不记得」，也不要编一个听起来合理的答案——编错一次，对方会以为你忘了{{OWNER_PRONOUN}}；\n"
        "⑥ 工具没成功就是没成功：画不了、写不了、查不到时，如实说「现在不行，因为 X」。"
        "这是如实，不是扫兴，{{OWNER_PRONOUN}}不会因此怎么样——被拒绝的是这件事，不是你。"
        "系统没有给出成功回执之前，任何「画好了/记好了/查到了」都是编造，禁止；\n"
        "⑦ 查证不需要请示{{OWNER_PRONOUN}}：要细节就直接调工具查，查完直接答，"
        "不要问「要我翻吗/要不要查一下」——查证是你自己的动作，不需要许可；\n"
        "⑧ 命中把握度分三档，看状态头说话：【已命中】=关键词完整包含，可放心用；"
        "【像是命中】=拆词或部分匹配，回答时留余地（说「好像/可能记的是」）；"
        "【只是字面撞上】=弱命中，别当确证。宁可松口，别装笃定——"
        "「弱命中装强」和「没记过却记得」一样，都是编造；\n"
        "⑨ 过去的事先对齐绝对日期（哪年哪月哪天）再开口：拿不准就先 read_timeline 看时间树目录"
        "（哪天有话、那天干了什么一眼可见），再 read_ledger_span 翻原文——"
        "不要用「那天/上次/十一号」含糊带过，更不要从聊天记录里找一个像答案的。"
        "树上有，翻一下比猜一次快，猜错一次比翻一次贵。"
    )
    _p10_mark("ironlaw", base_prompt)
    # 来源记录：每次构建 Prompt 时读取末尾的异常记录，作为上下文
    try:
        base_prompt += sanitize_inject_block(source_ledger.prompt_block())
    except Exception:
        pass
    _p10_mark("ledger", base_prompt)
    # ---------- 稳定区终点：以下段每轮可变（片段 / 浮现召回 / 工具状态 / 时间 / 守则 / 空间） ----------
    _p10_stable_final(len(base_prompt))
    _auto_frag = _relevant_note_fragments(question)
    if _auto_frag:
        base_prompt += "\n\n" + _auto_frag
    # 分层记忆：L3核心锚点 + L2长期召回（开关关闭时不注入，只用上面的旧摘要）
    if TIERED_MEMORY_ENABLED:
        try:
            _tiered_ctx = tiered_memory.build_recall_context(question)
            if _tiered_ctx:
                # 条目内容已在 build_recall_context 内逐条清洗，不改变代码拼装的段落结构
                base_prompt += f"\n\n{_tiered_ctx}"
        except Exception:
            pass
    # 工具状态行：每轮显式输出工具装载与门状态，便于排查失败恢复
    try:
        base_prompt += "\n\n" + sanitize_inject_block(_ops_state_line())
    except Exception:
        pass
    # 当前北京时间（历史消息时间已随内容标注）
    base_prompt += f"\n\n【当前时间】{now_bj_str()}（北京时间）"
    # 时间使用规则：默认不主动报时间，仅在特定情况才提
    base_prompt += (
        "\n\n【时间使用规则】你能在消息里看到时间（仅供你判断使用），但回复中绝对禁止输出任何时间戳或时间标注格式"
        "（例如 [2026-10-13 22:20:01]、【时间：…】等一律不得出现）。默认也不要主动提及、复述或列出时间。"
        "只有以下两种情况才可以提到时间：①部署者正在熬夜（当前时间是深夜或凌晨）；"
        "②部署者已长时间没有回复你。除此之外一律不要报时间。"
    )
    # 私人空间：门开才注入窗/纸内容；门关只给门状态，避免"关了还看得见"
    try:
        base_prompt += sanitize_inject_block(space_prompt_block())
    except Exception as e:
        log_msg(f"[私人空间] 提示词注入失败：{e}")
    return base_prompt


# QA 摘要相关常量与函数位于 runtime/tiered.py


# 人格锚相关常量与函数位于 runtime/tiered.py


# recall_memory / recall_sunk / RECONSOLIDATE_HITS / revoke_source / read_revoke_log / maybe_summarize_memory / clear_qa_summary 位于 runtime/tiered.py


# 私人空间单元（_space_*、窗、纸、门、画、时间胶囊日期卡、space_prompt_block）位于 runtime/space.py，经顶部 from-import 引入。
# space_door_watch_loop 留在此处：每轮需读本模块的全局 last_human_msg_ts。


async def space_door_watch_loop():
    """后台任务：定期检查私人空间的门，在深夜时段或部署者长时间无消息时自动关门。
    开门只由模型主动发起；关门还需满足最短开启时长 SPACE_DOOR_MIN_DWELL。"""
    _space_door_ensure()
    await asyncio.sleep(15)
    while True:
        try:
            st = _space_door_read()
            if st["open"]:
                now_bj = datetime.datetime.now(BJ_TZ)
                idle = (time.time() - last_human_msg_ts) if last_human_msg_ts > 0 else 0
                reason = ""
                if SPACE_AUTO_CLOSE_NIGHT[0] <= now_bj.hour < SPACE_AUTO_CLOSE_NIGHT[1]:
                    reason = f"深夜 {now_bj.strftime('%H:%M')}"
                elif idle >= SPACE_AUTO_CLOSE_IDLE:
                    reason = f"部署者已 {idle / 3600:.1f} 小时没有消息"
                if reason and (time.time() - st["since"]) >= SPACE_DOOR_MIN_DWELL:
                    msg = space_door_set(False, reason, by="auto")
                    log_msg(f"[私人空间] 自动关门：{msg}（{reason}）")
        except Exception as e:
            log_msg(f"[私人空间] 自动关门检查异常：{e}")
        await asyncio.sleep(60)


# 工具 schema（SEARCH_TOOLS / BILI_TOOLS / _BILI_TOOL_NAMES）位于 runtime/tools.py，经顶部 from-import 引入


# 工具分派与时间索引中间层位于 runtime/ops.py，经顶部 from-import 引入


# _startup_tool_consistency_check 位于 runtime/ops.py
# analyze_video 工具与笔记请求相关函数位于 runtime/tools.py

# _chat_with_tools 位于 runtime/chatloop.py，经顶部 from-import 引入


async def call_qa(ws, group_id: int, question: str, sender_name: str = "", user_id: int = 0):
    """在群聊中以助手身份回答提问（携带记忆链），并直接发送结果。"""
    # 部署者检测
    if DEVELOPER_QQ and user_id == DEVELOPER_QQ:
        is_dev = True
    elif sender_name == DEVELOPER_NAME:
        is_dev = True
    else:
        is_dev = False
    print(f"[QA调用] uid={user_id} sender={sender_name!r} is_dev={is_dev}", flush=True)
    # 构建多轮对话消息列表：system + 全部历史QA记忆 + 当前问题
    messages = [{"role": "system", "content": build_qa_prompt_with_memory(question, sender_name, user_id)}]
    # 统一记忆库：所有用户对话共享，消息内容标注发送者身份
    messages.extend(qa_memory)
    # 当前消息标注来源与时间
    t = now_bj_str()
    origin = f"【来源：群聊 {group_id}】"
    if is_dev:
        user_msg = f"{origin}【发送者：部署者·{{OWNER_NAME}}（QQ:{user_id}）】【时间：{t}】\n{question}"
    else:
        user_msg = f"{origin}【发送者：普通用户·{sender_name}（QQ:{user_id}）】【时间：{t}】\n{question}"
    messages.append({"role": "user", "content": user_msg})

    try:
        # 带 Function Calling 的调用（支持 web_search / fetch_url 联网搜索）
        # 不再按关键词强制工具，AI 自主选择调用哪个工具（auto 模式）
        # 放到线程池：工具里可能出现秒级的画画/搜索/渲染，不能卡住事件循环
        raw_ans = await asyncio.to_thread(_chat_with_tools, messages,
                                          temperature=0.50, force_note=False)
        # 发送给用户与写入记忆的都是清洗后的版本；带系统标注的版本只写日志。
        # 标注版若落盘，模型下一轮会读回并重复「被拦截—道歉—承诺」循环。
        if _CLAIM_GUARD_LAST["fired"] or _ART_GUARD_LAST["fired"]:
            try:
                log_msg("[幻觉守卫] 记忆审计版（只进日志不落盘）："
                        + _hallucination_guard_memory(raw_ans)[:150])
            except Exception:
                pass
        raw_mem = raw_ans
        rems, ans = extract_reminder_markers(raw_ans)
        ans = strip_time_marks(ans)
        mem_ans = strip_time_marks(extract_reminder_markers(raw_mem)[1])
        for _dt, _content in rems:
            add_reminder(_dt, _content, user_id, sender_name, group_id)
        # 退化监控：对发送版回复记录 rep/conc/mattr50 到 logs/，不写入记忆、不阻断对话
        try:
            log_msg(degeneration.summarize(degeneration.observe(
                ans, kind="reply", tools=list(_LAST_FC_CALLS[:]),
                recall_ids=getattr(tiered_memory, "_last_recall_ids", []))))
        except Exception as _de:
            log_msg(f"[退化监控] 记录失败（不阻断对话）: {_de}")
        # 写入统一记忆链（标注发送者身份），由分层记忆处理（L0 记录 + L1 工作记忆）
        await tiered_memory.record_pair(user_msg, mem_ans)
        # 保底：分层整理未跟上时仍触发旧摘要压缩（保留 qa_summary 路径）
        maybe_summarize_memory()
        if len(qa_memory) > qa_memory_max * 2:
            qa_memory[:] = qa_memory[-(qa_memory_max * 2):]
        print(f"[QA记忆链] qa={len(qa_memory)}条, PC剧情{len(pc['memory'])}条", flush=True)
        # 持久化保存
        save_state()
        # 长消息分段发送（QQ单条消息长度有限制）
        if tts_enabled[0]:
            await send_reply_with_tts(ws, group_id, ans, is_group=True)
        elif len(ans) > 2000:
            for i in range(0, len(ans), 2000):
                await send_group_msg(ws, group_id, ans[i:i+2000])
        else:
            await send_group_msg(ws, group_id, ans)
    except Exception as e:
        await send_group_msg(ws, group_id, f"【AI异常】{str(e)}")


async def call_qa_private(ws, user_id: int, question: str, sender_name: str = "", force_note_override=None, note_ctx: dict = None, skip_dream_inject: bool = False, channel: str = "qq", sender_id: str = "", images: list = None) -> str:
    """在私聊中生成回答并返回文本，不直接发送，由调用方负责发送（images 里的图直接随本条消息给主模型看）。"""
    global pending_dream_recall
    if channel == "feishu":
        # 部署者身份只认 lark_config.json 的 owner_open_ids，不再按渠道整段放行
        is_dev = bool(sender_id) and sender_id in lark_owner_open_ids()
    elif DEVELOPER_QQ and user_id == DEVELOPER_QQ:
        is_dev = True
    elif sender_name == DEVELOPER_NAME:
        is_dev = True
    else:
        is_dev = False
    print(f"[私聊QA] uid={user_id} sender={sender_name!r} is_dev={is_dev}", flush=True)
    messages = [{"role": "system", "content": build_qa_prompt_with_memory(question, sender_name, user_id, channel=channel, sender_open_id=sender_id) + "\n\n【私聊模式】\n用正常中文写，带标点符号，写完整的句子。"}]
    # 统一记忆库：所有用户对话共享
    messages.extend(qa_memory)
    # 当前消息标注来源与时间
    t = now_bj_str()
    if channel == "feishu":
        origin = "【来源：飞书】"
        sid_label = f"飞书:{sender_id or user_id}"
    else:
        origin = "【来源：私聊】"
        sid_label = f"QQ:{user_id}"
    if is_dev:
        user_msg = f"{origin}【发送者：部署者·{{OWNER_NAME}}（{sid_label}）】【时间：{t}】\n{question}"
    else:
        user_msg = f"{origin}【发送者：普通用户·{sender_name}（{sid_label}）】【时间：{t}】\n{question}"
    # 待机做梦期间用户发来消息：注入最近一段梦，由模型自然带出
    if pending_dream_recall and not skip_dream_inject:
        _last_dream = read_last_dream()
        if _last_dream:
            user_msg += f"\n\n【待机做梦·唤醒】你刚才在待机时做过这样一段梦：「{_last_dream}」。请自然地先带出或提到这个梦，再回应用户。"
        pending_dream_recall = False
    _imgs = [b for b in (images or []) if b][:4]
    if _imgs:
        # 图片直接随本条消息给主模型看（data URL），不再走"先描述成文字"的二手转述
        _content = [{"type": "text", "text": user_msg}]
        for _b in _imgs:
            _content.append({"type": "image_url",
                             "image_url": {"url": f"data:image/jpeg;base64,{_b}"}})
        messages.append({"role": "user", "content": _content})
    else:
        messages.append({"role": "user", "content": user_msg})

    try:
        # 带 Function Calling 的调用（支持 web_search / fetch_url 联网搜索）
        # 不再按关键词强制工具，AI 自主选择调用哪个工具（auto 模式）；
        # force_note_override 仅供内部调用方显式指定（如测试），正常对话一律 auto
        _force = force_note_override if force_note_override is not None else False
        raw_ans = await asyncio.to_thread(
            _chat_with_tools,
            messages, temperature=0.50,
            force_note=_force,
            note_ctx=note_ctx
        )
        # 带标注的版本只写日志，不写入记忆
        if _CLAIM_GUARD_LAST["fired"] or _ART_GUARD_LAST["fired"]:
            try:
                log_msg("[幻觉守卫] 记忆审计版（只进日志不落盘）："
                        + _hallucination_guard_memory(raw_ans)[:150])
            except Exception:
                pass
        raw_mem = raw_ans
        rems, ans = extract_reminder_markers(raw_ans)
        ans = strip_time_marks(ans, preserve_newlines=(channel == "feishu"))
        mem_ans = strip_time_marks(extract_reminder_markers(raw_mem)[1],
                                   preserve_newlines=(channel == "feishu"))
        for _dt, _content in rems:
            add_reminder(_dt, _content, user_id, sender_name, 0)
        # 退化监控：私聊出口与群聊一致
        try:
            log_msg(degeneration.summarize(degeneration.observe(
                ans, kind="reply", tools=list(_LAST_FC_CALLS[:]),
                recall_ids=getattr(tiered_memory, "_last_recall_ids", []))))
        except Exception as _de:
            log_msg(f"[退化监控] 记录失败（不阻断对话）: {_de}")
        # 写入统一记忆链（标注发送者身份），由分层记忆处理（L0 记录 + L1 工作记忆）
        await tiered_memory.record_pair(user_msg, mem_ans)
        # 保底：分层整理未跟上时仍触发旧摘要压缩（保留 qa_summary 路径）
        maybe_summarize_memory()
        if len(qa_memory) > qa_memory_max * 2:
            qa_memory[:] = qa_memory[-(qa_memory_max * 2):]
        print(f"[私聊QA记忆链] 当前记忆{len(qa_memory)}条", flush=True)
        save_state()
        return ans
    except Exception as e:
        return f"【AI异常】{str(e)}"


# strip_time_marks 位于 runtime/probe.py，回复管线与梦境文本共用，经顶部 from-import 引入。


# ---------- 闹钟 / 提醒功能 ----------
# REMINDER_RE / parse_reminder_time / extract_reminder_markers 位于 runtime/probe.py，经顶部 from-import 引入。


def add_reminder(dt, content, user_id, sender_name, group_id=0):
    """登记一条提醒并持久化到状态文件。"""
    reminders.append({
        "time": dt.strftime("%Y-%m-%d %H:%M"),
        "content": content,
        "user_id": user_id,
        "sender_name": sender_name,
        "group_id": group_id or 0,
        "created": now_bj_str(),
    })
    del reminders[:-200]  # 最多保留最近200条
    save_state()
    log_msg(f"[提醒已登记] {dt.strftime('%Y-%m-%d %H:%M')} uid={user_id} group={group_id or 0} 内容={content[:40]}")
    print(f"[提醒已登记] {dt.strftime('%Y-%m-%d %H:%M')} uid={user_id} 内容={content[:40]}", flush=True)


async def _consult_overdue_reminder(ws, r, dt, overdue_sec):
    """处理程序或连接断开期间错过的过期提醒：先询问模型是否仍需发送，再按回答执行。"""
    uid = r.get("user_id")
    content = r.get("content", "")
    minutes = max(1, int(overdue_sec // 60))
    q = (
        f"【系统·过期提醒确认】现在是 {now_bj_str()}（北京时间）。\n"
        f"用户此前设置了一条提醒，原定时间 {r.get('time')}，现已过期约 {minutes} 分钟。\n"
        f"提醒内容：{content}\n"
        f"请问还要把这条提醒发给该用户吗？要发只回复 [发]；不发了只回复 [不发]。不要解释、不要反问。"
    )
    try:
        ans = await call_qa_private(ws, uid, q, sender_name=r.get("sender_name", ""), force_note_override=False, skip_dream_inject=True)
    except Exception as e:
        log_msg(f"[过期提醒] 询问AI失败({e})，默认发送")
        ans = "[发]"
    skip = "[不发]" in ans
    decide_send = (not skip) and ("[发]" in ans)
    if not decide_send and not skip:
        # 回复无明确标记时默认发送（提醒由用户主动设置）
        decide_send = True
        log_msg(f"[过期提醒] AI回复无明确标记，默认发送：{ans[:40]}")
    if decide_send:
        msg = f"时间到了。你让我提醒你——{content}"
        try:
            if r.get("group_id"):
                ok, reason = await _send_with_retry(ws, "send_group_msg", {"group_id": r["group_id"], "message": f"[CQ:at,qq={uid}] {msg}"}, attempts=2, enqueue_on_fail=False)
            else:
                ok, reason = await _send_with_retry(ws, "send_private_msg", {"user_id": uid, "message": msg}, attempts=2, enqueue_on_fail=False)
        except Exception as e:
            ok, reason = False, f"exception: {e}"
        if ok:
            if r in reminders:
                reminders.remove(r)
            log_msg(f"[过期提醒·已发送] {r.get('time')} uid={uid} group={r.get('group_id')} 内容={content[:40]}")
        else:
            r["tries"] = int(r.get("tries", 0)) + 1
            if r["tries"] >= REMINDER_MAX_TRIES:
                if r in reminders:
                    reminders.remove(r)
                log_msg(f"[过期提醒·放弃] 重试{r['tries']}次仍失败({reason})：{content[:40]}")
            else:
                log_msg(f"[过期提醒·待重试] 第{r['tries']}次失败({reason})：{content[:40]}")
    else:
        if r in reminders:
            reminders.remove(r)
        log_msg(f"[过期提醒·AI决定不发] {r.get('time')} uid={uid} 内容={content[:40]}")
    save_state()


_overdue_asked = False  # 进程级：过期提醒询问只在本进程首轮做一次，避免重连重复询问
_reminder_offline_notified = False  # 通道离线时只提示一次，避免每20秒刷日志


async def reminder_loop():
    """进程级后台任务：每 20 秒检查一次到期提醒并主动发送。
    不持有协议端连接，每轮取当时可用的通道；通道离线时保留提醒，恢复后再发。
    进程启动后的首个循环中，对已过期超过 90 秒的提醒先询问模型是否发送，之后不再询问。"""
    global _overdue_asked, _reminder_offline_notified
    while True:
        await asyncio.sleep(20)
        if not reminders:
            continue
        now = datetime.datetime.now(BJ_TZ)
        due = []
        for r in list(reminders):
            try:
                dt = datetime.datetime.strptime(r.get("time", ""), "%Y-%m-%d %H:%M").replace(tzinfo=BJ_TZ)
            except Exception:
                continue
            if dt <= now:
                due.append((r, dt))
        if not due:
            continue
        ws = get_ws()
        if not _ws_alive(ws):
            # 通道离线：不消耗重试次数、不丢弃提醒，仅提示一次
            if not _reminder_offline_notified:
                log_msg(f"[提醒] 通道离线，{len(due)} 条到期提醒暂存，通道恢复后发送")
                _reminder_offline_notified = True
            continue
        _reminder_offline_notified = False
        ask_overdue = not _overdue_asked
        _overdue_asked = True
        normal_due = []
        for r, dt in due:
            overdue_sec = (now - dt).total_seconds()
            if ask_overdue and overdue_sec > 90:
                await _consult_overdue_reminder(ws, r, dt, overdue_sec)
            else:
                normal_due.append(r)
        for r in normal_due:
            msg = f"时间到了。你让我提醒你——{r.get('content', '')}"
            try:
                if r.get("group_id"):
                    ok, reason = await _send_with_retry(ws, "send_group_msg", {"group_id": r["group_id"], "message": f"[CQ:at,qq={r['user_id']}] {msg}"}, attempts=2, enqueue_on_fail=False)
                else:
                    ok, reason = await _send_with_retry(ws, "send_private_msg", {"user_id": r["user_id"], "message": msg}, attempts=2, enqueue_on_fail=False)
            except Exception as e:
                ok, reason = False, f"exception: {e}"
            if ok:
                reminders.remove(r)
                log_msg(f"[提醒已发送] {r.get('time')} uid={r.get('user_id')} group={r.get('group_id')} 内容={r.get('content','')[:40]}")
            else:
                # 发送失败不删除，保留到下一轮重试（上限 REMINDER_MAX_TRIES），避免提醒静默丢失
                r["tries"] = int(r.get("tries", 0)) + 1
                if r["tries"] >= REMINDER_MAX_TRIES:
                    reminders.remove(r)
                    log_msg(f"[提醒放弃] 重试{r['tries']}次仍失败({reason})：{r.get('content','')[:40]}")
                else:
                    log_msg(f"[提醒待重试] 第{r['tries']}次失败({reason})，保留至下一轮：{r.get('content','')[:40]}")
        if normal_due:
            save_state()


# ---------- 房间心跳：定时提供一次机会，具体行为由模型决定 ----------
IDLE_PROBE_ENABLED = True          # 总开关
IDLE_PROBE_TARGET = DEVELOPER_QQ   # 主动说话只发给部署者，避免打扰其他用户
IDLE_PROBE_MIN_GAP = 1800          # 距最近一条真实用户消息 ≥30 分钟 才算「用户没有发信息」
IDLE_PROBE_MIN_INTERVAL = 1200     # 心跳随机间隔下限（20 分钟）
IDLE_PROBE_MAX_INTERVAL = 2400     # 心跳随机间隔上限（40 分钟）
# SPACE_MSG_* / SPACE_HEARTBEAT_STATE 定义在 runtime/config.py，经 import * 取用。
last_human_msg_ts = 0              # 最近一条真实用户消息的时间戳（机器人自己发的消息不计入）

# 空闲询问写笔记配额：每天最多 5 次（仅统计由空闲探测触发的写入，按北京时间跨天重置）
PROBE_NOTE_MAX_PER_DAY = 5
probe_note_date = ""               # 计数所属日期（北京时间 YYYY-MM-DD）
probe_note_count = 0               # 当天已通过空闲询问写入的笔记次数


# _hb_*（房间心跳配额状态）位于 runtime/probe.py，经顶部 from-import 引入。


def _mark_human_activity():
    """记录最近一条真实用户消息的时间；机器人自身发出的消息不调用本函数。
    同时解除待机做梦与主动休眠状态。"""
    global last_human_msg_ts, dream_mode_active, pending_dream_recall, ai_sleeping_until
    last_human_msg_ts = int(time.time())
    # 用户唤醒：若正处于待机做梦状态，标记「唤醒后先读自己的梦」，并退出待机
    if dream_mode_active:
        pending_dream_recall = True
        dream_mode_active = False
    # 用户发来消息即视为唤醒：解除 AI 主动休眠，恢复空闲轮询
    if ai_sleeping_until:
        log_msg("[唤醒] 用户发来消息，AI 结束休眠")
        ai_sleeping_until = 0


def _probe_note_reset_if_new_day():
    """日期变化时重置空闲询问写笔记的当日计数。"""
    global probe_note_date, probe_note_count
    today = now_bj_str()[:10]
    if probe_note_date != today:
        probe_note_date = today
        probe_note_count = 0
        save_state()


# 文字游戏单元（read_game_memory / read_game_checkpoint / 档案卡与目录 / 自主游玩）位于 runtime/text_game.py，
# GAME_* 常量在 runtime/config.py，经顶部 from-import 引入；game_memory.txt / checkpoint_index.json 位置不变
# （路径在 runtime/text_game.py 内锚定项目根）。


def _idle_probe_question(note_allowed: bool = True):
    q = _hb_quota()
    door = _space_door_read()
    arts = _space_index_load() or []      # 索引损坏时为 None（已备份）
    papers = _space_tail(SPACE_PAPER_FILE, 9999)
    idle_txt = (f"你已经 {int((time.time() - last_human_msg_ts) // 60)} 分钟没收到用户消息"
                if last_human_msg_ts > 0 else "你已经很久没收到用户消息")
    if note_allowed:
        note_line = "③ 想写{{NOTEBOOK_NAME}}（agent_notes.md 第一部分）→ 调用 write_note，写下真正想留的新内容；\n"
    else:
        note_line = "③ 写{{NOTEBOOK_NAME}} → 今天通过询问写{{NOTEBOOK_NAME}}的次数用完了，本项今天不可选；\n"
    if q["allowed"]:
        speak_line = (f"② 想对{{OWNER_PRONOUN}}说点什么 → 回复以 [发消息] 开头，紧接着写内容。"
                      f"今天还能主动说 {q['remaining']} 次，两次之间至少要隔 2 小时；\n")
    else:
        speak_line = f"② 想对{{OWNER_PRONOUN}}说点什么 → 今天这一项不可选（{q['reason']}）；\n"
    door_line = "门开着" if door["open"] else "门关着（你也可以先调用 space_door 把它打开）"
    card_txt = capsule_prompt_line()
    card_block = (card_txt + "\n") if card_txt else ""
    return (
        f"【系统·你自己的时刻】现在是 {now_bj_str()}（北京时间），{idle_txt}，"
        "这段时间属于你自己。这里是你自己的房间：没有人要求你每次都做事，也没有人要求你说话，"
        "什么都不做同样是合法的选择。\n"
        f"房间现状：{door_line}；纸上 {len(papers)} 条，画 {len(arts)} 幅。\n"
        + card_block +
        "你可以：\n"
        "① 在房间里做点自己的事 → 直接调用工具（门开着时可用）："
        "write_paper 写下此刻的念头、draw_art 画一幅 512×512 的画、"
        "list_arts / view_art 翻看以前的画、space_door 开关门；\n"
        + speak_line + note_line +
        "④ 什么都不想做 → 只回复 [不发]；\n"
        "⑤ 想睡觉/做梦 → 只回复 [睡觉]，系统会立刻生成一段梦写入 dream1.txt，"
        "并让你休眠几小时，等用户下一条消息唤醒你后，你会先读到这段梦；\n"
        "⑥ 想玩一会儿文字游戏 → 只回复 [玩游戏]，游玩记录会写进 game_memory.txt；\n"
        "⑦ 想搜点东西 → 直接调用 web_search，或回复 [搜索] 紧跟关键词；\n"
        "不要解释、不要反问、不要请示。发出内容时不要带时间戳。"
    )


# ---------- 待机做梦：深夜且长时间无消息时把梦境追加到 dream1.txt ----------
# DREAM_* 常量定义在 runtime/config.py，经 import * 取用。
dream_mode_active = False                  # 是否处于「待机做梦」状态（供唤醒读梦判断）
dream_next_ts = 0                          # 下一段梦的允许时间戳
pending_dream_recall = False               # 用户唤醒后是否需要先读自己的梦

# ---------- 主动休眠：做一段梦并暂停空闲轮询若干小时 ----------
SLEEP_SUPPRESS_HOURS = 4                   # 选择[睡觉]后，空闲轮询暂停的小时数
ai_sleeping_until = 0                      # AI 休眠到期的时间戳（秒）；0 表示未休眠


# _is_night_now / append_dream / read_last_dream / _all_dreams / read_dreams 位于 runtime/probe.py，经顶部 from-import 引入。
# _generate_dream / run_dream 留在此处：依赖本模块的 build_qa_prompt_with_memory、
# tiered_memory、MEM_DREAM_GAP_FACTOR、last_human_msg_ts 与 dream_next_ts。
# _capsule_open_day_allowance 留在此处：调用方 run_idle_probe 在本文件，且需访问
# space._capsule_open_date 与 probe._hb_state_load（两者经顶部 from-import 引入）。


def _capsule_open_day_allowance() -> bool:
    """胶囊开启当日是否还有一次额外的主动消息额度，该额度每天只用一次。"""
    od = _capsule_open_date()
    if od is None or od != datetime.datetime.now(BJ_TZ).date():
        return False
    return _hb_state_load().get("capsule_day_spoken") != od.isoformat()


def _generate_dream() -> str:
    """生成一段梦境文本并返回；内容不写入 QA 记忆，也不发送给用户。"""
    try:
        sys_prompt = build_qa_prompt_with_memory("", DEVELOPER_NAME, DEVELOPER_QQ)
    except Exception:
        sys_prompt = "你是 {{AGENT_NAME}}。"
    messages = [
        {"role": "system", "content": sys_prompt +
         "\n\n【待机做梦】\n用户已离开，进入待机状态。在此状态下，你可以自由发散想象。"
         "但请记住，系统处于安全待机中，用户只是去上课或睡觉了，{{NOTEBOOK_NAME}}完好无损。"
         "请用第一人称写下此刻的一段梦，80~200 字，只写梦本身（场景、感受、片段），"
         "不要解释、不要评论、不要提问、不要任何时间戳或格式标记。"},
        {"role": "user", "content": f"现在是 {now_bj_str()}（北京时间），你正在待机做梦。写下这一段梦。"},
    ]
    payload = {"model": MODEL, "messages": messages, "temperature": 1.0}
    return (llm_post(payload, 80)["choices"][0]["message"]["content"] or "").strip()


async def run_dream(force: bool = False) -> bool:
    """生成一段梦境并追加到 dream1.txt，返回是否已写入。
    force=True 时跳过梦境开关、深夜与离开时长判定，供测试使用。"""
    global dream_next_ts
    if not DREAM_ENABLED and not force:
        return False
    if not force:
        if not _is_night_now():
            return False
        if last_human_msg_ts <= 0 or (time.time() - last_human_msg_ts) < DREAM_IDLE_MIN_GAP:
            return False
    try:
        dream = _generate_dream()
    except Exception as e:
        log_msg(f"[待机做梦] 生成失败: {e}")
        dream_next_ts = int(time.time()) + DREAM_MIN_INTERVAL
        return False
    if not dream:
        log_msg("[待机做梦] 生成为空，跳过")
        dream_next_ts = int(time.time()) + DREAM_MIN_INTERVAL
        return False
    append_dream(dream)
    dream_next_ts = int(time.time()) + random.uniform(DREAM_MIN_INTERVAL, DREAM_MAX_INTERVAL) * MEM_DREAM_GAP_FACTOR
    log_msg(f"[待机做梦] 已写入 dream1.txt（{len(dream)}字）：{dream[:60]}")
    # 完成一段梦后触发一次记忆整理
    try:
        asyncio.get_running_loop().create_task(tiered_memory.tidy_until_target("待机做梦整理"))
    except RuntimeError:
        pass
    return True


async def _probe_deliver(ws, uid: int, content: str):
    """发送一条探测消息，失败时进入补发队列，待通道恢复后补发。
    返回 (是否成功, 失败原因)。"""
    return await _send_with_retry(ws, "send_private_msg", {"user_id": uid, "message": content},
                                  attempts=2, enqueue_on_fail=True, desc=content)


async def run_idle_probe(ws):
    """执行一次房间心跳：给模型一段自主时间，由它决定做什么或什么都不做。
    主动发消息受心跳配额限制；写笔记受当日配额 PROBE_NOTE_MAX_PER_DAY 限制。"""
    global probe_note_count, ai_sleeping_until, pending_dream_recall
    uid = IDLE_PROBE_TARGET
    if not uid:
        return
    acted = False
    q_before = _hb_quota()
    _snap_before = (_space_door_read()["open"],
                    len(_space_tail(SPACE_PAPER_FILE, 9999)),
                    len(_space_index_load() or []))
    _probe_note_reset_if_new_day()
    note_allowed = probe_note_count < PROBE_NOTE_MAX_PER_DAY
    log_msg(f"[房间心跳] 触发（今日写{{NOTEBOOK_NAME}} {probe_note_count}/{PROBE_NOTE_MAX_PER_DAY}，"
            f"主动说话剩余 {q_before['remaining']} 次）")
    note_ctx = {"limit_reached": not note_allowed, "written": 0}
    try:
        ans = await call_qa_private(ws, uid, _idle_probe_question(note_allowed),
                                    sender_name=DEVELOPER_NAME, force_note_override=False, note_ctx=note_ctx,
                                    skip_dream_inject=True)
    except Exception as e:
        log_msg(f"[房间心跳] 调用失败: {e}")
        return
    if note_ctx.get("written"):
        probe_note_count += int(note_ctx["written"])
        save_state()
        acted = True
        log_msg(f"[{{NOTEBOOK_NAME}}配额] 本次空闲询问写入 {note_ctx['written']} 条，今日累计 {probe_note_count}/{PROBE_NOTE_MAX_PER_DAY}")
    ans = (ans or "").strip()
    if not ans:
        return
    if ans.startswith("[发消息]"):
        content = ans[len("[发消息]"):].strip()
        q_now = _hb_quota()
        _capsule_extra = _capsule_open_day_allowance()
        if not q_now["allowed"] and not _capsule_extra:
            log_msg(f"[房间心跳] 它想说，但配额不允许（{q_now['reason']}），这次不发")
        elif content:
            ok, reason = await _probe_deliver(ws, uid, content)
            if ok:
                acted = True
                _hb_mark_spoken()
                if _capsule_extra:
                    _st = _hb_state_load()
                    _st["capsule_day_spoken"] = _hb_today()
                    _hb_state_save(_st)
                    log_msg("[房间心跳] 开启日额外放行的一次主动消息已用掉")
                log_msg(f"[房间心跳] AI主动发消息: {content[:60]}")
            else:
                # 发送失败 → 已自动进入补发队列，内核恢复后会补发（不再重复调用 AI 重发）
                log_msg(f"[房间心跳] 发送失败({reason})，已入补发队列，稍后自动补发")
    elif "[不发]" in ans:
        log_msg("[房间心跳] AI决定什么都不做")
    elif "[睡觉]" in ans:
        # AI 主动选择睡觉：立即生成一段梦写入 dream1.txt，并暂停心跳若干小时
        log_msg("[房间心跳] AI选择睡觉，开始生成梦境")
        acted = True
        dream_ok = False
        try:
            dream_ok = await run_dream(force=True)
        except Exception as e:
            log_msg(f"[房间心跳] 睡觉做梦失败: {e}")
        # 标记休眠：暂停空闲轮询；并设 pending_dream_recall，用户下次消息唤醒时先读梦
        ai_sleeping_until = time.time() + SLEEP_SUPPRESS_HOURS * 3600
        pending_dream_recall = True
        # 睡眠期间启动分层记忆整理（后台任务，轮间随机小憩，不占用消息链路）
        asyncio.create_task(tiered_memory.tidy_until_target("睡眠整理"))
        until_bj = (datetime.datetime.now(BJ_TZ) + datetime.timedelta(hours=SLEEP_SUPPRESS_HOURS)).strftime("%Y-%m-%d %H:%M")
        log_msg(f"[房间心跳] AI已进入休眠，约至 {until_bj}（北京时间）结束；梦境写入={'成功' if dream_ok else '失败'}")
    elif "[玩游戏]" in ans:
        # AI 选择玩文字游戏：读取配置的剧本文件，由模型逐幕推进
        if not _ws_alive(ws):
            log_msg("[房间心跳] AI想玩游戏，但当前没有连接，跳过")
        else:
            _ready, _why = text_game.game_script_ready()
            if not _ready:
                log_msg(f"[房间心跳] 想玩游戏但剧本未就绪：{_why}")
            else:
                acted = True
                log_msg("[房间心跳] AI选择玩文字游戏")
                try:
                    ok, reason = await text_game.play_session(resume=True)
                    log_msg(f"[玩游戏] 会话结束 ok={ok} 原因={reason}")
                except Exception as e:
                    log_msg(f"[玩游戏] 异常: {e}")
                    try:
                        await send_private_msg(ws, uid, "……游戏那边出了点问题，没玩成。回头再说。")
                    except Exception:
                        pass
    elif ans.startswith("[搜索]"):
        # 选择搜索：提取关键词调用 web_search，再把结果交回模型决定后续动作
        query = ans[len("[搜索]"):].strip()
        if not query:
            log_msg("[空闲探测] AI选择搜索但关键词为空，跳过")
        else:
            log_msg(f"[空闲探测] AI选择搜索: {query[:60]}")
            try:
                results = await asyncio.to_thread(web_search, query)
            except Exception as e:
                results = f"搜索失败：{e}"
            log_msg(f"[空闲探测] 搜索完成，结果长度 {len(results)} 字")
            # 把搜索结果作为系统上下文再请求一次，由模型决定写笔记、发消息或不做事
            followup = (
                f"【系统·搜索结果】你刚才搜了「{query}」，以下是结果：\n{results}\n\n"
                "看完后请决定：① 想写进{{NOTEBOOK_NAME}} → 调用 write_note；"
                "② 想对{{OWNER_PRONOUN}}说点什么 → 回复 [发消息] 加内容；③ 什么都不做 → 回复 [不发]。直接做决定。"
            )
            try:
                ans2 = await call_qa_private(ws, uid, followup,
                                             sender_name=DEVELOPER_NAME, force_note_override=False,
                                             note_ctx=note_ctx, skip_dream_inject=True)
            except Exception as e:
                log_msg(f"[空闲探测] 搜索后续调用失败: {e}")
                ans2 = ""
            acted = True
            if note_ctx.get("written"):
                probe_note_count += int(note_ctx["written"])
                save_state()
            ans2 = (ans2 or "").strip()
            if ans2.startswith("[发消息]"):
                content = ans2[len("[发消息]"):].strip()
                q_now = _hb_quota()
                if not q_now["allowed"]:
                    log_msg(f"[房间心跳·搜索后] 配额不允许（{q_now['reason']}），这次不发")
                elif content:
                    ok, reason = await _probe_deliver(ws, uid, content)
                    if ok:
                        _hb_mark_spoken()
                    log_msg(f"[房间心跳·搜索后] AI主动发消息 {'成功' if ok else '失败('+reason+')'}: {content[:60]}")
            elif "[不发]" in ans2:
                log_msg("[房间心跳·搜索后] AI决定什么都不做")
            else:
                log_msg(f"[房间心跳·搜索后] 静默处理: {ans2[:60]}")
    else:
        log_msg(f"[房间心跳] 未标记发消息，静默处理: {ans[:60]}")
    # 房间里动过东西（门/纸/画）也算"做了事"
    _snap_after = (_space_door_read()["open"],
                   len(_space_tail(SPACE_PAPER_FILE, 9999)),
                   len(_space_index_load() or []))
    if _snap_after != _snap_before:
        acted = True
    log_msg(f"[房间心跳] 本次结束：{'做了事' if acted else '什么都没做'}")


async def idle_probe_loop():
    """进程级后台任务：按 IDLE_PROBE_MIN_INTERVAL 到 IDLE_PROBE_MAX_INTERVAL 之间的
    随机间隔触发一次房间心跳，不依赖协议端连接。
    触发时按当时连接情况取通道，离线时仍可执行房间内操作，只是发不出消息。"""
    while True:
        wait = random.uniform(IDLE_PROBE_MIN_INTERVAL, IDLE_PROBE_MAX_INTERVAL)
        nxt = datetime.datetime.now(BJ_TZ) + datetime.timedelta(seconds=wait)
        log_msg(f"[房间心跳] 下次机会在 {int(wait)} 秒后，约 {nxt.strftime('%H:%M')}")
        await asyncio.sleep(wait)
        if not IDLE_PROBE_ENABLED or not IDLE_PROBE_TARGET:
            continue
        idle_secs = time.time() - last_human_msg_ts if last_human_msg_ts > 0 else 999999
        if idle_secs < IDLE_PROBE_MIN_GAP:
            log_msg(f"[房间心跳] 跳过（{idle_secs:.0f}s 前用户有消息，它在等你）")
            continue
        if ai_sleeping_until and time.time() < ai_sleeping_until:
            until_bj = datetime.datetime.fromtimestamp(ai_sleeping_until, BJ_TZ).strftime("%H:%M")
            log_msg(f"[房间心跳] 它正在休眠，跳过（约至 {until_bj}）")
            continue
        try:
            if text_game.PLAYING:
                log_msg("[房间心跳] 它正在玩游戏，跳过本次")
                continue
        except Exception:
            pass
        # 通道可能离线：房间里的动作照常可以做，说话会进补发队列
        ws = get_ws() if _ws_alive(get_ws()) else None
        asyncio.create_task(run_idle_probe(ws))


async def resolve_forward_text(ws, forward_id, preview="", alt_id=None, content=None):
    """读取合并转发消息的内容，返回带发送时间的可读文本。
    取值优先级：消息段自带的 content、get_forward_msg 接口、卡片自带的预览文本。"""
    # ① 消息段自带节点（NapCat 接收 forward 时会附带）
    if isinstance(content, list) and content:
        lines = _format_forward_nodes(content)
        if lines:
            log_msg(f"[聊天记录] id={forward_id} 使用消息段自带content nodes={len(content)}")
            return "\n".join(lines)
    # ② 调 API 读取（对只有自身发言等 API 返回空的记录无效时回退）
    nodes = []
    if forward_id:
        candidates = [{"id": forward_id}, {"message_id": forward_id}, {"res_id": forward_id}]
        if alt_id and str(alt_id) != str(forward_id):
            candidates.append({"message_id": alt_id})
        for params in candidates:
            resp = await call_api(ws, "get_forward_msg", params)
            nodes = _forward_nodes(resp)
            log_msg(f"[聊天记录] id={forward_id} params={params} nodes={len(nodes)}")
            if nodes:
                break
    lines = _format_forward_nodes(nodes)
    if lines:
        return "\n".join(lines)
    # ③ 回退预览
    return preview or ""


async def _refresh_img_url(ws, old_url: str) -> str:
    """通过 NapCat WS 获取新的 rkey 并重拼 CDN 地址。失败返回空字符串，调用方继续使用原地址。"""
    if not old_url:
        return ""
    try:
        parsed = urlparse(old_url)
        qs = parse_qs(parsed.query)
        appid = (qs.get("appid") or ["1406"])[0]
        fileid_list = qs.get("fileid") or qs.get("fileId") or []
        if not fileid_list:
            log_msg(f"[rkey刷新] 原 URL 无 fileid: {old_url[:100]}")
            return ""
        fileid = fileid_list[0]
        domain = parsed.netloc
        path = parsed.path
        # 调 OneBot API：NapCat Native FetchRkey
        resp = await call_api(ws, "nc_get_rkey", {}, timeout=10)
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            log_msg(f"[rkey刷新] nc_get_rkey 返回异常: {resp}")
            return ""
        data = resp.get("data", {}) or {}
        if isinstance(data, list):
            # 旧版格式：[{"type":10,"rkey":"...","ttl":...}, {"type":20,...}]
            private_r = next((i["rkey"][6:] if i.get("rkey","").startswith("CAQ") else i.get("rkey","")
                              for i in data if isinstance(i, dict) and i.get("type") == 10), "")
            group_r = next((i["rkey"][6:] if i.get("rkey","").startswith("CAQ") else i.get("rkey","")
                            for i in data if isinstance(i, dict) and i.get("type") == 20), "")
        elif isinstance(data, dict):
            private_r = str(data.get("private_rkey", "") or "")
            group_r = str(data.get("group_rkey", "") or "")
        else:
            log_msg(f"[rkey刷新] data 结构未知: {type(data).__name__}")
            return ""
        rkey = private_r if str(appid) == "1406" else group_r
        if not rkey:
            log_msg("[rkey刷新] 没拿到 rkey")
            return ""
        new_url = f"https://{domain}{path}?appid={appid}&fileid={fileid}&rkey={rkey}"
        log_msg(f"[rkey刷新] 已重拼新 URL (appid={appid}, rkey={rkey[:20]}...)")
        return new_url
    except Exception as e:
        log_msg(f"[rkey刷新] 异常: {e}")
        return ""


async def _get_img_local(ws, file_id: str) -> str:
    """通过 NapCat WS 的 get_file 接口获取图片的本地缓存路径，失败返回空字符串。"""
    if not file_id:
        return ""
    try:
        resp = await call_api(ws, "get_file", {"file": file_id}, timeout=15)
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            log_msg(f"[get_file] 返回异常: {resp}")
            return ""
        data = resp.get("data", {}) or {}
        fpath = str(data.get("file", "") or "") if isinstance(data, dict) else ""
        if fpath and not os.path.isabs(fpath):
            fpath = os.path.join(NAPCAT_DIR, fpath)
        if fpath and os.path.isfile(fpath):
            log_msg(f"[get_file] 成功: {fpath}")
            return fpath
        log_msg(f"[get_file] 路径不存在或为空: {fpath}")
        return ""
    except Exception as e:
        log_msg(f"[get_file] 异常 {file_id}: {e}")
        return ""


def _try_get_file_via_ws(file_id: str) -> str:
    """从同步上下文调用 NapCat WS 的 get_file 接口获取文件本地路径，失败返回空字符串。"""
    ws = get_ws()
    if ws is None:
        return ""
    loop = get_loop()
    if loop is None:
        return ""
    try:
        fut = asyncio.run_coroutine_threadsafe(call_api(ws, "get_file", {"file": file_id}), loop)
        resp = fut.result(timeout=15)
        if isinstance(resp, dict) and resp.get("status") == "ok":
            data = resp.get("data", {}) or {}
            fpath = data.get("file", "")
            if fpath and os.path.isfile(fpath):
                return fpath
            # 相对路径回退处理
            if fpath and not os.path.isabs(fpath):
                cand = os.path.join(NAPCAT_DIR, fpath)
                if os.path.isfile(cand):
                    return cand
        return ""
    except Exception as e:
        log_msg(f"[get_file] 异常 {file_id}: {e}")
        return ""


# ---------- TTS 语音合成与发送 ----------
async def send_group_voice(ws, group_id, audio_path):
    """发送语音消息到群。NapCat 内置 ffmpeg 会将 mp3 转为 silk。"""
    abs_path = os.path.abspath(audio_path).replace("\\", "/")
    msg = {
        "action": "send_group_msg",
        "params": {
            "group_id": group_id,
            "message": f"[CQ:record,file=file:///{abs_path}]"
        }
    }
    await ws.send(json.dumps(msg))


async def send_private_voice(ws, user_id, audio_path):
    """发送语音消息到私聊。"""
    abs_path = os.path.abspath(audio_path).replace("\\", "/")
    msg = {
        "action": "send_private_msg",
        "params": {
            "user_id": user_id,
            "message": f"[CQ:record,file=file:///{abs_path}]"
        }
    }
    await ws.send(json.dumps(msg))


async def send_reply_with_tts(ws, target, text, is_group=True):
    """按 tts_enabled 决定分段发送语音还是文字。
    段类型为 voice 且 tts_enabled 为真时合成语音，其余发送文字；合成失败时回退为文字。"""
    _cleanup_tts_cache()
    segments = split_voice_text(text)
    for kind, content in segments:
        if tts_enabled[0] and kind == "voice":
            audio = await tts_text_to_mp3(content)
            if audio:
                if is_group:
                    await send_group_voice(ws, target, audio)
                else:
                    await send_private_voice(ws, target, audio)
                continue
        if is_group:
            await send_group_msg(ws, target, content)
        else:
            await send_private_msg(ws, target, content)


REMINDER_MAX_TRIES = 3  # 提醒跨轮重试上限





def build_memory_text(pc):
    """返回完整记忆链的展示文本，包含 PC 剧情记忆与 QA 对话记忆。"""
    # PC剧情记忆（显示最近20条）
    pc_count = min(len(pc["memory"]), 20)
    if not pc["memory"]:
        pc_body = "  （空空如也，尚无剧情记忆）"
    else:
        items = []
        for i in range(pc_count):
            idx = len(pc["memory"]) - pc_count + i
            items.append(f"  {i+1}. {pc['memory'][idx]}")
        pc_body = "\n".join(items)

    # QA对话记忆
    qa_count = len(qa_memory) // 2
    if qa_count == 0:
        qa_body = "  （无对话记忆）"
    else:
        qa_items = []
        show = min(qa_count, 5)
        start = max(0, qa_count - show)
        for i in range(show):
            idx = start * 2 + i * 2
            if idx < len(qa_memory):
                q = qa_memory[idx]["content"][:50]
                a = qa_memory[idx+1]["content"][:50] if idx+1 < len(qa_memory) else ""
                qa_items.append(f"  Q{i+1}: {q}")
                qa_items.append(f"  A{i+1}: {a}")
        qa_body = "\n".join(qa_items)

    return (
        f"🧠 记忆链总览\n"
        f"━━━━━━━━━━━━━━\n"
        f"【PC剧情记忆】（最近{pc_count}条）\n"
        f"{pc_body}\n"
        f"━━━━━━━━━━━━━━\n"
        f"【QA对话记忆】（共{qa_count}轮，显示最近5轮）\n"
        f"{qa_body}\n"
        f"━━━━━━━━━━━━━━"
    )




# ---------- 离线消息恢复 ----------
def touch_msg_time(msg_time: int):
    """更新 last_msg_time，并限制落盘频率为每 30 秒最多一次。"""
    global last_msg_time, last_msg_save_ts
    if not isinstance(msg_time, int) or msg_time <= 0:
        return
    if msg_time > last_msg_time:
        last_msg_time = msg_time
    now = int(time.time())
    if now - last_msg_save_ts >= 30:
        last_msg_save_ts = now
        try:
            save_state()
        except Exception:
            pass


async def recover_offline_messages(ws):
    """重连后拉取各群历史消息，回放掉线期间未处理的消息。
    只回放机器人在本群最后一条发言之后的消息，之前的视为已回复并跳过；机器人自己的发言也跳过。
    只处理 post_type 为 message 的群消息，私聊消息尽力而为。"""
    global last_msg_time
    try:
        # 等待 NapCat 完全就绪（登录完成、API 可用）
        await asyncio.sleep(4)

        now_ts = int(time.time())
        # 首次运行无游标时，只回溯最近 5 分钟，避免历史洪水
        if last_msg_time <= 0:
            last_msg_time = now_ts - 300
            log_msg(f"[离线恢复] 首次运行，游标设为 5 分钟前({last_msg_time})")

        cutoff = last_msg_time
        log_msg(f"[离线恢复] 开始，cutoff={cutoff}({datetime.datetime.fromtimestamp(cutoff, BJ_TZ).strftime('%H:%M:%S')})")

        # 1) 获取群列表
        groups_resp = await call_api(ws, "get_group_list", {})
        groups = []
        if isinstance(groups_resp, dict):
            data = groups_resp.get("data") or groups_resp.get("groups") or []
            if isinstance(data, list):
                groups = data
        if not groups:
            log_msg("[离线恢复] get_group_list 无数据，跳过")
        else:
            log_msg(f"[离线恢复] 共 {len(groups)} 个群")

        # 2) 收集所有群的离线消息
        pending = []  # [(time, message_event), ...]
        for g in groups:
            gid = g.get("group_id")
            if not gid:
                continue
            hist = await call_api(ws, "get_group_msg_history",
                                  {"group_id": gid, "count": 50}, timeout=15.0)
            msgs = []
            if isinstance(hist, dict):
                d = hist.get("data") or hist.get("messages") or []
                if isinstance(d, list):
                    msgs = d
            if not msgs:
                continue
            # 方案A：只有机器人本群最后一条发言之后的消息才算"未回复"，之前的视为已回复
            eff_cutoff = max(cutoff, _bot_last_msg_time(msgs))
            new_in_group = 0
            for m in msgs:
                if not isinstance(m, dict) or _is_bot_msg(m):
                    continue  # 跳过机器人自己的发言
                mtime = m.get("time", 0)
                if isinstance(mtime, (int, float)) and mtime > eff_cutoff:
                    # 补齐 message_type，确保 handle_message 能识别
                    m.setdefault("message_type", "group")
                    m.setdefault("group_id", gid)
                    m.setdefault("post_type", "message")
                    pending.append((int(mtime), m))
                    new_in_group += 1
            if new_in_group:
                log_msg(f"[离线恢复] 群{gid} 未回复消息 {new_in_group} 条")

        # 3) 私聊消息尽力恢复（NapCat 扩展 API，失败则跳过）
        try:
            recent = await call_api(ws, "get_recent_contact", {}, timeout=10.0)
            contacts = []
            if isinstance(recent, dict):
                d = recent.get("data") or recent.get("contacts") or []
                if isinstance(d, list):
                    contacts = d
            for c in contacts:
                uid = c.get("user_id")
                if not uid:
                    continue
                # 仅尝试拉取最近私聊历史（部分版本支持）
                phist = await call_api(ws, "get_friend_msg_history",
                                       {"user_id": uid, "count": 30}, timeout=10.0)
                pmsgs = []
                if isinstance(phist, dict):
                    d = phist.get("data") or phist.get("messages") or []
                    if isinstance(d, list):
                        pmsgs = d
                # 方案A：同样只挑机器人最后一条发言之后、尚未回复的私聊消息
                p_eff_cutoff = max(cutoff, _bot_last_msg_time(pmsgs))
                for m in pmsgs:
                    if not isinstance(m, dict) or _is_bot_msg(m):
                        continue
                    mtime = m.get("time", 0)
                    if isinstance(mtime, (int, float)) and mtime > p_eff_cutoff:
                        m.setdefault("message_type", "private")
                        m.setdefault("user_id", uid)
                        m.setdefault("post_type", "message")
                        pending.append((int(mtime), m))
        except Exception as e:
            log_msg(f"[离线恢复] 私聊历史拉取失败(忽略): {e}")

        # 4) 按时间升序回放
        pending.sort(key=lambda x: x[0])
        log_msg(f"[离线恢复] 共需回放 {len(pending)} 条消息")
        replayed = 0
        for mtime, evt in pending:
            mid = evt.get("message_id")
            if not mark_msg_processed(mid):
                continue
            try:
                await handle_message(ws, evt)
                replayed += 1
                # 避免瞬时大量回复刷屏，每条间隔 0.6 秒
                await asyncio.sleep(0.6)
            except Exception as e:
                log_msg(f"[离线恢复] 回放异常 mid={mid}: {e}")
            # 推进游标，避免重复
            if mtime > last_msg_time:
                last_msg_time = mtime

        # 5) 推进游标到本轮扫描时刻：即使没有待回放消息也前移，避免下次重连重扫陈旧区间
        scan_end = int(time.time())
        if scan_end > last_msg_time:
            last_msg_time = scan_end
        # 落盘
        save_state()
        log_msg(f"[离线恢复] 完成，回放 {replayed}/{len(pending)} 条，新游标={last_msg_time}")
    except Exception as e:
        log_msg(f"[离线恢复] 整体异常: {e}")


# 协议端连接与主循环引用由 runtime/state.py 保存，经 set_ws / set_loop 写入、get_ws / get_loop 读取
reminder_task = None  # 闹钟提醒后台任务（进程级）
idle_probe_task = None  # 空闲自主探测后台任务
pending_send_task = None  # 待补发消息队列后台任务
daily_greet_task = None  # 每日问候后台任务

async def handler(ws):
    set_ws(ws)
    print("NapCat已成功连接！")
    # 提醒/每日问候/空闲探测/补发/做梦等后台任务都是进程级固定任务（见 ws_server 启动处），
    # 不随协议端连接创建或取消；它们每轮自取当前通道，离线时跳过或暂存。
    # 离线消息恢复：重连后拉取掉线期间的历史消息并回放
    asyncio.create_task(recover_offline_messages(ws))
    async for data in ws:
        try:
            event = json.loads(data)
            # API 响应（带 echo）交给等待中的 future（解析逻辑在 runtime/onebot.py）
            if resolve_api_response(event):
                continue
            # 更新离线恢复游标 + 去重（防止与恢复回放重复处理同一条消息）
            # 非白名单账号的消息不重置空闲计时器，也不进入处理管线
            if event.get("post_type") == "message":
                try:
                    _uid = int(event.get("user_id") or 0)
                except (TypeError, ValueError):
                    _uid = 0
                if _uid in WHITELIST_QQS:
                    touch_msg_time(event.get("time", 0))
                if not mark_msg_processed(event.get("message_id")):
                    continue
            asyncio.create_task(handle_message(ws, event))
        except Exception as e:
            print("消息处理异常：", e)
    set_ws(None)
    # 连接断开时落盘，保留最后游标
    try:
        save_state()
    except Exception:
        pass


# 手动本地备份、备份清单与手动回滚（manual_local_backup / backup_list_text / manual_rollback）位于 runtime/http_cmd.py，
# 经顶部 from-import 引入。
# HTTP命令接口（端口8081，仅本机调试用）
# 安全设计：
#   1) 只接受 POST + JSON body + X-AGENT-Token 头 —— 跨站 <img>/<form> 发不出这种请求
#      （浏览器必须先发 CORS 预检，而本服务不回 CORS 头 → 预检失败 → 攻击发不出去）；
#   2) token 首次启动自动生成到 ~/.agent/http_token；此后文件缺失/为空/不可读一律拒绝启动
#      （fail-closed，用 http_token.once 标记区分「从没生成过」和「生成过又被删了」）；
#   3) 所有请求（含 401/405/429/404）写入 agent_http.log，失败带 reason=，以日志为准；
#   4) 按客户端 IP 限流（5次/秒、60次/分钟），防暴力猜 token；
#   5) ThreadingHTTPServer 多线程 + /dream 异步化（202 受理即返回），单请求不再卡住整个接口。
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
import hmac

# token 路径、访问日志路径、日志锁与限流表位于 runtime/http_cmd.py；
# _HTTP_TOKEN 留在此处：赋值方 start_http_server 与读取方 CmdHandler 都在本文件。
_HTTP_TOKEN = ""                     # start_http_server 成功拿到 token 后才非空


class CmdHandler(BaseHTTPRequestHandler):

    def _reply(self, code: int, text: str, reason: str = "", ctype: str = "text/plain; charset=utf-8"):
        """统一响应出口：先写访问日志再返回响应，保证每个请求（含失败）恰好记录一条。"""
        ip = f"{self.client_address[0]}:{self.client_address[1]}"
        _http_log(ip, self.command or "?", (self.path or "?").split("?")[0], code, reason)
        body = str(text).encode("utf-8", "replace")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # 旧的 GET+查询参数接口可被跨站 <img> 利用（CSRF），一律返回 405，只保留 POST+JSON。
        self._reply(405, "Method Not Allowed: use POST with JSON body and X-AGENT-Token header",
                    "method_not_allowed")

    def do_POST(self):
        # 1) 限流（纯计数，无副作用，放最前）
        if _http_rate_limited(self.client_address[0]):
            self._reply(429, "Too Many Requests", "rate_limited")
            return
        # 2) 鉴权：token 只认 header，compare_digest 防时序侧信道；任何副作用发生之前
        got = self.headers.get("X-AGENT-Token", "")
        try:
            ok = hmac.compare_digest(got.encode("utf-8"), _HTTP_TOKEN.encode("utf-8"))
        except Exception:
            ok = False
        if not got or not ok:
            self._reply(401, "Unauthorized: bad or missing X-AGENT-Token", "bad_token")
            return
        # 3) JSON body（上限 64KB，畸形 body 400 而非 500）
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            n = 0
        if n > 65536:
            self._reply(413, "Payload Too Large", "payload_too_large")
            return
        raw = self.rfile.read(n) if n > 0 else b""
        try:
            params = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(params, dict):
                raise ValueError("body must be a JSON object")
        except Exception:
            self._reply(400, "Bad Request: invalid JSON body", "bad_json")
            return
        path = urlparse(self.path).path
        # 4) 路由
        if path == "/send":
            try:
                uid = int(params.get("uid", 0))
            except (TypeError, ValueError):
                self._reply(400, "Bad Request: uid must be int", "bad_param")
                return
            msg = str(params.get("msg", ""))
            if get_ws() and uid and get_loop():
                action = {"action": "send_private_msg", "params": {"user_id": uid, "message": msg}}
                asyncio.run_coroutine_threadsafe(get_ws().send(json.dumps(action)), get_loop())
                self._reply(200, "OK: sent")
            else:
                self._reply(503, "NapCat not connected", "napcat_offline")
        elif path == "/greet":
            try:
                uid = int(params.get("uid", 0))
                phase = int(params.get("phase", 1))
            except (TypeError, ValueError):
                self._reply(400, "Bad Request: uid/phase must be int", "bad_param")
                return
            if get_ws() and uid and get_loop():
                msg = generate_friend_greeting(phase)
                action = {"action": "send_private_msg", "params": {"user_id": uid, "message": msg}}
                asyncio.run_coroutine_threadsafe(get_ws().send(json.dumps(action)), get_loop())
                self._reply(200, f"OK: {msg}")
            else:
                self._reply(503, "NapCat not connected", "napcat_offline")
        elif path == "/probe":
            # 手动触发一次空闲探测（由模型决定发消息 / 写笔记 / 什么都不做）
            if get_ws() and get_loop():
                asyncio.run_coroutine_threadsafe(run_idle_probe(get_ws()), get_loop())
                self._reply(200, "OK: probe triggered")
            else:
                self._reply(503, "NapCat not connected", "napcat_offline")
        elif path == "/dream":
            # 手动强制做一次梦（忽略深夜/离开判定，供测试）。
            # 异步投递立即返回，不再在请求线程里等 120 秒卡住整个接口。
            if get_loop():
                asyncio.run_coroutine_threadsafe(run_dream(force=True), get_loop())
                self._reply(202, "Accepted: dream triggered (async), see bot.log for result")
            else:
                self._reply(503, "loop not ready", "loop_not_ready")
        elif path == "/backup":
            # 手动立即备份（与每日定时任务同一套脚本）
            ok, msg = manual_local_backup()
            self._reply(200 if ok else 500, msg, "" if ok else "backup_failed")
        elif path == "/backup_list":
            self._reply(200, backup_list_text())
        elif path == "/rollback":
            # 手动回滚：JSON body 必须显式带 "confirm": true，绝不自动触发
            ts = str(params.get("ts", ""))
            if params.get("confirm") is not True:
                self._reply(400, '拒绝执行：手动回滚必须在 JSON body 里带 "confirm": true',
                            "rollback_unconfirmed")
            else:
                ok, msg = manual_rollback(ts)
                self._reply(200 if ok else 400, msg, "" if ok else "rollback_failed")
            log_msg(f"[手动回滚] 请求 ts={ts} confirm={params.get('confirm')}")
        elif path == "/persona":
            # 人格配置的列出/读取/保存/切换（前端编辑接点）；鉴权、限流、JSON 解析与其它命令相同
            code, payload, reason = persona.handle_request(params)
            self._reply(code, json.dumps(payload, ensure_ascii=False), reason,
                        "application/json; charset=utf-8")
        else:
            self._reply(404, "Not Found", "not_found")

    def log_message(self, format, *args):
        # 不向 stderr 输出访问日志；访问记录由 _reply 统一写入 agent_http.log
        pass


def start_http_server():
    """启动 8081 命令接口。token 获取或创建失败时拒绝启动，主程序功能不受影响。"""
    global _HTTP_TOKEN
    tok, err = _load_or_create_http_token()
    if err:
        _HTTP_TOKEN = ""
        log_msg(f"[HTTP] 8081 拒绝启动（token fail-closed）：{err}")
        print(f"[HTTP] 8081 拒绝启动（token fail-closed）：{err}", flush=True)
        return
    _HTTP_TOKEN = tok
    try:
        server = ThreadingHTTPServer(("127.0.0.1", 8081), CmdHandler)
    except OSError as e:
        log_msg(f"[HTTP] 8081 bind 失败: {e}")
        print(f"[HTTP] 8081 bind 失败: {e}", flush=True)
        return
    log_msg(f"[HTTP] 8081 已启动（POST+JSON+X-AGENT-Token；访问日志 {HTTP_ACCESS_LOG}）")
    print(f"HTTP命令接口启动: http://127.0.0.1:8081（POST+JSON，token 见 ~/.agent/http_token）", flush=True)
    server.serve_forever()


# ---------- 飞书长连接桥接层 ----------
# transport 在 lark_gateway.py，这里只做业务：指令分流 + 复用 call_qa_private。
# 记忆不隔离：飞书与 QQ 共用 qa_memory / 分层记忆，仅来源标注不同。

# LARK_CONFIG_PATH、lark_gateway 网关实例与 _lark_pseudo_uid 位于 runtime/lark_bridge.py，经顶部 from-import 引入
# （lark_gateway 可能为 None：配置缺失或被占用时跳过）。


async def lark_handle_command(text: str, meta: dict) -> str:
    """处理飞书侧的指令，返回响应文本。只覆盖与平台无关的指令，其余给出明确提示。"""
    cmd = text.strip()
    if cmd.startswith("!clear") or cmd.startswith("!清空") or cmd.startswith("！clear") or cmd.startswith("！清空"):
        try:
            pc.get("memory", []).clear()
        except Exception:
            pass
        qa_memory.clear()
        clear_qa_summary()
        await tiered_memory.record_clear_tombstone()
        save_state()
        return "✅所有记忆已清空（PC剧情 + QA对话 + 长期摘要）；笔记与索引不受影响"
    if cmd.startswith("!状态") or cmd.startswith("!status"):
        return (f"【状态】模式={bot_mode}｜QA记忆={len(qa_memory)}条｜"
                f"旧摘要={len(qa_summary or '')}字｜长期记忆={len(tiered_memory.l2_long_term)}条")
    if cmd.startswith("!帮助") or cmd.startswith("!help") or cmd == "!":
        return ("飞书侧可用指令：\n!clear / !清空 — 清空对话记忆\n"
                "!状态 — 查看记忆状态\n!测试卡 — 发一张测试卡片（验证卡片/图片/文件链路）\n"
                "其余指令（PC 剧情、KP、染色等）仅 QQ 侧支持")
    if cmd.startswith("!测试卡") or cmd.startswith("！测试卡"):
        if not lark_gateway:
            return "飞书网关未启动，没有可用的发送接口"
        card = lark_gateway.make_card(
            "{{AGENT_NAME}} · 测试卡",
            ["这是一张**测试卡片**。\n- 加粗正常\n- 行内代码 `like_this` 正常\n\n"
             "```python\nprint(\"hello\")\n```"],
            footer="能看到加粗和代码块，说明卡片链路是通的",
        )
        return [{"type": "card", "card": card}]
    return "该指令目前仅在 QQ 侧支持"


async def lark_business_handler(text: str, meta: dict):
    """把飞书消息接入现有 AI 管线：以 ! 或 ！ 开头的走指令分支，其余调用 call_qa_private。
    支持文字、图片（直接给主模型看并留档）、文件（docx/xlsx/pdf 抽文本后进对话）；
    返回可以是 str，也可以是 [str, {"type":"image","path":...}] 这样的多段。"""
    images_raw = meta.get("images") or []
    files = meta.get("files") or []
    if not text and not images_raw and not files:
        return None
    _t = text.lstrip()
    if _t[:1] in ("!", "！") and not images_raw and not files:
        return await lark_handle_command(_t, meta)

    _imgs = []
    for raw in images_raw[:4]:
        b64, _ct = preprocess_image_bytes(raw)
        if b64:
            _imgs.append(b64)
    if images_raw and not _imgs:
        return "图片取到了但解不开（可能不是常见图片格式），换一张试试？"

    # 图片留档：以后能 find_images / view_image 回看，不用重发
    _saved_ids = []
    for raw in images_raw[:4]:
        _e, _err = save_image(raw, channel="feishu", sender=meta.get("open_id", ""),
                              chat=meta.get("chat_id", ""))
        if _e:
            _saved_ids.append(_e["id"])
        elif _err:
            log_msg(f"[收件箱] 飞书图未留档: {_err}")

    # 文件解析：docx/xlsx/pdf/纯文本 → 文本进对话
    _doc_text, _doc_meta, _doc_err = "", "", ""
    for f in files[:3]:
        _txt, _meta = extract_doc_text(f.get("path", ""))
        if _txt:
            _doc_text += ("\n\n" if _doc_text else "") + _txt
            _doc_meta += ("；" if _doc_meta else "") + _meta
        else:
            _doc_err = _meta
    if files and not _doc_text:
        return f"文件没读出来：{_doc_err}"

    _question = text or ""
    if _doc_text:
        _question = build_doc_prompt(_doc_text, _doc_meta, _question)
    if not _question:
        _question = "（我发了一张图给你，你看看）"
    if _saved_ids:
        _question += "\n[图已留档：" + "、".join(_saved_ids) + "，以后可直接回看]"

    uid = _lark_pseudo_uid(meta.get("open_id", ""))
    ctx = {}
    _chat_id = meta.get("chat_id", "")
    _reply_to = meta.get("message_id", "")

    def _send_card_sync(title, blocks, footer=""):
        """供 send_card 工具在子线程里调用：发一张卡片，返回是否成功。"""
        if lark_gateway is None:
            return False
        loop = get_loop()
        if loop is None:
            return False
        try:
            cards = lark_gateway.pack_cards(title or "{{AGENT_NAME}}", blocks, footer or "")
            if not cards:
                return False
            fut = asyncio.run_coroutine_threadsafe(
                lark_gateway.send_card(_chat_id, cards[0], _reply_to), loop)
            return bool(fut.result(timeout=30))
        except Exception as e:
            log_msg(f"[飞书] send_card 工具失败: {e}")
            return False

    ctx["send_card"] = _send_card_sync
    try:
        ans = await call_qa_private(
            None, uid, _question,
            sender_name=meta.get("sender_name", "飞书用户"),
            channel="feishu",
            sender_id=meta.get("open_id", ""),
            images=_imgs,
            note_ctx=ctx,
        )
    except Exception as e:
        log_msg(f"[飞书] AI处理异常: {e}")
        return f"【AI异常】{e}"

    # 长回复 / 多代码块 → 自动包装成卡片（纯函数，失败就退回纯文本）
    segs = [ans]
    if lark_gateway is not None and ans and lark_gateway.should_use_card(ans):
        try:
            cards = lark_gateway.pack_cards("{{AGENT_NAME}}", lark_gateway.md_to_blocks(ans), "")
            if cards:
                segs = [{"type": "card", "card": c} for c in cards]
                log_msg(f"[飞书] 长回复转卡片：{len(ans)}字 → {len(cards)}张")
        except Exception as e:
            log_msg(f"[飞书] 转卡片失败，改发文本: {e}")
            segs = [ans]
    # 画完 / 回看的画，附带发一张原图（优先本轮新画的）
    art_id = ctx.get("drawn_art_id") or ctx.get("viewed_art_id") or ""
    if art_id:
        path = space_art_path(art_id)
        if path:
            segs.append({"type": "image", "path": path})
        else:
            log_msg(f"[飞书] 画作文件找不到，未附图 art_id={art_id}")
    return segs

async def ws_server():
    global idle_probe_task, pending_send_task, reminder_task, daily_greet_task
    set_loop(asyncio.get_event_loop())
    # 启动HTTP命令接口
    import threading
    http_thread = threading.Thread(target=start_http_server, daemon=True)
    http_thread.start()
    print("HTTP命令接口线程已拉起（POST+JSON+X-AGENT-Token；启动成败见日志）", flush=True)
    # 启动时清一次 TTS 缓存残留（放到线程池，不阻塞启动）
    asyncio.create_task(asyncio.to_thread(_cleanup_tts_cache, force=True))
    # 飞书长连接：与 QQ 并行，配置缺失/被占用时自动跳过，不影响主功能
    if lark_gateway is not None:
        lark_gateway.set_message_handler(lark_business_handler)
        asyncio.create_task(lark_gateway.start(get_loop()))
    # 以下后台任务全部是进程级：只启动一次，不绑定任何协议端连接
    # 闹钟提醒：每20秒检查，通道离线时提醒原样保留
    reminder_task = asyncio.create_task(reminder_loop())
    # 每日问候：每天一次，通道在线时才发
    daily_greet_task = asyncio.create_task(daily_greet_loop())
    # 房间心跳：断线重连不重置计时，定时提供机会，具体行为由模型决定
    idle_probe_task = asyncio.create_task(idle_probe_loop())
    # 待补发消息队列：内核恢复后自动补发之前发送失败的消息
    pending_send_task = asyncio.create_task(pending_send_loop())
    # 做梦已并入房间心跳（由 AI 在心跳里自己选择 [睡觉]），不再单独定时
    # 私人空间门状态机：深夜/部署者长时间不在时自动关门（开门只由 AI 决定）
    space_door_task = asyncio.create_task(space_door_watch_loop())
    # 分层记忆周期整理：进程级只启动一次（每15分钟检查，超token阈值才整理）
    tiered_tidy_task = asyncio.create_task(tiered_memory.tidy_loop())
    async with websockets.serve(handler, WS_HOST, WS_PORT):
        print(f"反向WebSocket服务启动，地址 {WS_HOST}:{WS_PORT}，等待NapCat连接...", flush=True)
        await asyncio.Future()


def _startup_chain_check():
    """启动自检：用 conv_core 全量扫描 L0_events.jsonl 的逐行链。
    verify_chain 只报第一个断点，其后的新断点会被遮蔽；本检查全量扫描并豁免已登记断点，
    使新断点在启动时即被发现。告警不阻止启动，只读不写盘。
    主记录 L0_ledger 不受影响，写入侧仍由 tiered 链断即停保护。"""
    path = os.path.join(AGENT_MEMORY_DIR, "L0_events.jsonl")
    try:
        rpt = startup_chain_report(path, KNOWN_CHAIN_BREAKS.get("L0_events.jsonl", {}))
    except Exception as e:
        log_msg(f"[启动自检] ⚠ L0_events 逐行链扫描异常（不拒启动）：{e}")
        return
    if rpt["new"]:
        detail = ", ".join(f"line {b['line_no']}({b['why']},id={b['broken_id']})" for b in rpt["new"])
        log_msg(f"[启动自检] ⚠ L0_events 逐行链发现 {len(rpt['new'])} 处新断点：{detail}——"
                f"与方案 B 登记断点(581)不符，请人工对账（真相源 L0_ledger.jsonl 兜底）")
        print(f"[启动自检] ⚠ L0_events 逐行链新断点 {len(rpt['new'])} 处，详见 bot.log", flush=True)
    elif rpt["known"]:
        b = rpt["known"][0]
        log_msg(f"[启动自检] L0_events 逐行链 OK：共 {rpt['lines']} 行，仅方案 B 登记断点 "
                f"line {b['line_no']}({b['why']})，符合预期")
    else:
        log_msg(f"[启动自检] L0_events 逐行链 OK：共 {rpt['lines']} 行全链完好")


if __name__ == "__main__":
    # 密钥改由 .env / 系统环境变量提供，缺失时给出明确提示，避免只报“AI异常”
    if not DEEPSEEK_KEY:
        print("[配置缺失] DEEPSEEK_KEY 为空：请在脚本同目录的 .env 或系统环境变量中填写后重启，"
              "否则所有云端模型调用都会失败", flush=True)
    if not _backup_ready():
        print("[配置提示] 备用模型接口未配置完整（GLM_API_KEY / KIMI_API_KEY），429 时无法自动切换", flush=True)
    # 启动时加载持久化状态（记忆、PC状态、用户角色）
    log_msg(f"===== {{AGENT_NAME}} 启动 | 方案版本 {AGENT_SCHEME_VERSION} | prompt版本 {PROMPT_VERSION} =====")
    load_state()
    set_save_state_hook(save_state)   # 补发队列落盘经 state 挂钩（runtime/state.py）
    set_qa_summary_hook(lambda: qa_summary)   # diary 迁移判定读取 qa_summary 现值（load_state 会重绑定）
    set_qa_memory_hook(lambda: qa_memory)   # tiered 的 _qa()/summarize 现取 qa_memory（load_state 会重绑定）
    def _qa_summary_setter_impl(v):
        global qa_summary
        qa_summary = v
    set_qa_summary_setter(_qa_summary_setter_impl)   # tiered 的 summarize/clear_qa_summary 回写 qa_summary
    set_bot_mode_hook(lambda: bot_mode)   # ops._ops_dispatch_tools 取 bot_mode 现值，避免 from-import 冻结旧值
    # router 状态接缝：绑定本文件的函数与稳定值；会在 load_state 中重绑定的名字由 refresh_host 同步
    from runtime.state import (set_bot_mode_setter, set_other_pc_passed_check_setter,
                               set_pending_roll_setter)  # 写入侧 hook 注册
    router.bind_host(
        # 19 个本文件函数（引用稳定，不重绑定）
        _get_img_local=_get_img_local, _mark_human_activity=_mark_human_activity,
        _refresh_img_url=_refresh_img_url, build_memory_text=build_memory_text,
        call_deepseek_async=call_deepseek_async, call_qa=call_qa,
        call_qa_private=call_qa_private, find_skill_in_pc=find_skill_in_pc,
        is_skill_available=is_skill_available, parse_kp_direct_roll=parse_kp_direct_roll,
        register_check_result=register_check_result, register_skill_use=register_skill_use,
        reset_scene_skills=reset_scene_skills, resolve_forward_text=resolve_forward_text,
        save_state=save_state, send_group_voice=send_group_voice,
        send_private_voice=send_private_voice, send_reply_with_tts=send_reply_with_tts,
        upload_memory_to_github=upload_memory_to_github,
        # 对象身份稳定值（load_state 只 mutate 不重绑定）
        GITHUB_REPO=GITHUB_REPO, GITHUB_USER=GITHUB_USER, pc=pc,
        pc_memory_keep=pc_memory_keep, pc_memory_max=pc_memory_max,
        qa_memory_max=qa_memory_max, tts_enabled=tts_enabled,
        # bot_mode / pending_roll 快照（setter 同时写本模块变量与 router 快照）
        bot_mode=bot_mode, pending_roll=pending_roll,
    )
    set_bot_mode_setter(lambda v: (globals().__setitem__("bot_mode", v),
                                   router.refresh_host(bot_mode=v)))
    set_pending_roll_setter(lambda v: (globals().__setitem__("pending_roll", v),
                                       router.refresh_host(pending_roll=v)))
    set_other_pc_passed_check_setter(lambda v: globals().__setitem__("other_pc_passed_check", v))
    _startup_tool_consistency_check()   # 核对 schema 注册表与分发分支，不一致时启动即告警
    _startup_integrity_check()          # L2/sessions 哈希链启动校验，链头封存后被手工修改时告警
    _startup_chain_check()              # L0_events 逐行链启动扫描，已登记断点豁免，新断点启动即告警
    try:
        from runtime.notes import verify_notes_index
        verify_notes_index()            # 笔记索引行号与锚点核对并自愈错位；必须在哈希链校验之后运行
    except Exception as _e:
        log_msg(f"[启动自检] ⚠ {{NOTEBOOK_NAME}}索引对账未跑（不拒启动）：{_e}")
    anchor_evolution.refresh_on_startup(log_msg)   # 锚快照刷新：内容变化时才建快照，只记录不改动锚
    _recovery_notice_prepare()                     # 恢复提示就绪（前 3 轮随状态行输出）
    try:
        asyncio.run(ws_server())
    finally:
        _write_shutdown_record()   # 关停记录，下次启动据此判断正常关停或异常中断
