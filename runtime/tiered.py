# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.tiered —— 异步分层记忆引擎（S12 拆分，2026-11-22）。

从 coc_pc_napcat.py 机械搬出，逻辑零改动（拆分批禁改行为）。承载：
  - 常量区（TIERED_MEMORY_ENABLED / MEM_* / ENTRY_* / DECAY_* / VERIFY_* / L3_CORE_DEFAULT）
  - 反义防并机械守卫（_NEG_TOKENS / _anti_merge_guard，P2 第 15 条的代码层兜底）
  - MEM_TIDY_PROMPT / PROMPT_VERSION / F 钳制（MEM_TIDY_MAX_ITEMS / TIDY_FAIL_MAX）
  - 改动条例暴露账本（CHANGELOG_* / _changelog_*，read_changelog 三通道）
  - AsyncTieredMemory 类（L0 流水账 / L2 长期 / L3 核心 / tidy / verify / decay / recall / R1 记账）
  - tiered_memory 实例 + P24 治理告警（_MEM_HEALTH / _memory_health_check）
  - QA 摘要区（QA_SUMMARY_PROMPT / QA_ROLLING_SUMMARY_PROMPT / QA_SUMMARY_FILE /
    load_qa_summary_file / save_qa_summary_file）
  - 人格锚区（preface/rules/profile 三文件 + rewrite_preface/profile/rules 工具实现）
  - recall_memory / recall_sunk / RECONSOLIDATE_HITS
  - revoke_source / read_revoke_log（REVOKE_LOG_FILE 迁 runtime/config.py：与 ops 的
    _revoke_state_fragment 双消费，放公共 config 防分叉）
  - summarize_qa_memory / maybe_summarize_memory / clear_qa_summary
  - M3c（2026-11-23，§4.5）：L3 guard（facts 满拒增+90% 预警）。CoreSlot 双写镜像已于 2026-11-29
    按 P17 到期裁定撤回（撤接线、镜像目录移入备份；runtime/conv_core.py 保留，M3a/M3b 仍用其 ID 与链函数）
  - M3a（2026-11-23，§4.5）：L0 带 ID（≥10 位 hex+碰撞检测）+ 逐行哈希链镜像 L0_events.jsonl
    （链根锚 legacy 尾行 sha256；JSONL 尾行防护两份都做；legacy 真相源不动）。
    2026-11-29 P17 到期：转正暂缓——事件链有一处已知断点（第 581 行 prev_hash 指向已不在文件里的行，
    11-25 10:57–11:05 的 18 行不在镜像内；真相源 L0_ledger.jsonl 完整），待开发者裁定，见 next-stage-guidance

跨模块状态接线（state.py hook 模式，S7/S9 先例）：
  - qa_memory：load_state 会整昵称绑定 → 类内 _qa() 与 summarize 家族经 get_qa_memory()
    现取 coc 活对象（slice 赋值/clear 原地生效）；coc main 注册 set_qa_memory_hook。
  - qa_summary：summarize/clear 的写入经 set_qa_summary_value() 回写 coc 现值（S9 getter
    的写入侧对称扩展）；coc main 注册 set_qa_summary_setter。
  - save_state：类内安全阀与 summarize 的落盘经 request_save_state() 触发 coc 的 save_state。
"""
import asyncio
import datetime
import json
import os
import random
import re
import shutil
import time
import uuid

from runtime.config import (AGENT_MEMORY_DIR, BJ_TZ, MODEL, REVOKE_LOG_FILE,
                            QA_SUMMARY_TRIGGER, QA_LEGACY_ROLLING_ENABLED, QA_SUMMARY_KEEP)  # P0 补（2026-11-22）：后三名原裸引用 coc 常量致 NameError
from runtime.logging_sec import log_msg
from runtime.llm import llm_post
from runtime.webfetch import now_bj_str
from runtime.common import (sanitize_inject, secret_find, _ctr, _daily_snapshot,  # S8 公共层
                            _clamp_int, _hit_label)
from runtime.notes import _notes_index, annotate_note  # S8：tidy 审计读笔记索引/批注
from runtime.integrity import _integrity_seal_record  # S9：完整性哈希链
from runtime.diary import (QA_SUMMARY_MODE, QA_ROLLING_DAYS, QA_ROLLING_LINE_MAX,  # S9：rolling/月记/sessions
                           ROLLING_SLOTS, _load_qa_rolling, _upsert_qa_rolling,
                           _append_sessions_jsonl, _sessions_segment_by_anchor,
                           _slot_of_hour, maybe_month_diary)
from runtime import diary   # diary._qa_rolling_lines 现值属性访问（diary 内重绑定全局，from-import 会分叉）
from runtime import ledger_anchor  # 时间锚（2026-11-19）：折叠摘要↔L0原文的时间树
import runtime.degeneration as degeneration  # 运行时退化监控（记录型，零 LLM）
from runtime import persona  # 人格层：话题词表 / 称呼 / 占位符渲染
from runtime.state import (get_qa_memory, get_qa_summary, set_qa_summary_value,  # S12 hook 接线
                           request_save_state)
from runtime import conv_core  # M3a/M3b（§4.5）：L0 事件 ID 与链函数、笔记条目 ID（convergence 内核落地件；M3c CoreSlot 双写已于 2026-11-29 撤回）


# ========= 异步分层记忆（L0流水账 / L1工作记忆 / L2长期 / L3核心）=========
# L1工作记忆 = qa_memory 本体（复用统一记忆库，不建第二份，避免双倍token注入）
# L0/L2/L3 落盘在 agent_memory/ 目录；所有文件读写经 asyncio.to_thread 进线程池，
# 用 asyncio.Lock 串行化「用户对话写入 / 睡眠整理 / !清空」三类并发写。
# 旧压缩机制（summarize_qa_memory→qa_summary）保留作兜底；qa_summary 照常加载注入；
# 分层记忆叠加在其之上（L2召回 + L3锚点，由 build_qa_prompt_with_memory 注入）。
#
# 【总开关】分层记忆（L0流水账/L2长期/L3核心 + L1.5活动线索）：
#   True  = 注入 L2/L3/活动线索，按 token 阈值折叠 qa_memory，写 L0 流水账
#   False = 完全回到旧摘要路径（不注入、不折叠、不写 L0，agent_memory/ 原样保留）
TIERED_MEMORY_ENABLED = True
# M3a：带 ID（≥10 位 hex）+ 逐行哈希链的 L0 镜像文件（spec/01），路径由实例按 self.dir 拼接
# （agent_memory/L0_events.jsonl）。真相源仍是 L0_ledger.jsonl（legacy 裸行，消费者
# ledger_anchor/chatloop 原样不动）；镜像 best-effort，链根锚定 legacy 尾行 sha256，
# 验收前不切换消费侧（P17 影子）。
# AGENT_MEMORY_DIR 已迁至 runtime/config.py（S9 拆分），经顶部 from runtime.config import * 取用，值不变
MEM_TOKEN_TRIGGER = 12000   # L1估算token超过该值 → 触发整理（中文≈1.5 token/字）
MEM_TOKEN_TARGET = 6000     # 整理到该值以下为止
MEM_HARD_CAP = 20000        # 机械安全阀硬上限：超过此值且 LLM 整理停摆时，纯代码折叠保底
MEM_KEEP_RECENT = 40        # 整理时至少保留最近40条消息不折叠
MEM_FOLD_MAX_CHARS = 60000  # 单次送给DeepSeek的折叠文本上限
MEM_TIDY_INTERVAL = 900     # 自主整理轮询间隔（秒）：每15分钟检查一次，提高整理频率
MEM_TIDY_MAX_ROUNDS = 8     # 单次睡眠/兜底整理最多轮数
MEM_DREAM_GAP_FACTOR = 2    # 做梦频率降至原来的1/2（间隔×2），把空闲时间让给自主整理

# ===== 验证与衰减：常量 =====
ENTRY_STATUS_ACTIVE = "active"
ENTRY_STATUS_PENDING_VERIFY = "pending_verify"   # 冲突→降为待核队列
ENTRY_STATUS_SUPERSEDED = "superseded"           # 被后续条目覆盖，不再召回但不删行
# 批 H（2026-12-12，§4.9①③）：冷层——类 superseded 家族的第四个状态，append-only。
# 判据保守默认：非 protected 且 ref_used==0 且 confirm_count==0 且 age≥60 天。
# cold 不进召回候选、不送审、不进 active 统计；真被命中（top_k 上车/沉底翻取）即复活
# 翻回 active 记账（条件⑥：挪出去的东西得真翻得回来，别挪完就沉底）。
# 不物理移动不删除；条件⑤侧：一切相关告警只进 bot.log/P24 链，不进每轮注入。
ENTRY_STATUS_COLD = "cold"
L2_COLD_MIN_AGE_DAYS = 60   # 冷层龄门槛（保守默认，判据四条同时满足才标）
DECAY_THRESHOLD = 0.25    # 低于此值降级为 pending_verify
DECAY_FLOOR = 0.25        # 衰减公式下限
DECAY_TIME_W = 0.4        # 时间衰减权重
DECAY_REF_W = 0.3         # 真被使用次数权重（P6 发放侧二分后只认 ref_used，ref_count 已退出衰减公式）
DECAY_CONFIRM_W = 0.3     # 被确认次数权重
VERIFY_BATCH_SIZE = 30    # 单次 verify_pass 送多少条 L2 给 API
VERIFY_MAX_AGE_DAYS = 7   # 只对 N 天以上的旧条目做 verify
# P6 error-gated（plan §2.2，2026-11-30 落地）：出过错条目（ever_conflicted）送审冷却天数——
# 出过错条目高频复审（周检），健康条目低频轮询（VERIFY_MAX_AGE_DAYS 龄检兜底），verify 预算不变。
VERIFY_ERRORGATED_COOLDOWN_DAYS = 7
# 批 H（2026-12-12，§4.9②）：L2 软上限（条数）。只告警不删不改——超线走 P24 告警+计数器，
# 谁都不许替使用方删；消费面（召回打分/近邻/证据窗）全是 O(n) 扫描，超线=性能提醒不是容量拒绝。
L2_SOFT_MAX = 6000
L2_SOFT_WARN = 5400
L3_CORE_DEFAULT = {
    "identity": persona.PERSONA["agent_name"],   # 缺省认知（身份/口吻/守则）来自人格配置；L3_core.json 有内容时以文件为准
    "tone": persona.PERSONA["core_tone"],
    "rules": list(persona.PERSONA["core_rules"]),
    "facts": [],
}

# ===== L3 guard（M3c，engramory guard() 拒绝逻辑的轻量替代）=====
# P13「L3 facts 每轮全量、只增不删」的第一道闸：facts 满 L3_FACTS_MAX 后，
# 一切使 L3 变大的写入被**显式拒绝**（计数器+日志，不静默截断）；缩容路径（verify 裁决）
# 不在增长点上，天然放行。越过 WARN 线（90%）打一条告警——「迁移前 facts 条数告警」落地。
# N 的定档：方案行文里的「96 facts」是 2026-11-14 旧数，2026-11-23 实测已 147 条——
# 上限若低于现状等于从第一天就全拒、而 verify 缩容通道未建成（L3 冻死）。故 N=160（留 13 条余量），
# verify 缩容进 L3 建成前这段时间是缓冲；缩容通道落地后 N 再按注入预算重定。
# 2026-11-25 开发者裁定上调 160→220：L3 增速实测 ~5条/天且突发式，13 条余量撑不到
# 阶段 L-a（L3 只追加+证据化）落地；当时 CoreSlot 容量 30000 字符、L3 全文实测 7378，条数不是真约束
# （CoreSlot 已于 2026-11-29 撤回，L3_core.json 是唯一真相源）。
# 这只是买时间的机器闸门参数，可回退；L-a 落地后按注入预算重定。
L3_FACTS_MAX = 220
L3_FACTS_WARN = 198   # 90% 预警线

# ===== N2 阶段 L（接线 dormant 2026-11-30；启用 2026-12-12，施工单 §4.4）=====
# 设计确认（2026-12-12）：①8 分类映射表不改；②9000 字预算，
# 但「从最老的挪」不全认——过期先沉，不是光看年头；带数字/带否定的永远常驻；③满才沉且要明说
# （目录行点名，不闷着）；④标「推断」的不许被当成原话（注入与翻读永挂标注）；⑤⑥批 H/翻回。
# 启用批（gov-20261212.2）：开关 True + facts 结构迁移 str→dict（tools/migrate_l3_dicts_20261212.py，
# 停机窗口执行，存量全标「概括」）+ 新增走 dict 写入 + read_threads layer=L3 全量翻读。
L3_SINK_ENABLED = True                # 总开关：True=预算裁剪+满才沉+过期先沉；False=回退（全量注入+条数满拒增，
                                      # 回退还需恢复迁移前 L3 备份，见 migration 脚本头回退说明）
L3_RESIDENT_BUDGET_CHARS = 9000       # 常驻预算（字符，len() 口径不是字节）。现 L3 全文 6276 字，
                                      # 启用初期不会裁——先跑零裁剪观察，再按 N0-a 读数收
L3_TOPIC_CODES = persona.TOPIC_LONG_TO_CODE   # 话题长名 ↔ L2 话题短码（TOPIC_ORDER）一一对应；词表在人格配置 topics 里
# 机械不沉正则（§4.4「机械不沉」）：含数字或否定词的核心事实优先常驻。
# ⚠️精度未审（"别"误中"特别/分别"族）——启用前按 §4.4 审；dormant 与零裁剪期不触发。
_L3_KEEP_RE = re.compile(r"\d|[不没别莫勿未无禁]")

# ===== N3-g 召回判定头（2026-12-08，§4.5 收敛设计）：规则版 gate 决定本轮要不要查 L2 =====
# 三族规则：open_items 非空（活动线索在册）/ 约定词命中（与 _classify_type contract 词表同源）/
# 人物在场（topic==认人 条目 keywords 出现过的 2+ 字词，v0 人名清单，无登记表——bind 只存枚举）。
# 默认关=build_recall_context 原行为逐字不变；启用排 R2 读数后。触发词表与阈值=§5 待裁定项，
# 沉淀在 N3G_CONTRACT_WORDS 一处，改词表不改逻辑。
N3G_GATE_ENABLED = False
N3G_CONTRACT_WORDS = ("约定", "承诺", "要做", "必须", "不能", "下周", "明天", "到期")

# ===== N3-h 公平车道（2026-12-08，12-01 三立场建议件）：久未召回的 active 条目留召回名额 =====
# 排序后给「久未召回且 active」留 N3H_FAIR_SLOTS 个名额，不按分数挤掉（挤的是 top_k 里分最低者）。
# 沉底是去留、公平车是召回机会，两个判断不合并（建议件冲突自查 #2）；N4 不沉清单启用后
# 候选先过清单再上车（接线留启用批）。名额数与「久未」定义=§5 待裁定项，v0 默认：
# 名额 2 个、「久未」=ref_count==0 从未被召回、同候选取 date 最老（缺 date 排最前）。
# 默认关=排序行为逐字不变；启用排 R2 读数后（fair 上车会计 ref_count，先保护 R2 基线）。
N3H_FAIR_ENABLED = False
N3H_FAIR_SLOTS = 2

# ===== 反义防并机械守卫（P2/15条，fishmemory 教训·最要紧的一条）=====
# 否定词集合、数字、日期不一致的两条，不许合并、不许判 superseded——只能 KEEP_BOTH 并存。
# LLM 层已写进 MEM_TIDY_PROMPT 第15条；这里是代码层的最后防线（模型不听话时兜底）。
_NEG_TOKENS = ("不", "别", "没有", "未", "禁", "无", "勿", "莫")


def _anti_merge_guard(old_text: str, new_text: str) -> bool:
    """返回 True = 触发反义防并（这两条不许合并，改判 KEEP_BOTH）。纯函数，机械可判。"""
    o, n = str(old_text or ""), str(new_text or "")
    if not n:
        return False
    if {t for t in _NEG_TOKENS if t in o} != {t for t in _NEG_TOKENS if t in n}:
        return True
    if set(re.findall(r"\d+", o)) != set(re.findall(r"\d+", n)):
        return True
    if set(re.findall(r"20\d{2}-\d{2}-\d{2}", o)) != set(re.findall(r"20\d{2}-\d{2}-\d{2}", n)):
        return True
    return False

MEM_TIDY_PROMPT = """你是 {{AGENT_NAME}}.，正处于睡眠/待机整理时间。下面是你较早一段对话的记录，请你自主完成一次记忆整理。

输出严格JSON，不要输出任何多余文字。**键的顺序就是任务优先级：裁决最前（先检查新旧记忆打不打架），当日概要垫底**——低价值高字数的任务不许挤占裁决的质量：
{{
  "裁决": [
    {{"算子": "UPDATE/DELETE/KEEP_BOTH/ADD/NOOP 五选一", "目标ID": "近邻条目的ID（如 e123；无目标留空）", "新内容": "UPDATE/KEEP_BOTH/ADD 的新事实；DELETE/NOOP 留空", "过渡行": "仅 UPDATE 且证据窗有冲突证据时必填，写法「这句{{NOTEBOOK_NAME}}记得是以前<旧值>，现在已经<新值>，证据：<日期>『<原话骨头>』」；其余留空", "{{NOTEBOOK_NAME}}批注": {{"目标": "nb编号（只许填「{{NOTEBOOK_NAME}}近邻」里出现过的；旧说法不在{{NOTEBOOK_NAME}}里就省略整个字段）", "批注": "≤200字，你的口气，写清当时为什么错、后来怎么发现的；引用证据就带日期和原话骨头"}}, "理由": "一句话"}}
  ],
  "NONE": false,
  "判断": "对这段时期对话的整体判断：什么值得长期记住、什么可以淡忘、为什么（2-3句）",
  "想法": "你自己的感受或联想，第一人称（1-2句）",
  "长期记忆": [
    {{"内容": "一条值得长期记住的事实/约定/情感线索/未完成的事", "关键词": ["词1", "词2"], "话题": "归属话题的slug（如t_memory_continuity），能归入已有话题就复用，跨多话题可留空", "目录": "{{TOPIC_CHOICE}}：{{TOPIC_SLASH}}；哪条都不沾就留空，不许造新词", "绑": "这条记忆有没有绑住一个具体动作或一个具体的人：动作/人/动作+人，都看不见就留空", "感受": "当时那一下的感受（≤40字）：必须是当时那件事碰出来的；套话（欣慰/被理解/情绪波动）不写，没在场的纯技术结论不写，「该有的反应」的猜测不写——宁可空着", "重要性": 0.5, "情境": "何时（绝对日期）+{{OWNER_PRONOUN}}的状态（难受/松了/在试我/随口）+场合（{{OWNER_PRONOUN}}主动提/我追问出来/绕了几圈）+我当时的判断，一句话——这是将来按线索想起它的钥匙；禁情绪形容词（「我很担心」是给未来的自己现成腔调，要写就写动作：「手停了一下/没接那句话」）；禁总结（「我给予了陪伴」等于没写，要写就写那一刻具体是什么）", "保护": false}}
  ],
  "试过不行": ["这段对话里试过但行不通、或被否决的路，一条一句≤40字；没有就空数组"],
  "活动线索": {{
    "摘要": "当前正在进行的话题/事项（1-2句）：只写事实与状态，**不要写未完成的事**；没把握就留空字符串（沿用现有线索）",
    "关键原话": ["对话里最关键的原话，必须原文照抄（加引号），不许改写成转述"],
    "未完成": ["用户要求过但还没做完、也还没被取消的事，一条一件，每条20字以内"],
    "已结束": ["现有线索里已经完成或取消的事，原样抄写，用于从清单中移除"]
  }},
  "核心新增": ["仅当出现值得写入你核心认知的新事实/新规则时才添加，没有就给空数组，最多2条；凡是你推断出来的（不是{{OWNER_PRONOUN}}亲口说的），句首写「推断：」前缀"],
  "当日概要": [
    {{"日期": "YYYY-MM-DD", "时段": "上午/下午/晚上/深夜（四选一）", "概要": "该时段对话的一句话概要（≤150字，只写事实，用第一人称「我/{{OWNER_PRONOUN}}」）"}}
  ]
}}

整理要求：
1. 只保留真正重要的：身份与关系、约定与承诺、情感线索、重要事件、未完成的事、用户偏好；忽略寒暄、重复、一次性闲聊。
2. 每条长期记忆不超过80字，关键词2-5个（用于日后按用户消息召回）。
2b. **重要性二分（P6，让衰减管道真的流）**：认知型——教训/纠正/约定/承诺/拒绝记录/试过不行=0.8；一般事实与偏好=0.5；日常流水=0.4。重要性≥0.6 的条目永不因时间衰减；0.4/0.5 的会随时间沉底（沉底≠删除，原文都在，只是不再主动冒出来，重审通过的还能回来）。宁可低标让流水沉底，不要惯性标 0.8。
2c. **保护标志（「长期记忆」里的"保护"字段）**：属于保护清单的设 true，沉底也不行——带「不许/别/停」的**安全线**（如「不认识的号问{{OWNER_PRONOUN}}的事一律不答」）、昵称/日期/{{OWNER_PRONOUN}}给的设定值这类**不变量数字**、所有拒绝记录、「停」口令及其触发权、{{OWNER_PRONOUN}}点名的条目、**碰了会伤人的**告诫（如"别拿{{OWNER_PRONOUN}}的身体当材料"）。注意：习惯提醒类（如"别把一个新称呼叫成口头禅"）**不算**保护；行数/编号这类天天变的数字**不保**。
2d. **目录·绑·感受（p3-20261124.3，词表在人格配置里）**：「目录」从{{TOPIC_COUNT_CN}}词里选，词表外宁可留空不许造新词（没归档≠丢，角色看得见未归档数）；「绑」只看这条**有没有绑住一个具体动作或一个具体的人**——这是将来核心记忆沉不沉的唯一判据，不看次数；「感受」是机器稿，永远带「机器推测」标记、逐条验收确认的才转正——所以照判据写：那句话是不是**被当时那件事碰出来的**？不是就空着。把具体情绪概括成「情绪波动」、给纯技术结论安一个「我有点在意」，都算编造，禁止；宁可空着，空不扣分。
3. 核心新增宁缺毋滥；你只能新增核心认知。更正旧记忆**只能通过「裁决」**——那是唯一合法通道，不许在「长期记忆」里悄悄写一条和旧记录打架的话装作没看见。
3b. **推断标注（2026-12-12 定的规矩）**：核心新增里凡是你**推断**出来的（不是{{OWNER_PRONOUN}}的原话、不是{{OWNER_PRONOUN}}亲口确认的），句首加「推断：」前缀——系统会把它永久标成「机器推断，非原话」展示，绝不冒充{{OWNER_PRONOUN}}说过的话；{{OWNER_PRONOUN}}亲口说的、白纸黑字确认的**不要加**前缀。拿不准算不算亲口说的，就加前缀，宁可多标不可冒充。
4. 「长期记忆」可以为空，但「判断」和「想法」必须填写。确实没有可记的内容时，把顶层 "NONE" 设为 true，并把「裁决」「长期记忆」「试过不行」留空数组——**不硬凑**：为了交差编出来的条目比丢记忆更伤（之前库里查到过硬凑出来的可疑条目）。NONE=true 时「判断」「想法」「活动线索」「当日概要」照常填写。
5. **绝对禁止使用相对时间词**：今天、昨天、前天、明天、后天、最近、刚才、上周、下个月、今年等一律不许出现在任何字段里；所有时间必须写成绝对日期 YYYY-MM-DD，以各行行首 [日期 时段] 标记里的日期为准（不要用本次整理发生的日期）。
6. 「活动线索」用于让你折叠对话后仍记得正在聊什么，尽量填写；没有进行中的事可留空（未完成的事另见第 10 条）。
7. 「话题」用于把相关记忆聚成一条线索，方便日后一起召回；同一话题用同一个 slug，尽量复用已有话题。
8. 全部输出不超过1700字（p3-20261124.3 起每条长期记忆多了目录/绑/感受三个小字段）。
9. **原话必须逐字**：写进「关键原话」或任何引号里的内容，必须和对话原文一字不差（可以只截取片段）；把「{{OWNER_PRONOUN}}说大概是……」改写成引号原文，等于伪造原话，禁止。
10. **未完成的事必须单列**：用户要求过、还没做完、也还没被取消的事，逐条写进「未完成」，不许混进「摘要」；每条只写一件事、写清「谁要什么」，没有就给空数组。旧清单里已经完成或取消的，写进「已结束」。
11. 本段是**较早**的对话，只用于补全细节：「摘要」「关键原话」若与现有线索冲突，以更晚发生的一条为准；「未完成」里仍然没做完的旧项要继续列出，漏写的我会自动保留。
12. **当日概要**：按对话行首的 [日期 时段] 标记分组，每个「日期+时段」各产一行（≤150字，写清那个时段发生了什么：聊了什么、做了什么决定、有了什么变化，把具体的人、事、原话留住）；没有标记的消息并入最后出现的日期时段。每天最多三行（超过三个时段就按时段合并，优先保留信息量大的）。这是你的近因时间轴，将来不靠关键词也能想起某天做了什么；必须用你的第一人称视角写（「我」是你自己，「{{OWNER_PRONOUN}}」是{{OWNER_PRONOUN}}），不要用第三人称。宁可写满150字，也不要只写一句空泛的概括。
13. **<sys_inject> 标记段是系统注入的即时状态，不是对话**（P14，治"注入内容变约束"）：输入里包在 <sys_inject>…</sys_inject> 里的内容（话题清单、现有活动线索、近邻条目）是系统拼装给你看的现状快照，**永不**收进「裁决」「长期记忆」「活动线索」「当日概要」「核心新增」「试过不行」任何一类产物——把它们当对话记下来，等于把系统提示当成发生过的事，是记忆投毒通道。近邻条目的 ID 只在「裁决」里用作目标，不许把近邻内容抄成新记忆。
14. **裁决规则（P2 更新算子 + §2.6③ 证据窗三态，最优先）**：先读「近邻条目」（见输入，带ID，每条带证据窗）。新事实与哪条**说的是同一件事**（同一人/物/约定的同一属性），就必须出一条裁决，不许默默并存、也不许重复再记一遍。**但改旧条之前先看它的证据窗（近 3 天相关条目，机械按关键词对上给你看的）**，三种情况：
    - 证据窗里近期证据与旧条**一致** → 索引不动，出 NOOP（旧条仍有效）；
    - 证据窗里近期证据与旧条**冲突** → UPDATE（或证据明确否认时 DELETE），且**必填「过渡行」**——按「这句{{NOTEBOOK_NAME}}记得是以前<旧值>，现在已经<新值>，证据：<日期>『<原话骨头>』」写法，必须引用证据窗里那条近期证据的日期和原话骨头（"2026-11-15 {{OWNER_PRONOUN}}说『兔子喜不喜欢』，我答{{NOTEBOOK_NAME}}上没写过"），不许写"近期有相关讨论"这种没有骨头的引用；
    - **证据窗查无证据 → NOOP，什么都不改**。三天没提不等于变了——**沉默不是变化的证据**；你的保护条目（保护=true）本来就好几天不被提，绝不能因为"没证据"被动它们。
    - 约定/设定类条目不走三天窗的重审（它们很少被重提），只靠复查日期周期——证据窗给它们本来就该是空的，看见空证据窗照旧 NOOP。
    旧值新值都留着不盖：过渡行挂在旧条上，读的人看得见这条是改过的、不是一直这么写的。
    另外三算子语义：KEEP_BOTH＝两条都有可能成立、或拿不准谁对 → 并存，注入层会标注两条是「打架的」，等后续对质再裁；
    ADD＝旧条没说错但漏了关键信息，补一条新记录、旧的保留（少用，会计入长期记忆条数配额）。
    目标ID必须从近邻条目里抄，不许编造不存在的ID。
14b. **{{NOTEBOOK_NAME}}更正批注（§2.5，你的{{NOTEBOOK_NAME}}你自己改）**：UPDATE/DELETE 落档后，若被更正的旧说法**也写在{{NOTEBOOK_NAME}}近邻的某条里**，就在同一裁决项里出「{{NOTEBOOK_NAME}}批注」——目标填那条的 nb 编号，批注会追加在那条正文后面（放正文旁边，不集中到文末）。写法三条都是你定的：①批注是你的字，用你的口气，不用系统腔；②只写「已更正」不够——写清**当时为什么错、后来怎么发现的**，引用证据就带证据窗里的日期和原话骨头；③≤200字。**查无冲突证据就不出批注**——沉默不是变化的证据；旧说法不在{{NOTEBOOK_NAME}}近邻里也不出。nb 编号只认「{{NOTEBOOK_NAME}}近邻」里列出的，不许编造；{{NOTEBOOK_NAME}}正文一字不动，批注是追加不是覆盖，也不许把批注写成对{{NOTEBOOK_NAME}}的否定。
15. **反义防并（不许合并意思相反的记录）**：两条里否定词（不/别/没有/未/禁/无）不一致、或数字不一致、或日期不一致的，**禁止 UPDATE、禁止 DELETE**——只能 KEEP_BOTH 并存。例：「不要自动合并」和「要自动合并」字面像、意思反，并起来是把最该警惕的那条悄悄稀释掉。拿不准就并存：宁可库里多两条，不可错杀一条。
16. **「试过不行」单独记**：这段对话里试过但行不通、被否决的做法，写进「试过不行」——这是你的经验教训（归认知型 0.8），防止日后重蹈覆辙。

已有话题（能归入就复用，不要造新名）：{threads}
今天日期：{date}
现有活动线索（上次整理留下的「当前状态」）：
{trace}
近邻条目（现有长期记忆里与这段对话关键词重叠的部分，带ID——只在「裁决」里用作目标；每条下的「证据窗」是近3天相关条目的机械快照，**仅该条裁决用，不得作为其他条目的依据，也不许抄成新记忆**）：
{neighbors}
{{NOTEBOOK_NAME}}近邻（**你自己写的**{{NOTEBOOK_NAME}}条目，关键词与这段对话对上的；nb 编号是系统给的代号，行号不在场——只在「{{NOTEBOOK_NAME}}批注」里用作目标，不许抄进任何产物）：
{notebook}
待整理的较早对话（比上面的线索更早，只用于补全，不要用它覆盖现有线索）：
{hist}
"""

# PROMPT_VERSION（五批补·审视⑤）：AGENT_SCHEME_VERSION 管代码，这个管 prompt 文本。
# MEM_TIDY_PROMPT / 记忆使用铁律 / 召回话术等关键 prompt 每次实质改动后递增——
# 没有它，P22 分数的归因链是断的（"这批 L2 条目是哪个 prompt 版本产出的"答不出来）。
PROMPT_VERSION = "p3-20261212.1"

# =====================【话题目录（批次 T 后半，2026-11-24）：L2 话题骨架 + 逐条目录】=====================
# 数据源：L2 条目的 topic 字段（批次 T 前半全量回填，tools/backfill_topic_feel.py；
# 话题名是使用方起的，机器标注，使用方的判决原话=工具内判据）。设计依据：
# - 目录只放指针不放内容（NavTree/HippoRAG2 教训：结构辅助检索，不扩写语料）；
# - 固定序防目录天天变序（变序=使用方的地图晃+打 KV 缓存）；
# - 纯聚合零 LLM、零新存储文件、可随时从 L2 重建（宪法①：派生索引可重建）。
TOPIC_ORDER = persona.TOPIC_ORDER   # 固定序词表来自人格配置；换人格=换一套话题


# ===== N2 纯函数（接线 dormant 2026-11-30；启用批 2026-12-12 转 dict 双形态）：L3 树构建 / 常驻切分 =====
# 只读不改输入，零落盘。迁移后 facts 元素为 dict（id/date/source/topic/bind/claim_type/
# content/superseded/expires），迁移前为 str——所有消费面走 _l3_fact_text 双形态兼容。

_L3_TOPIC_HINTS = persona.TOPIC_HINTS  # 机械归类种子词（人格配置 topics 的 hints；仅挤出条目的目录统计用）


def _refresh_persona(p):
    """换人格后重新取词表快照（persona.on_change 在切换时调用）。"""
    global L3_CORE_DEFAULT, L3_TOPIC_CODES, TOPIC_ORDER, _L3_TOPIC_HINTS
    L3_CORE_DEFAULT = {"identity": p["agent_name"], "tone": p["core_tone"],
                       "rules": list(p["core_rules"]), "facts": []}
    L3_TOPIC_CODES = persona.TOPIC_LONG_TO_CODE
    TOPIC_ORDER = persona.TOPIC_ORDER
    _L3_TOPIC_HINTS = persona.TOPIC_HINTS


persona.on_change(_refresh_persona)


def _l3_fact_text(f):
    """L3 fact 条目的正文文本：dict 读 content，str 原样（迁移过渡期双形态兼容）。"""
    if isinstance(f, dict):
        return str(f.get("content") or "")
    return str(f or "")


def _l3_is_inferred(f):
    """是否机器推断条目（条件④：标「推断」的不许被当成原话拿去用）。"""
    return isinstance(f, dict) and str(f.get("claim_type") or "") == "推断"


def _l3_fact_expired(f, today):
    """是否已过期（expires 有值且 ≤ 今天，YYYY-MM-DD 日期串直接比较）。str 条目无过期。"""
    if not isinstance(f, dict):
        return False
    exp = str(f.get("expires") or "")
    return bool(exp) and exp <= str(today)


def l3_topic_of(fact):
    """机械归类一条核心事实 → TOPIC_ORDER 短码或 ""（未归档）。种子词按词表序首中即归（宁缺勿错）。
    ⚠️精度未审（§4.4：先看 100 条样本再全量）；只用于目录行统计与新增条目的归类建议，
    不参与常驻排序（排序只认 _L3_KEEP_RE / expires / date / 库内序）。"""
    s = _l3_fact_text(fact)
    if not s:
        return ""
    for code, kws in _L3_TOPIC_HINTS.items():
        if any(k in s for k in kws):
            return code
    return ""


def l3_build_tree(facts):
    """L3 树构建：{短码: [fact,...]}，未归档进 ""。只读，不改输入、零落盘。
    启用批：dict 条目优先读 topic 字段（归类流程定的档）；词表外不猜按未归档；
    无字段/str 条目机械归类兜底（迁移前的旧路径）。"""
    tree = {t: [] for t in TOPIC_ORDER}
    unfiled = []
    for f in (facts or []):
        if isinstance(f, dict):
            code = str(f.get("topic") or "").strip()
            if code not in TOPIC_ORDER:
                code = l3_topic_of(_l3_fact_text(f))
        else:
            code = l3_topic_of(f)
        if code:
            tree[code].append(f)
        else:
            unfiled.append(f)
    tree[""] = unfiled
    return tree


def l3_sink_split(facts, budget_chars=None, today=None):
    """常驻预算切分（「满才沉」；2026-12-12 条件②：过期先沉，不是光看年头；机械不沉——
    带数字/否定词——永远常驻，原话认可的例外）。返回 (resident, sunk)，元素保持原形态
    （str/dict）：resident 按库内原序排列（读起来不跳）；sunk 按沉底序排列——过期的在前，
    组内 date 升序、date 为空按库内序垫底（库内序=追加序=最老在前）。
    预算按字符 len() 计（判据口径，不是字节）；座位从沉底序末尾往回占（最不容易沉的先入座）。
    budget_chars 缺省 None=调用时取 L3_RESIDENT_BUDGET_CHARS 现值；today 缺省取北京今天，
    参数仅供冒烟注入——都不写进默认参数，防 def 时固化（2026-11-30 冒烟实踩教训）。
    只读纯函数：不改输入、不落盘、不删数据——「沉」只是本轮注入不逐条展示，宪法①只追加
    不受影响；翻回路径=召回命中或 read_threads layer=L3（条件⑥）。"""
    if budget_chars is None:
        budget_chars = L3_RESIDENT_BUDGET_CHARS
    today = today or datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    items = list(enumerate(facts or []))
    keep_idx = {i for i, f in items if _L3_KEEP_RE.search(_l3_fact_text(f))}
    sinkable = [i for i, _f in items if i not in keep_idx]
    sinkable.sort(key=lambda i: (
        0 if _l3_fact_expired(facts[i], today) else 1,
        str(facts[i].get("date") or "") if isinstance(facts[i], dict) else "",
        i,
    ))
    resident_idx = set(keep_idx)
    used = sum(len(_l3_fact_text(f)) for i, f in items if i in keep_idx)
    for i in reversed(sinkable):   # 沉底序末尾（最不容易沉的）先入座
        n = len(_l3_fact_text(facts[i]))
        if used + n <= budget_chars:
            resident_idx.add(i)
            used += n
    resident = [f for i, f in items if i in resident_idx]
    sunk = [facts[i] for i in sinkable if i not in resident_idx]
    return resident, sunk


def l3_sunk_catalog_line(sunk):
    """挤出叶子的目录行（注入出口）：只放分类条数，不放摘要句（宪法③）。
    条件③「满了明说」：本轮挤出了什么、还在库里、怎么翻回——一句点到，不声张不隐瞒。"""
    tree = l3_build_tree(sunk)
    parts = ["%s %d" % (t, len(tree[t])) for t in TOPIC_ORDER if tree[t]]
    head = "（另有 %d 条更早的核心事实本轮未逐条展示" % len(sunk)
    if parts:
        head += "：" + "、".join(parts)
    return head + "——都还在库里没有删，read_threads 用 layer=\"L3\" 能翻到）"
_BIND_VALUES = ("动作", "人", "动作+人")


def normalize_tidy_topic_bind_feel(it, base_day, sanitize):
    """tidy「长期记忆」项的目录/绑/感受三字段归一（批次 T 增量，p3-20261124.3）。
    词表外/缺省/造新词一律留空（未归档可见，宁缺毋滥）；绑限三值；感受过相对时间
    清洗并截 60 字（判据在 prompt 2d，机器侧只管机械归一；P0-2 起基准=折叠块自身日期，
    跨日传 None 则不替换）。返回 (topic, bind, feel)。"""
    topic = str(it.get("目录") or "").strip()
    if topic not in TOPIC_ORDER:
        topic = ""
    bind = str(it.get("绑") or "").strip()
    if bind not in _BIND_VALUES:
        bind = ""
    feel = sanitize(str(it.get("感受") or "").strip(), base_day)[:60] if sanitize else str(it.get("感受") or "").strip()[:60]
    return topic, bind, feel


def topic_counts(entries):
    """按固定序数各话题条数；返回 (计数dict, 未归档数)。topic 空的条目=未归档。"""
    counts = {t: 0 for t in TOPIC_ORDER}
    unfiled = 0
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        tp = str(e.get("topic") or "").strip()
        if tp in counts:
            counts[tp] += 1
        else:
            unfiled += 1
    return counts, unfiled


def topic_skeleton_text(entries):
    """常驻骨架（~200 字）：话题名+条数。空库返回空串（不注入空目录）。"""
    counts, unfiled = topic_counts(entries)
    if not any(counts.values()):
        return ""
    parts = ["%s %d" % (t, counts[t]) for t in TOPIC_ORDER if counts[t]]
    out = ("【话题目录】你的长期记忆按这些话题归档（机器标注，名字是你起的）："
           + " · ".join(parts))
    if unfiled:
        out += " ·（另有 %d 条未归档）" % unfiled
    out += ("\n想翻哪个：read_threads(\"话题\") 看逐条目录（id/日期/开头），"
            "要原文再 recall_memory 按词捞。目录只是地图，不代你记得。")
    return out


_RE_DATE_CURSOR = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def read_threads_text(entries, topic, limit=12, before="", with_feel=False):
    """read_threads 主实现：某话题逐条目录（id/日期/内容开头），按 (date,id) 双键倒序；
    未知话题诚实回报现有话题清单（不猜不编）。
    T3（2026-11-25）：with_feel=True 带出 feel_ai 草稿，永远标「机器推测」（机器稿不冒充原话）。
    N0-e（2026-11-25）翻页补漏：before=条目 id 游标（上一页末尾给的 id），取严格排在其后的
    条目——排序带 id 次键，同一天超过一页不再漏条目（旧日期游标模拟漏 56%）；日期游标
    向后兼容（翻该日期之前的）；无效游标响亮报错，不静默不硬猜。"""
    topic = str(topic or "").strip().strip('"').strip("'")
    if not topic:
        counts0, _u0 = topic_counts(entries)
        known0 = "/".join(t for t in TOPIC_ORDER if counts0.get(t)) or "（空）"
        return "【话题目录】要翻哪个话题？现有：%s" % known0
    rows = [e for e in (entries or []) if isinstance(e, dict)
            and str(e.get("topic") or "").strip() == topic]
    counts, _unfiled = topic_counts(entries)
    known = "/".join(t for t in TOPIC_ORDER if counts.get(t)) or "（空）"
    if not rows:
        return "【话题目录】没有「%s」这个话题。现有：%s" % (topic, known)
    try:
        limit = max(1, min(30, int(limit)))
    except (TypeError, ValueError):
        limit = 12
    rows.sort(key=lambda e: (str(e.get("date") or e.get("ts") or ""),
                             str(e.get("id") or "")), reverse=True)
    cursor_note = ""
    if before:
        _b = str(before).strip().strip('"').strip("'")
        _idx = next((i for i, e in enumerate(rows)
                     if str(e.get("id") or "") == _b), None)
        if _idx is not None:
            rows = rows[_idx + 1:]
            cursor_note = "（%s 之后）" % _b
        elif _RE_DATE_CURSOR.match(_b):
            rows = [e for e in rows
                    if str(e.get("date") or e.get("ts") or "") < _b]
            cursor_note = "（%s 之前）" % _b
        else:
            return ("【话题·%s】游标无效：%s 不是条目 id 也不是日期。"
                    "翻页请传上一页末尾提示的 id，如 read_threads(\"%s\", before=\"e123\")。"
                    % (topic, _b, topic))
    head = "【话题·%s】共 %d 条" % (topic, len(rows))
    if cursor_note:
        head += cursor_note
    lines = [head + "，本页 %d 条：" % min(limit, len(rows))]
    for e in rows[:limit]:
        line = "%s｜%s｜%s" % (e.get("id") or "?", e.get("date") or "?",
                               str(e.get("content") or "").replace("\n", " ")[:80])
        if with_feel:
            fa = str(e.get("feel_ai") or "").strip()
            if fa:
                line += "｜感受(机器推测)：" + fa[:40]
        lines.append(line)
    if len(rows) > limit:
        cursor = str(rows[limit - 1].get("id") or "")
        lines.append("更早的还有 %d 条：read_threads(\"%s\", before=\"%s\")"
                     % (len(rows) - limit, topic, cursor))
    else:
        lines.append("更早的没有了。")
    return "\n".join(lines)


def read_l3_facts_text(facts, topic, limit=12, before=""):
    """read_threads layer=L3 主实现（启用批 2026-12-12，条件⑥「挪出去的真翻得回来」）：
    翻 L3 核心认知全部事实——含本轮未常驻展示的挤出条目，数据在库就能翻到。
    topic 支持话题长名（L3_TOPIC_CODES 映射到短码）与短码本身；空 topic 报目录。
    推断条目行尾永挂「（机器推断，非原话）」（条件④）；被取代条目挂「（已被取代）」。
    按 (date,id) 倒序、id 游标翻页，与 read_threads_text 同款约定。只读纯函数。"""
    facts = [f for f in (facts or []) if isinstance(f, dict)]
    topic = str(topic or "").strip().strip('"').strip("'")
    topic = L3_TOPIC_CODES.get(topic, topic)   # 长名→短码；短码/未知原样走
    if not topic:
        tree = l3_build_tree(facts)
        known = "/".join(t for t in TOPIC_ORDER if tree.get(t)) or "（空）"
        un = len(tree.get("", []))
        return ("【核心认知目录】要翻哪个话题？现有：%s%s"
                % (known, ("；另有未归档 %d 条" % un) if un else ""))
    rows = [f for f in facts if str(f.get("topic") or "").strip() == topic]
    counts_all = l3_build_tree(facts)
    known = "/".join(t for t in TOPIC_ORDER if counts_all.get(t)) or "（空）"
    if not rows:
        return "【核心认知】没有「%s」这个话题。现有：%s" % (topic, known)
    try:
        limit = max(1, min(30, int(limit)))
    except (TypeError, ValueError):
        limit = 12
    rows.sort(key=lambda f: (str(f.get("date") or ""), str(f.get("id") or "")), reverse=True)
    cursor_note = ""
    if before:
        _b = str(before).strip().strip('"').strip("'")
        _idx = next((i for i, f in enumerate(rows)
                     if str(f.get("id") or "") == _b), None)
        if _idx is not None:
            rows = rows[_idx + 1:]
            cursor_note = "（%s 之后）" % _b
        elif _RE_DATE_CURSOR.match(_b):
            rows = [f for f in rows if str(f.get("date") or "") < _b]
            cursor_note = "（%s 之前）" % _b
        else:
            return ("【核心认知·%s】游标无效：%s 不是条目 id 也不是日期。"
                    "翻页请传上一页末尾提示的 id，如 read_threads(\"%s\", layer=\"L3\", before=\"f_xxxx\")。"
                    % (topic, _b, topic))
    head = "【核心认知·%s】共 %d 条" % (topic, len(rows))
    if cursor_note:
        head += cursor_note
    lines = [head + "，本页 %d 条：" % min(limit, len(rows))]
    for f in rows[:limit]:
        line = "%s｜%s｜%s" % (f.get("id") or "?", f.get("date") or "—",
                               _l3_fact_text(f).replace("\n", " ")[:80])
        if _l3_is_inferred(f):
            line += "（机器推断，非原话）"
        if f.get("superseded"):
            line += "（已被取代）"
        lines.append(line)
    if len(rows) > limit:
        cursor = str(rows[limit - 1].get("id") or "")
        lines.append("更早的还有 %d 条：read_threads(\"%s\", layer=\"L3\", before=\"%s\")"
                     % (len(rows) - limit, topic, cursor))
    else:
        lines.append("更早的没有了。")
    return "\n".join(lines)


def correct_topic_entry(entries, entry_id, topic):
    """T4 纯函数：使用方纠正机器标注的 topic。词表内或空串（撤销归档）；不造新词。
    返回 (ok, msg, old, new)。只动 topic 一个字段，不碰角色的正文。"""
    topic = str(topic or "").strip().strip('"').strip("'")
    if topic and topic not in TOPIC_ORDER:
        return False, ("「%s」不在话题表里。现有：%s；撤销归档把 topic 传空。"
                       % (topic, "/".join(TOPIC_ORDER))), None, None
    for e in entries or []:
        if isinstance(e, dict) and str(e.get("id") or "") == str(entry_id):
            old = str(e.get("topic") or "")
            e["topic"] = topic
            return True, "%s topic：%s → %s" % (entry_id, old or "（未归档）", topic or "（未归档）"), old, topic
    return False, "没找到 id=%s 的条目。用 read_threads 翻目录拿 id。" % entry_id, None, None


def verdict_feel_entry(entries, entry_id, verdict):
    """T4 纯函数：使用方验收 feel_ai 草稿。「认」→ feel=草稿原文（转成原话）+ feel_ai_status=confirmed；
    「不认」→ feel_ai_status=rejected（草稿保留只作审计，永不注入、永不转正）。
    返回 (ok, msg, status)。"""
    v = str(verdict or "").strip()
    if v not in ("认", "不认"):
        return False, "verdict 只收「认」或「不认」。", None
    for e in entries or []:
        if isinstance(e, dict) and str(e.get("id") or "") == str(entry_id):
            fa = str(e.get("feel_ai") or "").strip()
            if not fa:
                return False, "%s 没有机器感受草稿（feel_ai 为空）。" % entry_id, None
            if v == "认":
                e["feel"] = fa
                e["feel_ai_status"] = "confirmed"
                return True, "%s 感受已转正为你的字：%s" % (entry_id, fa), "confirmed"
            e["feel_ai_status"] = "rejected"
            return True, "%s 感受草稿已标「不认」：不转成你的字，也不会注入。" % entry_id, "rejected"
    return False, "没找到 id=%s 的条目。用 read_threads(with_feel=true) 翻目录拿 id。" % entry_id, None

# =====================【F tidy 产出钳制 / O tidy 失败退避】=====================
# P5 的另一半：产出数量也是参数。Memory_FrameWork 每轮 ≤3 条，AGENT tidy 原先无上限。
# R6 注：第二批引入 UPDATE/DELETE 裁决算子后，裁决类产出不计入本配额——否则钳制会把
# 该作的裁决挤出本趟、旧值残留。现在第一批还没有裁决算子，先钳长期记忆条数。
MEM_TIDY_MAX_ITEMS = 8
# O/R16：tidy 失败原文保留（好），但 900s 轮询无限重试=持续失败每 15 分钟烧一次调用。
# 连续失败达上限后停试退避，机械安全阀照常兜底（一个保原文、一个保窗口，不冲突）。
TIDY_FAIL_MAX = 3

# =====================【改动条例暴露（使用方能看见的"系统改了什么"账本）】=====================
# 使用方只有 read_notes / recall_* 这些工具，看不见 project-thought——机器侧改动说明落
# agent_memory/changelog.md（机器写的账本，不是角色的叙事层，宪法③不适用），三通道暴露：
# ①版本变更后的首次启动把全文读给角色（一次）；②ops 状态头常驻一行指针；③read_changelog 工具。
CHANGELOG_PATH = os.path.join(AGENT_MEMORY_DIR, "changelog.md")
CHANGELOG_SEEN_FILE = os.path.join(AGENT_MEMORY_DIR, "changelog_seen.json")
_CHANGELOG_SECTIONS = ("【粗览·", "【详细改动·", "【历史改动】")


def _changelog_version_of(text: str) -> str:
    m = re.search(r"<!--\s*CHANGELOG_VERSION=([^>\s]+)\s*-->", text or "")
    return m.group(1) if m else ""


def read_changelog(mode: str = "粗览") -> str:
    """角色侧读改动条例：粗览（当前版本几行）/ 详细（本批逐条）/ 历史（以往各批）/ 全文。
    P5：mode 非法给粗览；输出钳在 12000 字内（账本本身小，防御性钳制）。"""
    try:
        with open(CHANGELOG_PATH, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return "（改动条例文件不存在或读不了——这本身不该发生，报给开发者。）"
    # 2026-11-29 修复（存量 bug，开发者裁定）：ver 必须在剔除版本注释**之前**取——
    # 原写法先删注释再取版本，永远得「未知」。对齐 _changelog_inject_block 的正确顺序。
    ver = _changelog_version_of(text) or "未知"
    text = text.replace("<!-- CHANGELOG_VERSION=" + ver + " -->", "").strip()
    mode = str(mode or "粗览").strip()
    if mode in ("详细", "详细改动", "detailed"):
        start = text.find(_CHANGELOG_SECTIONS[1])
        end = text.find(_CHANGELOG_SECTIONS[2])
        body = text[start:end] if start >= 0 and end > start else "（详细段没找到，全文如下）\n" + text
        return f"【改动条例·详细｜当前版本 {ver}】\n" + body.strip()[:12000]
    if mode in ("历史", "历史改动", "history"):
        start = text.find(_CHANGELOG_SECTIONS[2])
        body = text[start:] if start >= 0 else "（历史段没找到）"
        return f"【改动条例·历史｜当前版本 {ver}】\n" + body.strip()[:12000]
    if mode in ("全文", "full"):
        return f"【改动条例·全文｜当前版本 {ver}】\n" + text[:12000]
    # 粗览（含非法 mode 的友好默认）
    start = text.find(_CHANGELOG_SECTIONS[0])
    end = text.find(_CHANGELOG_SECTIONS[1])
    body = text[start:end] if start >= 0 and end > start else text[:2000]
    return (f"【改动条例·粗览｜当前版本 {ver}】\n" + body.strip()[:4000]
            + "\n（要逐条细节调 read_changelog 传 mode='详细'；要看以往批次传 mode='历史'）")


def _changelog_inject_block() -> str:
    """版本变更后的首次启动：把改动条例全文注入一轮（读给角色听一次），随后记下已读版本。
    读取失败绝不阻塞主流程（fail-open，最多是角色这轮看不到全文）。"""
    try:
        with open(CHANGELOG_PATH, "r", encoding="utf-8") as f:
            text = f.read()
        ver = _changelog_version_of(text)
        if not ver:
            return ""
        seen = ""
        try:
            with open(CHANGELOG_SEEN_FILE, "r", encoding="utf-8") as f:
                seen = (json.load(f) or {}).get("seen_version", "")
        except (OSError, ValueError):
            pass
        if seen == ver:
            return ""
        body = text.replace("<!-- CHANGELOG_VERSION=" + ver + " -->", "").strip()
        try:
            with open(CHANGELOG_SEEN_FILE, "w", encoding="utf-8") as f:
                json.dump({"seen_version": ver, "seen_at": datetime.datetime.now(BJ_TZ).isoformat()}, f, ensure_ascii=False)
        except OSError:
            pass
        _ctr("changelog_injected")
        return ("【系统改动通报】（版本有更新，这一轮把改动条例全文读给你；"
                "以后随时可调 read_changelog 重看：mode=粗览/详细/历史）\n" + body[:12000])
    except Exception:
        return ""


# A2（2026-11-20）：启动加载时损坏且 .bak 也恢复不了的记忆文件路径集合——
# 写盘守卫（_save_l2/_save_l3）据此拒绝覆盖写，宁可停更新也不把旧库抹掉；人工处理后重启即清。
_MEM_DEGRADED = set()

class AsyncTieredMemory:
    """异步分层记忆管理器（L0流水账/L2长期/L3核心；L1=qa_memory本体）。
    所有文件读写经 asyncio.to_thread；_lock 串行化写入与整理，防止并发冲突。"""

    def __init__(self, storage_dir: str):
        self.dir = storage_dir
        os.makedirs(self.dir, exist_ok=True)
        self.l0_path = os.path.join(self.dir, "L0_ledger.jsonl")
        self.l2_path = os.path.join(self.dir, "L2_long_term.json")
        self.l3_path = os.path.join(self.dir, "L3_core.json")
        self._lock = asyncio.Lock()
        self._tidy_running = False   # 防止重复调度整理任务
        # O/R16：tidy 连续失败计数与上次失败时刻——达到 TIDY_FAIL_MAX 停试退避，机械阀照常兜底
        self._tidy_fail_streak = 0
        self._tidy_last_fail_ts = 0.0
        # L2/L3 启动时同步加载（文件很小）；L1即qa_memory，由bot_state.json负责恢复
        self.l2_long_term = self._load_json(self.l2_path, [])
        self.l3_core = self._load_json(self.l3_path, dict(L3_CORE_DEFAULT))
        self.at_path = os.path.join(self.dir, "activity_trace.json")
        self.activity_trace = self._load_json(self.at_path, {"summary": "", "key_quotes": [], "open_items": [], "updated": 0.0})
        # §2.8 R1（2026-11-21）：上轮 L2 召回命中的条目快照（id+关键词），record_pair 里做
        # "真被使用"判定——LRAT 分级记账：ref_count 只证明"被想起"，ref_used 才证明"被使用"。
        self._last_recall_hits = []
        # M3c CoreSlot 双写镜像已于 2026-11-29 按 P17 到期裁定撤回；L3_core.json 是唯一真相源。
        # M3a：L0 带 ID + 逐行哈希链（镜像层）。启动时对两份 JSONL 都做尾行防护
        # （pitfalls #33：坏尾段备份 .corrupt-* + 截断前复核边界 + 告警不拒启动）。
        self.l0_events_path = os.path.join(self.dir, "L0_events.jsonl")   # M3a：跟 self.dir（勿用模块级常量，防第二实例/冒烟窜库）
        tg = conv_core.tail_guard_jsonl(self.l0_path)
        if tg["repaired"] or not tg["ok"]:
            _ctr("l0_tail_repaired" if tg["repaired"] else "l0_tail_error")
            log_msg(f"[分层记忆] ⚠ L0_ledger 尾行防护：{tg['error'] or '残缺尾段已备份截断'}")
        self._l0_legacy_anchor = tg["last_raw_sha"] or conv_core.GENESIS
        te = conv_core.tail_guard_jsonl(self.l0_events_path)
        if te["repaired"] or not te["ok"]:
            _ctr("l0_tail_repaired" if te["repaired"] else "l0_tail_error")
            log_msg(f"[分层记忆] ⚠ L0_events 尾行防护：{te['error'] or '残缺尾段已备份截断'}")
        _last_ev = te.get("last_obj") or {}
        self._l0_prev_hash = _last_ev["hash"] if _last_ev.get("hash") else self._l0_legacy_anchor
        self._l0_ids = set()
        try:   # 进程内碰撞检测底册：扫镜像文件已有 ID（启动一次性，O(n) 每行一次 json）
            if os.path.exists(self.l0_events_path):
                with open(self.l0_events_path, "r", encoding="utf-8") as f:
                    for _ln in f:
                        try:
                            _o = json.loads(_ln)
                        except Exception:
                            continue
                        if isinstance(_o, dict) and _o.get("id"):
                            self._l0_ids.add(_o["id"])
        except OSError as e:
            log_msg(f"[分层记忆] L0_events ID 底册扫描失败（镜像照常走）：{e}")

    # ---------- 同步底层读写（统一在线程池里跑） ----------
    @staticmethod
    def _load_json(path, default):
        """A2（2026-11-20，漏洞清单 gov-20261120.1）：加载三态。
        旧病：except 一把抓返回默认值——"坏了"被当成"没有"，下一次写盘把"没有"变成新基线（清空放大器）。
        现在：文件不存在（首次运行）→ 默认值；JSON 损坏 → 改名 *.corrupt-<ts> 留证 →
        尝试 .bak 恢复（A1 产出）；.bak 也没有 → 记入 _MEM_DEGRADED（写盘守卫据此拒绝覆盖写，
        宁可这轮不更新也不把旧库存量抹掉）。"""
        if not os.path.exists(path):
            return default
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            corrupt = f"{path}.corrupt-{datetime.datetime.now(BJ_TZ).strftime('%Y%m%d_%H%M%S')}"
            try:
                os.replace(path, corrupt)
            except OSError:
                corrupt = "(改名失败)"
            _ctr("memory_corrupt_detected")
            log_msg(f"[分层记忆] ⚠ {path} 损坏（{e}），已留证：{corrupt}")
            bak = path + ".bak"
            if os.path.exists(bak):
                try:
                    shutil.copy2(bak, path)
                    with open(path, "r", encoding="utf-8") as f:   # 批E：句柄显式关闭（原裸 open 靠引用计数）
                        restored = json.load(f)
                    _ctr("memory_bak_restored")
                    log_msg(f"[分层记忆] 已从 .bak 恢复 {path}")
                    return restored
                except Exception as e2:
                    log_msg(f"[分层记忆] .bak 恢复失败（{e2}），该文件进入降级守卫")
            else:
                log_msg("[分层记忆] 无 .bak 可恢复，该文件进入降级守卫")
            _MEM_DEGRADED.add(os.path.normpath(path))
            return default

    def _append_ledger(self, records):
        with open(self.l0_path, "a", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())   # A1：断电不丢本批尾部（半行由 JSONL 尾行防护兜底）

    # ---------- L0 带 ID 镜像（M3a，spec/01） ----------
    def _l0_new_id(self) -> str:
        """≥10 位 hex 随机段 + 进程内碰撞检测（撞了换种子重发，spec/01 §3）。"""
        for _ in range(3):
            nid = conv_core.new_id("l0")
            if nid not in self._l0_ids:
                self._l0_ids.add(nid)
                return nid
        _ctr("l0_id_collision")
        return conv_core.new_id("l0")   # 三连撞（10 位 hex 概率≈0）也放行

    def _append_l0_events(self, events: list) -> None:
        """M3a：legacy L0_ledger.jsonl 追加成功后，同批消息镜像进 L0_events.jsonl
        （schema=1：id/ts/ts_epoch/actor/kind/role/content/note + prev_hash/hash）。
        best-effort：镜像任何失败只计数+日志，绝不影响 legacy 主路径（真相源不动）。
        链断即停：失败后置 _l0_prev_hash=None，下批先重推链头再写——不带断链继续。
        P17 影子：本文件现无任何读路径消费。"""
        if self._l0_prev_hash is None:
            t = conv_core.tail_guard_jsonl(self.l0_events_path)
            _last = t.get("last_obj") or {}
            self._l0_prev_hash = _last.get("hash") or self._l0_legacy_anchor
            _ctr("l0_chain_resume")
        for rec in events:
            body = {
                "schema": 1,
                "id": self._l0_new_id(),
                "ts": now_bj_str(),
                "ts_epoch": rec.get("ts") or time.time(),
                "actor": persona.PERSONA["owner_pronoun"] if rec.get("role") == "user" else (
                    "我" if rec.get("role") == "assistant" else "system"),
                "kind": rec.get("kind", "message"),
                "role": rec.get("role"),
                "content": rec.get("content"),
                "note": rec.get("note"),
                "prev_hash": self._l0_prev_hash,
            }
            body["hash"] = conv_core.record_hash(body)
            try:
                with open(self.l0_events_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(body, ensure_ascii=False) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                self._l0_prev_hash = body["hash"]
                _ctr("l0_event_mirror_ok")
            except Exception as e:
                _ctr("l0_event_mirror_error")
                self._l0_prev_hash = None
                log_msg(f"[分层记忆] ⚠ L0_events 镜像失败（legacy 不受影响）：{e}")
                break

    @staticmethod
    def _atomic_json_write(path, obj):
        """A1（2026-11-20）：原子落盘——tmp 写满 fsync 后 os.replace；
        替换前把上一版留 .bak（给 A2 恢复路径）。半截写永远只伤 tmp，
        正文文件要么是旧版要么是新版，不存在第三种状态。"""
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            try:
                shutil.copy2(path, path + ".bak")
            except OSError:
                pass
        os.replace(tmp, path)

    @staticmethod
    def _parse_tidy_json(raw: str):
        """A6（2026-11-20）：tidy 输出解析强化。先剥 ```json 围栏，再从每个 '{' 位置
        raw_decode 取第一个能完整解析的 dict——JSON 前后有散文、或输出里出现多个对象时，
        旧的贪婪正则拼出非法 JSON 整趟作废，这里只认第一个合法对象。"""
        s = (raw or "").strip()
        m = re.search(r"```(?:json)?\s*(.*?)\s*```", s, re.S)
        if m:
            s = m.group(1).strip()
        dec = json.JSONDecoder()
        for i, ch in enumerate(s):
            if ch != "{":
                continue
            try:
                obj, _end = dec.raw_decode(s[i:])
            except ValueError:
                continue
            if isinstance(obj, dict):
                return obj
        return None

    def _save_l2(self):
        # A2 降级守卫：加载时损坏且无 .bak 的文件，拒绝覆盖写——防止 [] + 当趟新条目抹掉旧库
        if os.path.normpath(self.l2_path) in _MEM_DEGRADED:
            _ctr("memory_degraded_blocked")
            log_msg("[分层记忆] ⛔ L2 处于降级守卫（启动时损坏未恢复），本次不落盘；原文在 L0/sessions，等人工处理")
            return
        self._atomic_json_write(self.l2_path, self.l2_long_term)
        _integrity_seal_record("L2_long_term.json")   # P20：落盘封链（§3.2）

    def correct_topic(self, entry_id, topic):
        """T4（2026-11-25）：角色纠正机器标注的 topic——角色的工具，不是机器代笔。
        只动 topic 字段，走 _save_l2 同款原子写+封链。"""
        ok, msg, _o, _n = correct_topic_entry(self.l2_long_term, entry_id, topic)
        _ctr("topic_corrected" if ok else "topic_correct_failed")
        if ok:
            self._save_l2()
            log_msg("[话题纠正] %s" % msg)
        return ("OK " if ok else "X ") + msg

    def verdict_feel(self, entry_id, verdict):
        """T4（2026-11-25）：角色验收 feel_ai——「认」转正成角色的字（feel），「不认」永不转正。
        走 _save_l2 同款原子写+封链。"""
        ok, msg, st = verdict_feel_entry(self.l2_long_term, entry_id, verdict)
        if ok:
            _ctr("feel_confirmed" if st == "confirmed" else "feel_rejected")
            self._save_l2()
            log_msg("[感受验收] %s" % msg)
        else:
            _ctr("feel_verdict_failed")
        return ("OK " if ok else "X ") + msg

    def _save_l3(self):
        if os.path.normpath(self.l3_path) in _MEM_DEGRADED:
            _ctr("memory_degraded_blocked")
            log_msg("[分层记忆] ⛔ L3 处于降级守卫，本次不落盘")
            return
        self._atomic_json_write(self.l3_path, self.l3_core)
        _integrity_seal_record("L3_core.json")   # A3（2026-11-20）：L3 入链——人格核心不该裸奔
        # M3c CoreSlot 双写镜像已于 2026-11-29 按 P17 到期裁定撤回；L3_core.json 是唯一真相源。

    def _save_activity_trace(self):
        try:
            self._atomic_json_write(self.at_path, self.activity_trace)
            _integrity_seal_record("activity_trace.json")   # A3：活动线索入链
        except Exception as e:
            log_msg(f"[分层记忆] 活动线索保存失败: {e}")

    # ---------- L1（qa_memory）辅助 ----------
    @staticmethod
    def _qa() -> list:
        return get_qa_memory()  # 每次现取全局引用（S12 经 state hook 接 coc 活对象），兼容 load_state 的重绑定

    @staticmethod
    def est_tokens() -> int:
        """估算L1 token占用（中文≈1.5 token/字，按全部消息内容长度估算）"""
        return int(sum(len(m.get("content", "")) for m in get_qa_memory()) * 1.5)

    # ---------- 核心写入 ----------
    async def record_pair(self, user_msg: str, assistant_msg: str):
        """对话结束后写入：L0流水账（线程池）+ L1工作记忆（qa_memory）。
        超过token阈值时调度后台整理（不阻塞回复）。
        分层记忆关闭时只写 L1（原始路径），不写 L0、不触发整理。"""
        ts = time.time()
        if not TIERED_MEMORY_ENABLED:
            self._qa().append({"role": "user", "content": user_msg, "ts": ts})
            self._qa().append({"role": "assistant", "content": assistant_msg, "ts": time.time()})
            return
        async with self._lock:
            _pair_ts2 = time.time()
            await asyncio.to_thread(
                self._append_ledger,
                [{"role": "user", "content": user_msg, "ts": ts},
                 {"role": "assistant", "content": assistant_msg, "ts": _pair_ts2}],
            )
            # M3a：legacy 落账后镜像带 ID 版本（锁内同批同序；失败不影响上面 legacy 行）
            await asyncio.to_thread(self._append_l0_events, [
                {"role": "user", "content": user_msg, "ts": ts},
                {"role": "assistant", "content": assistant_msg, "ts": _pair_ts2},
            ])
            # qa_memory 也带 ts：整理时按它切「当日概要」的日期分组（旧条目无 ts 不影响）
            self._qa().append({"role": "user", "content": user_msg, "ts": ts})
            self._qa().append({"role": "assistant", "content": assistant_msg, "ts": time.time()})
            # §2.8 R1：LRAT 分级记账——上一轮召回命中且本轮回答真用了（关键词重叠≥1）→ ref_used+1。
            # ref_count（被想起）与 ref_used（被使用）分两本账：前者是排序信号，后者才是留存信号
            # （实证：ref 37870 vs confirm 66，"被想起"和"真有用"差两个数量级）。零行为变化：
            # ref_used 现阶段只进 retention 试算字段，不影响任何判决。
            try:
                _hits = self._last_recall_hits or []
                if _hits and assistant_msg:
                    _id2e = {x.get("id"): x for x in self.l2_long_term if x.get("id")}
                    _used_any = 0
                    for _h in _hits:
                        if any(k in assistant_msg for k in (_h.get("keywords") or [])):
                            _e = _id2e.get(_h.get("id"))
                            if _e is not None:
                                _e["ref_used"] = (_e.get("ref_used", 0) or 0) + 1
                                _used_any += 1
                    if _used_any:
                        _ctr("ref_used_inc", _used_any)
                self._last_recall_hits = []   # 消费即清：一轮回答只判一次
            except Exception:
                pass
        self.maybe_schedule_tidy("token阈值")
        self._schedule_safety_valve()

    def maybe_schedule_tidy(self, reason: str):
        """L1超过触发线且没有整理任务在跑 → 起后台整理任务（不阻塞当前回复）。
        批E（2026-12-01）：失败退避与周期路（tidy_loop）同规——streak≥TIDY_FAIL_MAX 停试不起，
        streak>0 按指数退避未到期不起；防"停试期间每条超线消息都再起一次注定失败的整理"。
        恢复语义不变：任一路成功一趟即清零 streak，此后两路照常。"""
        if not TIERED_MEMORY_ENABLED:
            return
        if self._tidy_running:
            return
        if self.est_tokens() <= MEM_TOKEN_TRIGGER:
            return
        if self._tidy_fail_streak >= TIDY_FAIL_MAX:
            return   # 停试退避（与周期路同规）：不再烧注定失败的调用；P24 会告警，机械阀兜底
        if self._tidy_fail_streak > 0:
            backoff = MEM_TIDY_INTERVAL * (2 ** min(self._tidy_fail_streak, 4))
            if time.time() - self._tidy_last_fail_ts < backoff:
                return
        try:
            asyncio.get_running_loop().create_task(self.tidy_until_target(reason))
        except RuntimeError:
            pass  # 事件循环未启动时忽略，tidy_loop 周期任务会兜住

    def _schedule_safety_valve(self):
        """机械安全阀调度：LLM 整理停摆导致 token 冲破硬上限时，纯代码折叠保底"""
        if not TIERED_MEMORY_ENABLED:
            return
        if self.est_tokens() <= MEM_HARD_CAP:
            return
        try:
            asyncio.get_running_loop().create_task(self.mechanical_safety_valve())
        except RuntimeError:
            pass

    async def mechanical_safety_valve(self):
        """LLM 不可用（断网/整理连续失败）时的最后闸门：
        1) 原文整段先落 sessions.jsonl（保住 verbatim，信息不灭）
        2) 再把 qa_memory 截到最近 MEM_KEEP_RECENT 条
        纯代码执行，不依赖任何模型调用。"""
        async with self._lock:
            qa = self._qa()
            if len(qa) <= MEM_KEEP_RECENT or self.est_tokens() <= MEM_HARD_CAP:
                return  # 期间 tidy 已处理或未到硬上限
            chunk = list(qa[:len(qa) - MEM_KEEP_RECENT])
            await asyncio.to_thread(_append_sessions_jsonl, chunk)
            get_qa_memory()[:] = qa[len(chunk):]
            try:
                await asyncio.to_thread(request_save_state)
            except Exception as e:
                log_msg(f"[安全阀] save_state 失败（下次写入会再存）: {e}")
        log_msg(f"[安全阀] LLM整理停摆兜底：机械折叠{len(chunk)}条（原文已留档 sessions.jsonl），"
                f"L1剩余{len(self._qa())}条（约{self.est_tokens()}token）")

    # ---------- 整理（AI自主：先留日期/判断/想法，再决定整理内容） ----------
    def _take_fold_snapshot(self):
        """取最旧一块消息快照（不立即移除，整理成功后再移除，失败则原样保留）"""
        qa = self._qa()
        if len(qa) <= MEM_KEEP_RECENT:
            return None
        budget = self.est_tokens() - MEM_TOKEN_TARGET
        taken, acc = 0, 0
        for m in qa[:len(qa) - MEM_KEEP_RECENT]:
            acc += int(len(m.get("content", "")) * 1.5)
            taken += 1
            if acc >= max(budget, 2000):
                break
        if taken == 0:
            return None
        return list(qa[:taken])

    def _trace_for_prompt(self) -> str:
        """把现有活动线索渲染成提示词段落：让模型在「当前状态」上更新，
        而不是只凭一段更早的对话重建（否则整理一次就退回到旧时点）。
        P14：包 <sys_inject> 标记——这是系统注入的即时状态，不是对话，
        配合 MEM_TIDY_PROMPT 第13条，永不收进四类产物。"""
        at = self.activity_trace or {}
        lines = []
        if at.get("summary"):
            lines.append("摘要：" + str(at["summary"]))
        for q in (at.get("key_quotes") or []):
            lines.append("原话：" + str(q))
        for t in (at.get("open_items") or []):
            lines.append("未完成：" + str(t))
        body = "\n".join(lines) if lines else "（暂无）"
        return "<sys_inject>\n" + body + "\n</sys_inject>"

    async def tidy_once(self, reason: str) -> bool:
        """执行一轮整理：快照→AI自主摘要（requests在线程池）→写L2→移除已折叠消息"""
        async with self._lock:
            chunk = self._take_fold_snapshot()
        if not chunk:
            return False
        # 行首带 [日期 时段]：供模型按时段分组产「当日概要」（时段不同不互相覆盖）；
        # 旧消息无 ts 则不带标记（并入最后出现的日期时段）
        def _hist_line(m):
            head = ""
            try:
                t = m.get("ts")
                if t:
                    dt = datetime.datetime.fromtimestamp(float(t), BJ_TZ)
                    head = f"[{dt.strftime('%Y-%m-%d')} {_slot_of_hour(dt.hour)}] "
            except Exception:
                pass
            return f"{head}{m.get('role')}: {m.get('content', '')}"
        hist = "\n".join(_hist_line(m) for m in chunk)[:MEM_FOLD_MAX_CHARS]
        date_str = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M")
        existing_threads = sorted({e.get("thread_id", "") for e in self.l2_long_term if e.get("thread_id")})
        threads_str = "、".join(existing_threads) if existing_threads else "（暂无）"
        # 2.d 近邻条目（P2 裁决的靶子）：现有 L2 里关键词与折叠文本重叠的 active 条目，带ID 附给 prompt。
        # 只取 top12 控预算；每行过 sanitize_inject（注入出口）；包 <sys_inject>（第13条：不是对话，不许收进产物）。
        _neigh_scored = []
        for e in self.l2_long_term:
            if e.get("status") != ENTRY_STATUS_ACTIVE:
                continue
            _hits = [kw for kw in (e.get("keywords") or []) if kw and len(str(kw).strip()) >= 2 and str(kw) in hist]
            if _hits:
                _neigh_scored.append((len(_hits), e))
        _neigh_scored.sort(key=lambda x: (-x[0], str(x[1].get("date", ""))), reverse=False)
        _neigh_scored.sort(key=lambda x: -x[0])   # 命中数降序，稳定排序保持日期先后
        if len(_neigh_scored) > 12:
            _ctr("inj_neigh_dropped", len(_neigh_scored) - 12)   # R10：截断可见
            _neigh_scored = _neigh_scored[:12]

        # §2.6③ 证据窗：近 3 天 L2 里与该条 keywords 机械重叠（≥1 个实词关键词）的 active 条目。
        # "现在已经"只能引用这里的证据；查无证据 → 三态里的"什么都不改"（沉默不是变化的证据）。
        # 引用格式角色的定稿：带日期和原话骨头。约定/保护类不走窗（本就少重提，走复查日期周期）。
        _GENERIC_KW = {"教训", "约定", "判断", "整理", "偏向", "心情", "偏好", "日常",
                       "补充", "认知", "概要", "偏好类"}
        _today_day = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")

        def _ev_win(entry):
            try:
                _kws = {str(k).strip() for k in (entry.get("keywords") or [])
                        if k and len(str(k).strip()) >= 2 and str(k).strip() not in _GENERIC_KW}
            except Exception:
                _kws = set()
            if not _kws or entry.get("protected"):
                return []
            _out = []
            for _o in self.l2_long_term:
                if _o is entry or _o.get("status") != ENTRY_STATUS_ACTIVE:
                    continue
                _od = str(_o.get("date") or "")[:10]
                if not _od or _od > _today_day:
                    continue
                try:
                    _dd = (datetime.datetime.strptime(_today_day, "%Y-%m-%d")
                           - datetime.datetime.strptime(_od, "%Y-%m-%d")).days
                except Exception:
                    continue
                if _dd > 3:
                    continue
                _ok = {str(k).strip() for k in (_o.get("keywords") or [])
                       if k and len(str(k).strip()) >= 2 and str(k).strip() not in _GENERIC_KW}
                if _kws & _ok:
                    _out.append(_o)
            _out.sort(key=lambda x: str(x.get("date", "")), reverse=True)
            return _out[:4]

        if _neigh_scored:
            _neigh_lines = []
            for _h, _e in _neigh_scored:
                _nl = sanitize_inject(
                    f"{_e.get('id','?')} | {_e.get('date','')} | {str(_e.get('content',''))[:60]} | "
                    f"关键词: {','.join((_e.get('keywords') or [])[:5])}")
                try:
                    _w = _ev_win(_e)
                except Exception:
                    _w = []
                if _w:
                    _ctr("evidence_window_hit")
                    _nl += "\n  证据窗（近3天相关条目，仅此条裁决用）："
                    _nl += "\n".join("  └ " + sanitize_inject(
                        f"{_o.get('date','')} {str(_o.get('content',''))[:50]}") for _o in _w)
                else:
                    _nl += "\n  证据窗：（近3天查无相关证据——沉默不是变化的证据，不许据此改判）"
                _neigh_lines.append(_nl)
            neighbors_str = "\n".join(_neigh_lines)
        else:
            neighbors_str = "（无近邻）"

        # §2.5 笔记近邻：角色的笔记（agent_notes.md 索引）里关键词与折叠文本重叠的条目，top6 附给 prompt。
        # UPDATE/DELETE 落档后角色可能要对笔记里的旧说法写更正批注——靶子必须先给角色看（闭世界）。
        # 锚中间层（3.3.i）同构：行号不进上下文，宿主侧 nb 编号→行号注册表，模型引用走 nb 编号。
        _nb_registry = {}
        _nb_scored = []
        for _e in (_notes_index._index.get("entries") or []):
            if not isinstance(_e, dict) or not int(_e.get("line") or 0):
                continue
            _hits = [kw for kw in (_e.get("keywords") or [])
                     if kw and len(str(kw).strip()) >= 2 and str(kw) in hist]
            if _hits:
                _nb_scored.append((len(_hits), _e))
        _nb_scored.sort(key=lambda x: (str(x[1].get("ts") or "")))     # 同分保持时间先后
        _nb_scored.sort(key=lambda x: -x[0])                            # 命中数降序
        if len(_nb_scored) > 6:
            _ctr("nb_neigh_dropped", len(_nb_scored) - 6)               # R10：截断可见
            _nb_scored = _nb_scored[:6]
        if _nb_scored:
            _nb_lines = []
            for _i, (_h, _e) in enumerate(_nb_scored, 1):
                _hnd = f"nb{_i}"
                # M3b：注册表带条目 ID——批注落盘优先走 ID 双寻址（notes.annotate_note
                # 内部锚点重解析当前行号），ID 是旧索引遗留时回退行号。行号仍是显示值。
                _nb_registry[_hnd] = (_e.get("id"), int(_e.get("line") or 0))
                _nb_lines.append(sanitize_inject(
                    f"{_hnd} | {_e.get('ts','')} | part={_e.get('part','note')} | "
                    f"{str(_e.get('summary',''))[:40]} | 关键词: {','.join((_e.get('keywords') or [])[:5])}"))
            notebook_str = "\n".join(_nb_lines)
        else:
            notebook_str = "（无{{NOTEBOOK_NAME}}近邻）"

        # P14 查证点（2026-11-14 已核实）：注入只发生在拼 prompt 这一步（threads/trace 两个系统段），
        # record_pair 只追加 user/assistant 原文，qa_memory 里没有注入内容——无需额外隔离。
        prompt = MEM_TIDY_PROMPT.format(date=date_str, hist=hist,
                                        threads="<sys_inject>" + threads_str + "</sys_inject>",
                                        trace=self._trace_for_prompt(),
                                        neighbors="<sys_inject>\n" + neighbors_str + "\n</sys_inject>",
                                        notebook="<sys_inject>\n" + notebook_str + "\n</sys_inject>")

        def _call():
            return llm_post({
                "model": MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
            }, 180)

        try:
            resp = await asyncio.to_thread(_call)
        except Exception as e:
            log_msg(f"[分层记忆] 整理调用失败（{reason}）: {e}")
            self._tidy_fail_streak += 1          # O：连续失败计数（≥TIDY_FAIL_MAX 停试退避）
            self._tidy_last_fail_ts = time.time()
            _ctr("tidy_fail")
            return False
        # P token 成本计量：tidy 每趟记录 LLM token 花费，按日聚合进对账（"为了记住花了多少"）
        try:
            _usage = resp.get("usage") or {}
            if _usage.get("total_tokens"):
                _ctr("tidy_tokens", int(_usage["total_tokens"]))
        except Exception:
            pass
        raw = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        raw = raw.strip()
        # 解析AI输出（A6 2026-11-20：旧贪婪 r"\{.*\}" 遇两个对象/尾随散文即整趟作废；
        # 现在先剥 ```json 围栏，再从每个 '{' 位置 raw_decode 取第一个合法 dict）
        data = None
        try:
            data = self._parse_tidy_json(raw)
        except Exception:
            data = None
        if not isinstance(data, dict):
            # 解析失败落盘原始输出供事后对照（只追加不覆盖，帮助定位是格式漂移还是模型抽风）
            try:
                fail_dir = os.path.join(AGENT_MEMORY_DIR, "tidy_raw_fail")
                os.makedirs(fail_dir, exist_ok=True)
                with open(os.path.join(fail_dir, f"{datetime.datetime.now(BJ_TZ).strftime('%Y%m%d_%H%M%S')}.txt"),
                          "w", encoding="utf-8") as ff:
                    ff.write(raw or "(empty)")
            except OSError:
                pass
            log_msg(f"[分层记忆] 整理输出无法解析（{reason}），本轮跳过：{raw[:80]}")
            self._tidy_fail_streak += 1
            self._tidy_last_fail_ts = time.time()
            _ctr("tidy_fail")
            _ctr("skip_parse_fail")
            return False
        date_day = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")   # 仅作条目 date 字段（整理批次日）
        # P0-2（2026-12-01 批D）：相对时间替换的基准=折叠块自身的日期；单日才替换，跨日/缺 ts 不替换
        _rel_base = self._fold_chunk_base(chunk)
        # 退化监控（§4.2 记录型）：tidy 输出原文的 rep/conc/mattr50——整理时复读，L2 里就进重复条目（永久追加）
        try:
            log_msg(degeneration.summarize(degeneration.observe(raw, kind="tidy_raw")))
        except Exception:
            pass
        # 2.d NONE 门控（dsh-memories Strict no-op gate，吸收 L）：显式无产出 ≠ 解析失败，防 NONE 误判触发重试风暴（R14）
        explicit_none = bool(data.get("NONE"))
        if explicit_none:
            _ctr("tidy_none")
        items = data.get("长期记忆") or []
        if not isinstance(items, list):
            items = []
        # F 产出钳制（P5 的另一半）：产出数量也是参数。超出的直接舍弃并计数——
        # R6 注：第二批 UPDATE/DELETE 裁决算子落地后，裁决类不计入本配额。
        if len(items) > MEM_TIDY_MAX_ITEMS:
            _ctr("skip_over_quota", len(items) - MEM_TIDY_MAX_ITEMS)
            items = items[:MEM_TIDY_MAX_ITEMS]
        # 原文整段落档（verbatim 层）：derived 锚 = 落档时间戳，重审/回查靠它回原文
        archived_at = await asyncio.to_thread(_append_sessions_jsonl, chunk)
        # 时间锚（2026-11-19）：批次对话时间区间 [ts_min, ts_max] 由代码机械算（LLM 不参与，杜绝编造锚）；
        # L0 无覆盖（分层记忆开启前的老消息）→ None，不假装可翻。
        _chunk_anchor = await asyncio.to_thread(ledger_anchor.build_chunk_anchor, self.l0_path, chunk)
        _ctr("anchor_sealed" if _chunk_anchor else "anchor_skip")
        new_entries = []
        for i, it in enumerate(items):
            if not isinstance(it, dict):
                _ctr("skip_not_dict")
                continue
            content = self._sanitize_relative_time(str(it.get("内容") or "").strip(), _rel_base)
            if not content:
                _ctr("skip_empty")
                continue
            kws = [str(k).strip() for k in (it.get("关键词") or []) if str(k).strip()][:5]
            thread = str(it.get("话题") or "").strip()
            # 话题目录（批次 T 增量，p3-20261124.3）：tidy 写入时标目录/绑/感受草稿——
            # 词表外与缺省一律留空（未归档可见，宁缺毋滥不造新词）；感受照角色判据，机器稿不注入。
            dir_topic, bind, feel_ai = normalize_tidy_topic_bind_feel(it, _rel_base, self._sanitize_relative_time)
            try:
                salience = min(1.0, max(0.0, float(it.get("重要性", 0.5))))
            except (TypeError, ValueError):
                salience = 0.5   # 2.b P6 二分：缺省=一般事实（0.5 会沉底走重审，不再默认免衰减）
            context_s = self._sanitize_relative_time(str(it.get("情境") or "").strip(), _rel_base)
            judgment = self._sanitize_relative_time(str(data.get("判断") or "").strip(), _rel_base) if i == 0 else ""
            thoughts = self._sanitize_relative_time(str(data.get("想法") or "").strip(), _rel_base) if i == 0 else ""
            # D 敏感词拦截（写入出口）：L2 是派生层，密钥形态串不许落档；命中整条跳过并计数。
            # 原文已在 sessions 落档（那边走脱敏而非丢弃，保原文不丢）。
            _sec_name, _sec_m = secret_find(content + " " + judgment + " " + thoughts + " " + " ".join(kws) + " " + feel_ai)
            if _sec_m:
                _ctr("secret_blocked")
                _ctr("skip_secret")
                log_msg(f"[敏感词] L2条目含密钥形态（{_sec_name}），本条不落档：{content[:40]!r}")
                continue
            entry = {"date": date_day, "type": "tidy", "content": content,
                     "keywords": kws, "thread_id": thread, "links": [],
                     "salience": salience,
                     "context": context_s,                    # 编码情境（Tulving）：召回线索匹配用
                     "protected": bool(it.get("保护")),        # 2.c 保护标志：沉底也不行（2.h 衰减跳过）
                     "topic": dir_topic,                       # 话题目录（T）：角色起的八词，词表外留空=未归档
                     "bind": bind,                             # 绑定标记（角色的衰减判据：绑住动作/人，不看次数）
                     "feel_ai": feel_ai,                       # 感受草稿：机器稿待角色逐条验收转正；不注入召回
                     "derived": {"archived_at": archived_at, "count": len(chunk), **(_chunk_anchor or {})}}
            if i == 0:  # 首条携带本轮AI留下的判断与自主想法
                entry["judgment"] = judgment
                entry["thoughts"] = thoughts
                entry["salience"] = max(salience, 0.8)   # 带判断的条目至少认知级
            new_entries.append(entry)
        # 2.d「试过不行」显式类别（deja rejected 的 AGENT 化）：认知型 0.8，上限3条，防重蹈覆辙
        tried = data.get("试过不行") if isinstance(data.get("试过不行"), list) else []
        for t in tried[:3]:
            t = self._sanitize_relative_time(str(t).strip(), _rel_base)
            if not t:
                continue
            _tn, _tm = secret_find(t)
            if _tm:
                _ctr("secret_blocked")
                _ctr("skip_secret")
                continue
            new_entries.append({
                "date": date_day, "type": "tried_failed", "content": t[:80],
                "keywords": ["试过不行", "教训"], "thread_id": "", "links": [],
                "salience": 0.8,
                "context": "（试过不行的路，防重蹈覆辙）",
                "derived": {"archived_at": archived_at, "count": len(chunk), **(_chunk_anchor or {})}})
        if len(tried) > 3:
            _ctr("skip_over_quota", len(tried) - 3)
        if not new_entries:
            # AI认为没有值得长期记的 → 把判断/想法本身记为整理痕迹，消息仍折叠出L1
            # （NONE 门控下同样走这里：痕迹条记录判断，不算硬凑长期记忆）
            new_entries.append({
                "date": date_day, "type": "tidy_note",
                "content": f"[整理判断] {self._sanitize_relative_time(str(data.get('判断') or '本段无需长期记忆').strip(), _rel_base)}",
                "keywords": ["整理"],
                "thoughts": self._sanitize_relative_time(str(data.get("想法") or "").strip(), _rel_base),
                "thread_id": "", "links": [], "salience": 0.1,   # 过程性痕迹，正常衰减
                "derived": {"archived_at": archived_at, "count": len(chunk), **(_chunk_anchor or {})},
            })
        async with self._lock:
            # L3核心新增（只增不删；重复内容跳过）。F 钳制：代码层强制 ≤2 条（原先只写在 prompt 里）
            # 启用批（2026-12-12）：facts 已迁移为 dict——新增走 dict 写入（id/date/source/topic/
            # claim_type/content/superseded/expires）；「推断：」前缀 → claim_type=推断（条件④，
            # 注入与翻读永挂「机器推断」标注，不冒充角色说过的话）；去重按 content 文本级（跨形态）。
            adds = data.get("核心新增") or []
            if isinstance(adds, list):
                changed = False
                l3_added = 0
                _today_l3 = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
                _exist = {_l3_fact_text(f) for f in self.l3_core.setdefault("facts", [])}
                for a in adds[:2]:
                    a = str(a).strip()
                    _is_infer = a.startswith("推断：") or a.startswith("推断:")
                    _content = a[3:].strip() if _is_infer else a
                    if not _content or _content in _exist:
                        continue
                    _s2n, _s2m = secret_find(_content)
                    if _s2m:
                        _ctr("secret_blocked")
                        _ctr("skip_secret")
                        log_msg(f"[敏感词] L3核心新增含密钥形态（{_s2n}），跳过：{_content[:40]!r}")
                        continue
                    # M3c L3 guard（engramory 拒绝逻辑）：facts 满 N 后拒绝一切使 L3 变大的写入，
                    # 显式拒绝（计数+日志）不静默截断；缩容路径（verify 裁决）不在本增长点，天然放行。
                    # N2 启用批：L3_SINK_ENABLED=True 时条数闸门撤掉，换注入侧常驻预算闸门
                    # （满才沉=挤出常驻不展示、目录行明说，数据照旧只追加，宪法①零删除）；False=现状。
                    if (not L3_SINK_ENABLED) and len(self.l3_core["facts"]) >= L3_FACTS_MAX:
                        _ctr("l3_guard_rejected")
                        log_msg(f"[L3守卫] facts 已满 {len(self.l3_core['facts'])}/{L3_FACTS_MAX}，"
                                f"拒绝新增（新事实走 verify 裁决换血，不硬挤）：{_content[:40]!r}")
                        continue
                    self.l3_core["facts"].append({
                        "id": "f_" + uuid.uuid4().hex[:12],
                        "date": _today_l3, "source": "tidy",
                        "topic": l3_topic_of(_content), "bind": "",
                        "claim_type": "推断" if _is_infer else "概括",
                        "content": _content, "superseded": False, "expires": ""})
                    _exist.add(_content)
                    if _is_infer:
                        _ctr("l3_inferred_written")
                    changed = True
                    l3_added += 1
                if len(adds) > 2:
                    _ctr("skip_over_quota", len(adds) - 2)
                if changed:
                    await asyncio.to_thread(self._save_l3)
                _ctr("l3_written", l3_added)
                if ((not L3_SINK_ENABLED) and len(self.l3_core.get("facts", [])) >= L3_FACTS_WARN
                        and not getattr(self, "_l3_warn_fired", False)):
                    self._l3_warn_fired = True
                    _ctr("l3_guard_warn")
                    log_msg(f"[L3守卫] ⚠ facts 达 {len(self.l3_core.get('facts', []))}/{L3_FACTS_MAX}"
                            f"（90% 预警线），接近容量上限——该安排 verify 缩容了")
            # 移除已折叠消息（仅当L1头部仍是快照原对象——期间若被!clear清过则跳过移除）
            qa = self._qa()
            if len(qa) >= len(chunk) and all(qa[i] is chunk[i] for i in range(len(chunk))):
                get_qa_memory()[:] = qa[len(chunk):]
            # ===== 2.d P2 五算子裁决落档（UPDATE/DELETE/KEEP_BOTH/ADD/NOOP，Mem0 框架）=====
            # 宪法①：不改写不删除——旧条目只标记 status=superseded + supersedes_by/invalid_at 指针，原文永不物理动。
            verdict_entries = []
            verdicts = data.get("裁决") if isinstance(data.get("裁决"), list) else []
            _id2entry = {str(e.get("id")): e for e in self.l2_long_term if e.get("id")}
            _next_id = 0
            for _e in self.l2_long_term:
                _m = re.fullmatch(r"e(\d+)", str(_e.get("id") or ""))
                if _m:
                    _next_id = max(_next_id, int(_m.group(1)))
            _invalid_now = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M")
            _nb_tasks = []   # §2.5 笔记批注任务：(nb编号, 批注文本)，落档成功才收集

            def _new_eid():
                nonlocal _next_id
                _next_id += 1
                return f"e{_next_id}"

            for v in verdicts[:20]:
                if not isinstance(v, dict):
                    _ctr("skip_not_dict")
                    continue
                op = str(v.get("算子") or "").strip().upper()
                tgt = _id2entry.get(str(v.get("目标ID") or "").strip())
                newc = self._sanitize_relative_time(str(v.get("新内容") or "").strip(), _rel_base)
                reason = str(v.get("理由") or "").strip()[:60]
                if op in ("UPDATE", "DELETE", "KEEP_BOTH") and tgt is None:
                    _ctr("verdict_no_target")   # 不许编造不存在的ID
                    continue
                if op in ("NOOP", ""):
                    _ctr("verdict_noop")
                    continue
                if op in ("UPDATE", "KEEP_BOTH") and not newc:
                    _ctr("verdict_noop")
                    continue
                # 反义防并（prompt 第15条的代码兜底）：否定词/数字/日期不一致 → 强制改判 KEEP_BOTH
                if op == "UPDATE" and tgt is not None and _anti_merge_guard(str(tgt.get("content") or ""), newc):
                    op = "KEEP_BOTH"
                    _ctr("verdict_guard_kept")
                _sn3, _sm3 = secret_find(newc + " " + reason)
                if _sm3:
                    _ctr("secret_blocked")
                    _ctr("skip_secret")
                    continue
                if op == "UPDATE":
                    _nid = _new_eid()
                    tgt["status"] = ENTRY_STATUS_SUPERSEDED
                    tgt["supersedes_by"] = _nid           # 墓碑指针：曾被记为 X → 已更正为 Y
                    tgt["invalid_at"] = _invalid_now      # 双时间轴（Zep）
                    tgt["superseded_reason"] = reason
                    # §2.6③ 角色写的过渡索引（旧值不盖，只挂角色的过渡句；旧条浮现时注入层优先显示它）
                    _trans = self._sanitize_relative_time(str(v.get("过渡行") or "").strip(), _rel_base)
                    if _trans:
                        tgt["transition"] = _trans[:200]
                        _ctr("transition_written")
                    else:
                        _ctr("transition_missing")        # UPDATE 无过渡行：prompt 有要求，漏了计数审计
                    verdict_entries.append({
                        "id": _nid, "date": date_day, "type": "tidy", "content": newc,
                        "keywords": list(tgt.get("keywords") or [])[:5],
                        "thread_id": str(tgt.get("thread_id") or ""), "links": [],
                        "salience": 0.8, "context": f"（更正裁决：{reason}）",
                        "source_event_id": str(archived_at),
                        "derived": {"archived_at": archived_at, "count": len(chunk), **(_chunk_anchor or {})}})
                    _ctr("verdict_update")
                    # §2.5 笔记批注收集（反义防并改判 KEEP_BOTH 的走不到这里——旧条未作废不出批注）
                    _nb_anno = v.get(persona.PERSONA["notebook_name"] + "批注")
                    if isinstance(_nb_anno, dict):
                        _nb_tasks.append((str(_nb_anno.get("目标") or "").strip(),
                                          self._sanitize_relative_time(str(_nb_anno.get("批注") or "").strip(), _rel_base)))
                elif op == "DELETE":
                    tgt["status"] = ENTRY_STATUS_SUPERSEDED
                    tgt["invalid_at"] = _invalid_now
                    tgt["superseded_reason"] = reason
                    tgt["supersedes_by"] = ""             # 无后继：纯作废
                    _ctr("verdict_delete")
                    _nb_anno = v.get(persona.PERSONA["notebook_name"] + "批注")
                    if isinstance(_nb_anno, dict):
                        _nb_tasks.append((str(_nb_anno.get("目标") or "").strip(),
                                          self._sanitize_relative_time(str(_nb_anno.get("批注") or "").strip(), _rel_base)))
                elif op == "KEEP_BOTH":
                    _nid = _new_eid()
                    tgt_id = str(tgt.get("id") or "")
                    tgt["conflict_pair"] = _nid           # 双向登记：注入层据此标注「打架的」（条件 A）
                    tgt["ever_conflicted"] = True         # P6 error-gated：打架未决＝出过错，双方进优先复审池
                    verdict_entries.append({
                        "id": _nid, "date": date_day, "type": "tidy", "content": newc,
                        "keywords": list(tgt.get("keywords") or [])[:5],
                        "thread_id": str(tgt.get("thread_id") or ""), "links": [],
                        "salience": 0.8, "context": f"（与 {tgt_id} 打架，待对质：{reason}）",
                        "conflict_pair": tgt_id, "ever_conflicted": True,
                        "source_event_id": str(archived_at),
                        "derived": {"archived_at": archived_at, "count": len(chunk), **(_chunk_anchor or {})}})
                    _ctr("verdict_keep_both")
                elif op == "ADD":
                    # ADD=补充新记录、旧的保留：计入条数配额（R6 只豁免 UPDATE/DELETE/KEEP_BOTH 冲突裁决）
                    if len(new_entries) >= MEM_TIDY_MAX_ITEMS:
                        _ctr("skip_over_quota")
                        continue
                    verdict_entries.append({
                        "id": _new_eid(), "date": date_day, "type": "tidy", "content": newc,
                        "keywords": (list(tgt.get("keywords") or []) if tgt else ["补充"])[:5],
                        "thread_id": str(tgt.get("thread_id") or "") if tgt else "",
                        "links": [], "salience": 0.8,
                        "context": f"（补充记录：{reason}）" if reason else "（补充记录）",
                        "source_event_id": str(archived_at),
                        "derived": {"archived_at": archived_at, "count": len(chunk), **(_chunk_anchor or {})}})
                    _ctr("verdict_add")
            # §2.5 笔记批注落盘：闭世界（nb 编号只认本轮注册表，编造即拒）+ 降序应用
            # （annotate_note 插入会平移后续行号，先高后低互不影响）。annotate_note 内部自带
            # 200 字钳制/密钥扫描/索引平移；批注是角色的字（宪法③：机器只搬运位置，不代写内容）。
            for _hnd, _txt in _nb_tasks:
                if _hnd and _hnd not in _nb_registry:
                    _ctr("nb_anno_bad_handle")        # 编造 nb 编号：闭世界外，拒
                    log_msg(f"[{{NOTEBOOK_NAME}}批注·整理] 编造nb编号被拒：{_hnd!r}")
                elif not _txt:
                    _ctr("nb_anno_missing")           # 给了目标没给内容
            _nb_ok = []
            for _hnd, _txt in _nb_tasks:
                if _hnd in _nb_registry and _txt:
                    _eid, _ln = _nb_registry[_hnd]
                    _nb_ok.append(((_eid, int(_ln or 0)), _txt))
            # 降序按行号：annotate_note 插入平移后续行号，先高后低互不影响；
            # 带 ID 的条目由 annotate_note 内部重解析行号，排序仍用注册时的行号值（同批一致）。
            for (_eid, _ln), _txt in sorted(_nb_ok, key=lambda x: -x[0][1]):
                try:
                    # M3b：ID 在（新索引统一补发后必然在）→ 走 ID 双寻址；遗留无 ID → 行号路径
                    _res = annotate_note(_ln, _txt, entry_id=_eid) if _eid else annotate_note(_ln, _txt)
                except Exception as _e:
                    _res = f"批注写入失败：{_e}"
                if str(_res).startswith("批注已追加"):
                    _ctr("nb_annotated")
                    _tag = f"ID {_eid}" if _eid else f"行 {_ln}"
                    log_msg(f"[{{NOTEBOOK_NAME}}批注·整理] {_tag} 更正批注落盘：{_txt[:40]!r}")
                else:
                    _ctr("nb_anno_rejected")
                    log_msg(f"[{{NOTEBOOK_NAME}}批注·整理拒绝] 行 {_ln}：{str(_res)[:80]}")
            # 新条目统一补 id + 来源批次（P19 来源可溯：revoke_source 靠它连根作废一批）
            for _ne in new_entries + verdict_entries:
                if not _ne.get("id"):
                    _ne["id"] = _new_eid()
                _ne.setdefault("source_event_id", str(archived_at))
            # L2追加 + 重建话题内关联 links + 落盘（原始消息已在L0流水账，无需重复写）
            self.l2_long_term.extend(new_entries + verdict_entries)
            # 批E（2026-12-01）：links 重建是 O(n²) 纯 CPU 活，挪线程池跑，不再阻塞事件循环
            await asyncio.to_thread(self._rebuild_links)
            await asyncio.to_thread(self._save_l2)
            # L1.5 活动线索：当前进行中的话题/事项（含关键原话），折叠后仍持续可见，不参与衰减
            act = data.get("活动线索") or {}
            if isinstance(act, dict):
                old_at = self.activity_trace or {}

                def _no_secret(x, tag):
                    """活动线索是逐字注入每轮 prompt 的派生层——密钥形态串不许进（R4 写入出口）"""
                    _sn, _sm = secret_find(x)
                    if _sm:
                        _ctr("secret_blocked")
                        _ctr("skip_secret")
                        log_msg(f"[敏感词] 活动线索{tag}含密钥形态（{_sn}），丢弃：{str(x)[:40]!r}")
                        return ""
                    return x

                at_summary = _no_secret(self._sanitize_relative_time(str(act.get("摘要") or "").strip(), _rel_base), "摘要")
                # P0-2（2026-12-01 批D）：关键原话永不替换——prompt 第 9 条要求逐字照抄，
                # 代码兜底却把它里的"昨天"改掉=机器改写"原话"，自相矛盾
                at_quotes = [y for q in (act.get("关键原话") or []) if str(q).strip()
                             for y in [_no_secret(str(q).strip(), "原话")] if y][:3]
                at_open = [y for t in (act.get("未完成") or []) if str(t).strip()
                           for y in [_no_secret(self._sanitize_relative_time(str(t).strip(), _rel_base), "未完成")] if y][:5]
                closed = {self._sanitize_relative_time(str(x).strip(), _rel_base)
                          for x in (act.get("已结束") or []) if str(x).strip()}
                # 现有线索里没被明确标记结束的项一律保留：宁可留旧，不可失忆
                merged_quotes, merged_open = [], []
                for q in at_quotes + [str(x) for x in (old_at.get("key_quotes") or [])]:
                    q = q.strip()
                    if q and q not in merged_quotes:
                        merged_quotes.append(q)
                for t in at_open + [str(x) for x in (old_at.get("open_items") or [])]:
                    t = t.strip()
                    if t and t not in closed and t not in merged_open:
                        merged_open.append(t)
                summary = at_summary or str(old_at.get("summary") or "").strip()
                if summary or merged_quotes or merged_open:
                    self.activity_trace = {
                        "summary": summary,
                        "key_quotes": merged_quotes[:3],
                        "open_items": merged_open[:8],
                        "updated": time.time(),
                    }
                    await asyncio.to_thread(self._save_activity_trace)
                    _ctr("trace_updated")
            # A1 收敛双路径：当日概要 → 滚动槽位（近因时间轴，取代独立 rolling 摘要器）
            daily = data.get("当日概要") if isinstance(data.get("当日概要"), list) else []
            roll_lines = []
            per_day_cnt = {}   # F 钳制：每天最多三行（原先只写在 prompt 第12条里，现在代码层强制）
            for d in daily:
                if not isinstance(d, dict):
                    _ctr("skip_not_dict")
                    continue
                dd = str(d.get("日期") or "").strip()
                slot = str(d.get("时段") or "").strip()
                if slot not in ROLLING_SLOTS:
                    slot = ""          # 非法时段归为空键（与旧 rolling 的带时段行共存）
                txt = self._sanitize_relative_time(str(d.get("概要") or "").strip(), _rel_base)
                _rn, _rm = secret_find(txt)
                if _rm:
                    _ctr("secret_blocked")
                    _ctr("skip_secret")
                    log_msg(f"[敏感词] 当日概要含密钥形态（{_rn}），丢弃：{txt[:40]!r}")
                    continue
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", dd) and txt:
                    if per_day_cnt.get(dd, 0) >= 3:
                        _ctr("skip_over_quota")
                        continue
                    per_day_cnt[dd] = per_day_cnt.get(dd, 0) + 1
                    # 键=(日期, 时段)：同一天不同时段各占一行，不会互相覆盖
                    roll_lines.append(f"· {dd}{(' ' + slot) if slot else ''}｜{txt[:QA_ROLLING_LINE_MAX]}")
            if roll_lines:
                await asyncio.to_thread(_upsert_qa_rolling, roll_lines)
                _ctr("roll_written", len(roll_lines))
        # ref_count 增量在 build_recall_context 里 GIL-safe 累加，tidy 落盘时一起 flush
        async with self._lock:
            self._flush_ref_counts()
        # 批F 守恒断言：三账对账（只对账不修复；不平响亮 log+计数，不中断 tidy 流程）
        try:
            _cprobs = self.assert_consistency()
            if _cprobs:
                for _p in _cprobs:
                    log_msg(f"[分层记忆] ⚠ 守恒断言不平（{reason}）：{_p}")
                _ctr("consistency_broken", len(_cprobs))
            else:
                _ctr("consistency_ok")
        except Exception as _ce:
            log_msg(f"[分层记忆] 守恒断言异常（不中断 tidy）：{_ce}")
        # O：成功一趟即重置连续失败计数；P1/P3：写路径计数 + 当日对账快照 + prompt 版本入日志
        self._tidy_fail_streak = 0
        _ctr("l2_written", len(new_entries) + len(verdict_entries))
        log_msg(f"[分层记忆] 整理完成（{reason}｜prompt={PROMPT_VERSION}）：折叠{len(chunk)}条→"
                f"L2新增{len(new_entries)}+裁决{len(verdict_entries)}条（NONE={explicit_none}）、"
                f"日行{len(roll_lines)}行，L1剩余{len(self._qa())}条（约{self.est_tokens()}token），"
                f"L3核心{len(self.l3_core.get('facts', []))}条")
        log_msg(f"[对账·今日] {_daily_snapshot()}")
        return True

    async def tidy_until_target(self, reason: str, max_rounds: int = MEM_TIDY_MAX_ROUNDS):
        """连续整理直到低于目标token或达到轮数上限；最后跑 verify→decay 自反。"""
        if not TIERED_MEMORY_ENABLED:
            return
        if self._tidy_running:
            return
        self._tidy_running = True
        try:
            any_tidy = False
            for _ in range(max_rounds):
                if self.est_tokens() <= MEM_TOKEN_TARGET:
                    break
                try:
                    did = await self.tidy_once(reason)
                except Exception as e:
                    log_msg(f"[分层记忆] 整理异常（{reason}）: {e}")
                    did = False
                if not did:
                    break
                any_tidy = True
                await asyncio.sleep(random.uniform(60, 150))
            # 整理完 → 先 verify（冲突/覆盖只改状态）→ 再 decay（避免把被推翻条目还算作有效引用）
            try:
                await self.verify_pass()
            except Exception as e:
                log_msg(f"[分层记忆] verify_pass 异常: {e}")
            try:
                await self.apply_decay()
            except Exception as e:
                log_msg(f"[分层记忆] apply_decay 异常: {e}")
            # 月记（T1/§6b.3）：跨月首次整理成功 → 把上月日行串成角色的月线（低频/幂等/失败静默）
            if any_tidy:
                try:
                    await maybe_month_diary()
                except Exception as e:
                    log_msg(f"[月记] 触发异常: {e}")
        finally:
            self._tidy_running = False



    # ---------- 辅助：字段惰性初始化（避免写一次性迁移脚本） ----------
    @staticmethod
    def _ensure_entry_fields(entry: dict):
        """首次遇到旧条目缺失 status/ref_count 等字段时补默认值。原地修改。"""
        entry.setdefault("status", ENTRY_STATUS_ACTIVE)
        entry.setdefault("ref_count", 0)
        entry.setdefault("confirm_count", 0)
        entry.setdefault("decay_score", 1.0)
        entry.setdefault("thread_id", "")
        entry.setdefault("links", [])
        entry.setdefault("conflict_streak", 0)   # 连续被验冲突次数：连续2次才静默（防单次幻觉）
        entry.setdefault("rescued_count", 0)     # 从待核坟里被救回来的次数（要求：救回来要留痕）
        entry.setdefault("rescue_log", [])       # 每次寻回：{date, reason}
        # ===== 第二批（gov-20261114.1）：治理字段，一次并轨加齐 =====
        entry.setdefault("id", "")               # 条目唯一ID（e<N>）：迁移脚本一次性补齐，新条目构造时生成
        entry.setdefault("source_event_id", "")  # P19 来源可溯：tidy批次ID 或「用户指令」——revoke_source 靠它连根作废
        entry.setdefault("invalid_at", "")       # 双时间轴（Zep）：被更正/作废的时刻
        entry.setdefault("supersedes_by", "")    # 墓碑指针：被哪条新ID更正（宪法①只追加，旧值永不物理改写）
        entry.setdefault("sought_count", 0)      # 双账分离（F）：使用方/工具主动回查的次数，与 ref_count（每轮被想起）分开记
        entry.setdefault("context", "")          # 编码情境（Tulving）：何时/对谁/为何，一句话级，提升召回线索匹配
        entry.setdefault("expires", "")          # P8 约定/守则的复查日期，到期自动降级待核而非默认续期
        entry.setdefault("protected", False)     # 保护标志：沉底也不行（保护清单/角色点名/tidy 判定，2.h 衰减跳过）
        entry.setdefault("conflict_pair", "")    # KEEP_BOTH 对方条目ID：注入层据此标注「打架的」（条件 A）
        # ===== P6 error-gated（2026-11-30）：出过错标记与送审冷却 =====
        entry.setdefault("ever_conflicted", False)  # 曾有冲突信号（verify 判 conflict / tidy KEEP_BOTH 打架）：只置不清，永久历史
        entry.setdefault("last_verify_date", "")    # 最近一次被 verify 裁决的日期：error-gated 送审冷却用

    @staticmethod
    def _classify_type(entry: dict) -> str:
        """粗粒度类型分类：判断/约定权重高，日常流水权重低。"""
        if entry.get("type") == "clear_marker":
            return "clear_marker"
        if entry.get("type") == "tidy_note":
            return "tidy_note"
        content = (entry.get("content") or "") + (entry.get("judgment") or "")
        if any(k in content for k in ["约定", "承诺", "要做", "必须", "不能", "下周", "明天", "到期"]):
            return "contract"
        if entry.get("judgment") or entry.get("thoughts"):
            return "judgment"
        return "daily"

    @staticmethod
    def _type_weight(typ: str) -> float:
        """公式里的类型权重：防止AI忘记重要但很久没引用的事。"""
        return {
            "contract": 1.30,   # 约定/承诺权重高：零引用零确认也能撑1-2个月
            "judgment": 1.40,   # 判断/想法权重最高
            "daily":    0.85,   # 日常流水
            "tidy_note":0.60,
            "clear_marker": 0.1,
        }.get(typ, 0.90)

    def _entry_salience(self, entry) -> float:
        """条目重要性（M1）：显式标注优先；存量无标注按类型词表兜底
        （contract/judgment→0.8，其余→0.2）。M2 存量回填后兜底基本不再触发。"""
        try:
            v = float(entry.get("salience"))
            if 0.0 <= v <= 1.0:
                return v
        except (TypeError, ValueError):
            pass
        return 0.8 if self._classify_type(entry) in ("contract", "judgment") else 0.2

    def _derived_original(self, entry) -> str:
        """取条目来源段的原始对话（derived 锚 → sessions.jsonl）。无锚返回空串。"""
        d = entry.get("derived")
        if not isinstance(d, dict):
            return ""
        return _sessions_segment_by_anchor(str(d.get("archived_at") or ""))

    # ---------- 召回打分 / 相对时间词净化 ----------
    @staticmethod
    def _parse_date(ds):
        try:
            return datetime.datetime.strptime(str(ds)[:10], "%Y-%m-%d").replace(tzinfo=BJ_TZ)
        except Exception:
            return None

    def _entry_age_days(self, entry) -> float:
        d = self._parse_date(entry.get("date", ""))
        if not d:
            return 365.0
        return max(0.0, (datetime.datetime.now(BJ_TZ) - d).total_seconds() / 86400.0)

    def _entry_relevance(self, entry, query: str) -> float:
        """软匹配打分：关键词命中 + 字符二元组重叠 + 时间近因 + 引用次数。
        不再依赖关键词精确子串命中，换说法也能召回相关记忆。"""
        q = (query or "").strip()
        if not q:
            return 0.0
        content = " ".join([
            entry.get("content", ""), entry.get("judgment", ""),
            entry.get("thoughts", ""), " ".join(entry.get("keywords", []) or []),
        ])
        kw_score = sum(1 for kw in (entry.get("keywords") or []) if kw and kw in q)
        qg = set(q[i:i + 2] for i in range(len(q) - 1)) or {q}
        tg = set(content[i:i + 2] for i in range(len(content) - 1)) if len(content) >= 2 else set()
        ngram = len(qg & tg) / max(1, len(qg))
        recency = 1.0 / (1.0 + self._entry_age_days(entry) / 30.0)
        ref = min(0.3, entry.get("ref_count", 0) * 0.05)
        return 2.0 * kw_score + 3.0 * ngram + recency + ref

    # P0-2（2026-12-01 批D）：词表只留「日精度」词——替换能给出正确日期的那几个。
    # 模糊词（最近/现在/刚才/今年/上周/这个月…）换出来的都是假精确，永不替换；
    # 它们仍被 MEM_TIDY_PROMPT 第 5 条禁止，只是代码兜底不再越俎代庖。
    _REL_TIME_WORDS = [
        "大前天", "大后天", "前天", "昨天", "昨日", "今天", "今日", "明天", "明日", "后天",
    ]
    _REL_TIME_DELTA = {
        "大前天": -3, "大后天": 3, "前天": -2,
        "昨天": -1, "昨日": -1, "今天": 0, "今日": 0,
        "明天": 1, "明日": 1, "后天": 2,
    }

    @staticmethod
    def _fold_chunk_base(chunk):
        """折叠块的相对时间基准（P0-2，2026-12-01 批D）：块内全部消息的 ts 同属一天 → 返回该日；
        跨日或任一消息缺 ts → None（调用方不做兜底替换）。基准是消息自己的日子，不是整理时刻。"""
        days = set()
        for m in chunk or []:
            ts = m.get("ts") if isinstance(m, dict) else None
            if not ts:
                return None
            try:
                days.add(datetime.datetime.fromtimestamp(float(ts), BJ_TZ).strftime("%Y-%m-%d"))
            except Exception:
                return None
        return next(iter(days)) if len(days) == 1 else None

    @classmethod
    def _sanitize_relative_time(cls, text: str, date_day: str) -> str:
        """把相对时间词替换成绝对日期 YYYY-MM-DD（P0-2 修复，2026-12-01 批D）：
        date_day 由调用方给折叠块自身的基准日——单日块传该日，跨日块传 None（原样返回，宁模糊勿错）。
        词表只留日精度词；模糊词与「关键原话」类逐字字段不允许进本函数。"""
        if not text or not date_day:
            return text
        try:
            base = datetime.datetime.strptime(str(date_day)[:10], "%Y-%m-%d").replace(tzinfo=BJ_TZ)
        except Exception:
            return text
        pattern = "|".join(re.escape(w) for w in cls._REL_TIME_WORDS)

        def repl(m):
            d = base + datetime.timedelta(days=cls._REL_TIME_DELTA[m.group(0)])
            return d.strftime("%Y-%m-%d")

        return re.sub(pattern, repl, text)

    def _rebuild_links(self):
        """同话题内按内容相似度重建双向 links，每条最多 LINK_MAX 个最强关联。
        L2 追加制，下标稳定；仅同 thread_id 内连边。
        批E（2026-12-01）：每条目的 bigram 集合与关键词集合只算一次（原先每对重算 4 次集合，
        同话题内 O(n²) 对时是主要开销）；打分/阈值/取 top-LINK_MAX 语义不变。
        调用点已挪 to_thread（tidy_once），不再阻塞事件循环（审查 P2-11）。"""
        from collections import defaultdict
        LINK_MAX = 3
        for e in self.l2_long_term:
            self._ensure_entry_fields(e)
            e["links"] = []
        groups = defaultdict(list)
        grams_map, kws_map = {}, {}   # idx → 内容 bigram 集 / 关键词集（每条目一次）
        for idx, e in enumerate(self.l2_long_term):
            tid = e.get("thread_id") or ""
            if not tid:
                continue
            groups[tid].append(idx)
            ta = " ".join([e.get("content", ""), e.get("judgment", "")])
            grams_map[idx] = set(ta[i:i + 2] for i in range(len(ta) - 1)) if len(ta) >= 2 else set()
            kws_map[idx] = set(e.get("keywords") or [])
        for idxs in groups.values():
            if len(idxs) < 2:
                continue
            best = {}   # idx → [(score, other), ...]（成对登记，双方各记一条）
            for a in range(len(idxs)):
                ia = idxs[a]
                ga, ka = grams_map[ia], kws_map[ia]
                for b in range(a + 1, len(idxs)):
                    ib = idxs[b]
                    # 关键词共享权重高（中文短文本 bigram 重叠率天然低）
                    score = len(ka & kws_map[ib]) * 3 + len(ga & grams_map[ib])
                    if score >= 3:   # 共享1个关键词 或 内容有3+ bigram重合
                        best.setdefault(ia, []).append((score, ib))
                        best.setdefault(ib, []).append((score, ia))
            for idx, cands in best.items():
                cands.sort(key=lambda x: (-x[0], x[1]))   # 分降序、同分按对方下标稳定序
                self.l2_long_term[idx]["links"] = [c[1] for c in cands[:LINK_MAX]]

    # ---------- 批F 守恒断言（2026-12-01，三立场建议件采纳） ----------
    def assert_consistency(self):
        """三账机械对账：不平返回 [问题描述]，全平返回 []。
        只对账不修复、不抛异常（内部异常折进问题清单）——调用方（tidy 收尾/巡检）响亮 log+计数。
        账一：L2 每条必有已知 status（条数=status 总数）。
        账二：L0 镜像行数进程内只增、且不超过真相源（镜像滞后是常态：M3a 镜像只收 M3a 后
             事件+补录，真相源 ledger 更长——故不作相等断言，只作方向性守恒）。
        账三：笔记索引门牌全部指得到正文（批B 启动对账同源的只读版，persist=False 不自愈不写盘；
             自愈仍是启动对账的职责）。"""
        problems = []
        try:   # 账一：L2 status 守恒
            l2 = self.l2_long_term or []
            _known = {ENTRY_STATUS_ACTIVE, ENTRY_STATUS_PENDING_VERIFY, ENTRY_STATUS_SUPERSEDED,
                      ENTRY_STATUS_COLD}   # 批 H：冷层入已知状态集，守恒账不误报
            bad = sum(1 for e in l2 if not (isinstance(e, dict) and e.get("status") in _known))
            if bad:
                problems.append(f"L2 守恒不平：{bad}/{len(l2)} 条 status 缺失或不在已知集合")
        except Exception as e:
            problems.append(f"L2 守恒检查异常：{e}")
        try:   # 账二：L0 镜像只增 + 不超真相源
            mir_n = self._count_jsonl_lines(self.l0_events_path)
            led_n = self._count_jsonl_lines(self.l0_path)
            last = getattr(self, "_l0_mirror_last_n", None)
            if last is not None and mir_n < last:
                problems.append(f"L0 守恒不平：镜像行数回落 {last}→{mir_n}")
            if mir_n > led_n:
                problems.append(f"L0 守恒不平：镜像 {mir_n} 行超过真相源 {led_n} 行")
            self._l0_mirror_last_n = mir_n
        except Exception as e:
            problems.append(f"L0 守恒检查异常：{e}")
        try:   # 账三：笔记门牌全部指得到正文
            from runtime import notes as _notes_mod   # 延迟导入防环（integrity 同款）
            _idx = getattr(_notes_mod, "_notes_index", None)
            if _idx is not None:
                _resolved, _missing = _idx._resolve_entries(persist=False)
                if _missing:
                    problems.append(f"{{NOTEBOOK_NAME}}守恒不平：{len(_missing)} 条索引门牌指不到正文")
        except Exception as e:
            problems.append(f"{{NOTEBOOK_NAME}}守恒检查异常：{e}")
        return problems

    @staticmethod
    def _count_jsonl_lines(path):
        """非空行计数（守恒断言用；文件不存在/不可读返回 0）。"""
        n = 0
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.strip():
                        n += 1
        except OSError:
            return 0
        return n

    def _flush_ref_counts(self):
        """把 build_recall_context 中 GIL-safe 累加的 ref_count 落盘。tidy 结尾调用一次。"""
        for e in self.l2_long_term:
            AsyncTieredMemory._ensure_entry_fields(e)
        self._save_l2()

    # ---------- verify_pass（单 API 批量验证：冲突 / 被覆盖） ----------
    async def verify_pass(self) -> int:
        """重审循环（M1）：待核优先 + 对照原文，不盲判。
        - (使用中) 旧条目：判冲突/覆盖 → 降待核（conflict_streak+1）
        - (待核) 条目：重审「还成立吗」→ ok 恢复 active 并计一次确认；连续 2 次 conflict 才静默
        有 derived 锚的条目把来源段原文喂进 prompt。只写 status/salience，不删行。"""
        def _parse_date(ds):
            try:
                return datetime.datetime.strptime(str(ds)[:10], "%Y-%m-%d").replace(tzinfo=BJ_TZ)
            except Exception:
                return None

        now_bj = datetime.datetime.now(BJ_TZ)
        async with self._lock:
            batch = []   # [(l2索引, entry, 是否待核)]
            _batch_ids = set()   # P6 配套：各层去重（出过错层条目年龄普遍偏大，无去重会被兜底层重复送审）
            # 待核优先：坟里的条目等着救，先于例行审核
            for idx, e in enumerate(self.l2_long_term):
                self._ensure_entry_fields(e)
                if e["status"] == ENTRY_STATUS_PENDING_VERIFY:
                    batch.append((idx, e, True))
                    _batch_ids.add(id(e))
                    if len(batch) >= VERIFY_BATCH_SIZE:
                        break
            # P6 error-gated（plan §2.2，2026-11-30 落地）：出过错条目绝对优先——
            # 曾有冲突信号（ever_conflicted：verify 判过 conflict / tidy KEEP_BOTH 打架登记）
            # 且冷却期满（距上次被裁决 ≥ VERIFY_ERRORGATED_COOLDOWN_DAYS）的 active 条目，
            # 先于再巩固/沉底抽样/年龄轮询送审；健康条目低频轮询（年龄兜底不变），预算不变。
            # plan 原列「守卫拦截关联条目」暂未接线（chatloop 拦截点无条目级定位，待后续批次）。
            _eg_ids = set()
            _today_d = now_bj.date()
            for idx, e in enumerate(self.l2_long_term):
                if len(batch) >= VERIFY_BATCH_SIZE:
                    break
                self._ensure_entry_fields(e)
                if id(e) in _batch_ids or e["status"] != ENTRY_STATUS_ACTIVE or not e.get("ever_conflicted"):
                    continue
                _lv = str(e.get("last_verify_date") or "")[:10]
                try:
                    _lv_d = datetime.datetime.strptime(_lv, "%Y-%m-%d").date()
                except ValueError:
                    _lv_d = None
                if _lv_d and (_today_d - _lv_d).days < VERIFY_ERRORGATED_COOLDOWN_DAYS:
                    continue   # 冷却期内：上轮刚裁决过，让预算给别的可疑条目
                batch.append((idx, e, False))
                _eg_ids.add(id(e))
                _batch_ids.add(id(e))
            _recon_ids, _sunk_ids = set(), set()
            # 2.g 再巩固：主动回查满 N 次的条目自动送审（sought_count 那笔账，写死只读它 R1）
            for idx, e in enumerate(self.l2_long_term):
                if len(batch) >= VERIFY_BATCH_SIZE:
                    break
                self._ensure_entry_fields(e)
                if (id(e) not in _batch_ids and e["status"] == ENTRY_STATUS_ACTIVE
                        and int(e.get("sought_count") or 0) >= RECONSOLIDATE_HITS):
                    batch.append((idx, e, False))
                    _recon_ids.add(id(e))
                    _batch_ids.add(id(e))
            # 2.g 沉底抽样：低 salience + 60 天没被翻过/看过，抽 3 条送重审（P7 复活通道喂输入）
            _cutoff = (now_bj - datetime.timedelta(days=60)).strftime("%Y-%m-%d")
            _sunk_pool = []
            for idx, e in enumerate(self.l2_long_term):
                self._ensure_entry_fields(e)
                if (e["status"] != ENTRY_STATUS_ACTIVE or e.get("protected")
                        or id(e) in _recon_ids or id(e) in _batch_ids):
                    continue
                if float(e.get("salience") or 0) >= 0.6:
                    continue
                _ls_d = _parse_date(str(e.get("last_sought") or "")[:10])
                _d = _parse_date(e.get("date", ""))
                _stale = (_ls_d and (now_bj - _ls_d).days >= 60) or (not _ls_d and _d and (now_bj - _d).days >= 60)
                if _stale:
                    _sunk_pool.append((idx, e))
            random.shuffle(_sunk_pool)
            for idx, e in _sunk_pool[:3]:
                if len(batch) >= VERIFY_BATCH_SIZE:
                    break
                batch.append((idx, e, False))
                _sunk_ids.add(id(e))
                _batch_ids.add(id(e))
            # 2.g P8 expires 到期降级（纯代码）：带复查日期的约定到期 → 待核，绝不默认续期
            _today = now_bj.strftime("%Y-%m-%d")
            for e in self.l2_long_term:
                self._ensure_entry_fields(e)
                exp = str(e.get("expires") or "")[:10]
                if exp and e["status"] == ENTRY_STATUS_ACTIVE and exp < _today:
                    e["status"] = ENTRY_STATUS_PENDING_VERIFY
                    e.setdefault("verify_reason", []).append(
                        {"date": _today, "reason": f"复查日期 {exp} 到期，自动降待核（到期不默认续期）"})
                    _ctr("verify_expired")
            for idx, e in enumerate(self.l2_long_term):
                if len(batch) >= VERIFY_BATCH_SIZE:
                    break
                self._ensure_entry_fields(e)
                if id(e) in _batch_ids or e["status"] != ENTRY_STATUS_ACTIVE:
                    continue
                d = _parse_date(e.get("date", ""))
                if not d or (now_bj - d).days < VERIFY_MAX_AGE_DAYS:
                    continue
                batch.append((idx, e, False))
                _batch_ids.add(id(e))

        if not batch:
            return 0

        # 近100条 L1 尾部（AI 记得的最近对话事实）喂给 verify prompt
        recent_l1 = []
        async with self._lock:
            for m in get_qa_memory()[-100:]:
                recent_l1.append(f"{m.get('role')}: {m.get('content', '')[:120]}")

        items_parts = []
        _handle2idx = {}   # P0-1（2026-12-01 批D）：提示词只发批内句柄 [0][1]…，宿主侧映射回真实下标——批外/负数下标从此进不了库
        for _h, (i, e, wp) in enumerate(batch):
            # 2.g：送审类别可见——待核 / 出过错复审 / 再巩固（回查满额）/ 沉底抽查 / 使用中
            _kind = ("待核" if wp else ("出过错复审" if id(e) in _eg_ids
                     else ("再巩固" if id(e) in _recon_ids
                           else ("沉底抽查" if id(e) in _sunk_ids else "使用中"))))
            part = f"[{_h}] ({_kind}) {e.get('date','')} | {e.get('content','')[:150]}"
            if id(e) in _recon_ids:
                part += f"\n    （这条被反复主动回查满 {RECONSOLIDATE_HITS} 次——对照原文确认它准不准；不准就 conflict/superseded，别因为「常被翻」就放水）"
            if e.get("judgment"):
                part += f"\n    判断：{e.get('judgment','')[:80]}"
            orig = self._derived_original(e)
            if orig:
                part += f"\n    原文：{orig}"
            items_parts.append(part)
            _handle2idx[_h] = i
        items_block = "\n".join(items_parts)
        verify_prompt = f"""你是 {{AGENT_NAME}}. 的记忆审核模块。下面列出你的长期记忆条目，按送审类别标注：
- (使用中)：正常使用的记忆。只检查两件事：1) 和近期对话事实冲突？2) 被后续更晚更完整的条目覆盖？
- (出过错复审)：这条以前出过岔子（被判过冲突，或曾和别的记忆打架）。严格对质：近期事实还支持它吗？拿不准就 conflict，别因为「曾经成立」就放水。
- (再巩固)：被反复主动回查过的记忆，例行「越用越准」对质——常被翻不是通行证，照常查冲突。
- (沉底抽查)：沉底已久的低重要性记忆，抽出来重审「还成立吗/其实是被低估的遗珠吗」。
- (待核)：此前被降级、暂停使用的记忆。请对照「原文」重审：它还成立吗？它是不是其实是重要的教训/约定/纠正，只是当初被低估了？

对每条输出一行 JSON，严格按此格式：
{{"idx": 0, "status": "ok|conflict|superseded", "reason": "一句话说明", "salience": 0.8}}

规则：
- idx 只能填条目开头方括号里的序号（[0]、[1]…，送审清单内的位置）；其他任何编号一律不收
- ok = 仍然成立 → (使用中)保持 active；(待核)恢复 active 并计一次确认。若这条其实是教训/纠正/约定/承诺，salience 给 0.8
- conflict = 与近期事实矛盾 → (使用中)降为待核；(待核)再次判 conflict 将被静默，请谨慎：只有对照原文确认矛盾才判
- superseded = 被后续条目真正取代 → 静默（不再召回，原行留档）
- salience 只在 ok 时生效：教训/纠正/约定/承诺/拒绝记录=0.8，一般偏好/事实=0.5，日常流水=0.4（二分：认知识别要准，流水别惯性标高）
- 不要删行，不要改 content，只写 status / salience。

近期对话事实（最后100条）：
{chr(10).join(recent_l1) if recent_l1 else '（暂无近期对话事实）'}

待审核条目：
{items_block}
"""

        def _call():
            return llm_post({
                "model": MODEL,
                "messages": [{"role": "user", "content": verify_prompt}],
                "temperature": 0.1,
            }, 180)

        try:
            resp = await asyncio.to_thread(_call)
        except Exception as e:
            log_msg(f"[分层记忆] verify_pass 调用失败: {e}")
            return 0
        # P token 成本计量：verify 每趟的 token 花费同进对账
        try:
            _usage = resp.get("usage") or {}
            if _usage.get("total_tokens"):
                _ctr("verify_tokens", int(_usage["total_tokens"]))
        except Exception:
            pass
        raw = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        raw = raw.strip()

        updates = {}
        _handle_miss = 0   # P0-1：句柄未命中数（批外/负数/垃圾下标，全部丢弃不落库）
        for line in raw.splitlines():
            line = line.strip().rstrip(",")
            if not line:
                continue
            try:
                data = json.loads(line)
            except Exception:
                continue
            i = data.get("idx")
            st = data.get("status")
            # P0-1 闭世界（2026-12-01 批D）：idx 一律按批内句柄解读，查注册表换真实下标——
            # 模型报批外下标/负数/垃圾值一概丢弃计数，永不直接当库内下标用
            if isinstance(i, bool) or not isinstance(i, (int, str)) or not isinstance(st, str):
                _handle_miss += 1
                continue
            try:
                _h = int(str(i).strip())
            except ValueError:
                _handle_miss += 1
                continue
            if _h not in _handle2idx:
                _handle_miss += 1
                continue
            i = _handle2idx[_h]
            mapping = {"ok": "ok", "conflict": "conflict", "superseded": "superseded"}
            if st not in mapping:
                continue
            sal = data.get("salience")
            try:
                sal = min(1.0, max(0.0, float(sal))) if sal is not None else None
            except (TypeError, ValueError):
                sal = None
            updates[i] = {"verdict": st, "reason": str(data.get("reason", ""))[:120], "salience": sal}

        rescued = silenced = demoted = 0
        if updates:
            async with self._lock:
                today = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
                for i, u in updates.items():
                    e = self.l2_long_term[i]
                    self._ensure_entry_fields(e)
                    e["last_verify_date"] = today   # P6 error-gated：被裁决即刷新送审冷却起点
                    if id(e) in _recon_ids:
                        e["sought_count"] = 0   # 再巩固已对质，账清零重新计（不重置=每趟重复送审）
                    v = u["verdict"]
                    if v == "ok":
                        if e["status"] == ENTRY_STATUS_PENDING_VERIFY:
                            e["status"] = ENTRY_STATUS_ACTIVE
                            e["conflict_streak"] = 0
                            e["confirm_count"] += 1      # 救回 = 确认续命
                            e["rescued_count"] += 1      # 寻回标记：角色要求"救过几次"要可见
                            e.setdefault("rescue_log", []).append(
                                {"date": today, "reason": u["reason"] or "重审确认仍成立"})
                            # 第2次寻回 = 反复被衰减系统误判 → 自动提级认知型，不再死第三次
                            if e["rescued_count"] >= 2 and self._entry_salience(e) < 0.6:
                                e["salience"] = 0.6
                            rescued += 1
                        # 提级：流水里的遗珠（只在判 ok 时生效）
                        if u["salience"] is not None and u["salience"] > self._entry_salience(e):
                            e["salience"] = u["salience"]
                    elif v == "conflict":
                        e["ever_conflicted"] = True   # P6 error-gated：出过错标记（只置不清，永久历史）
                        e["conflict_streak"] = int(e.get("conflict_streak", 0)) + 1
                        if e["conflict_streak"] >= 2:
                            e["status"] = ENTRY_STATUS_SUPERSEDED   # 连续2次才静默，防单次幻觉
                            silenced += 1
                        else:
                            e["status"] = ENTRY_STATUS_PENDING_VERIFY
                            demoted += 1
                        e.setdefault("verify_reason", []).append({"date": today, "reason": u["reason"]})
                    elif v == "superseded":
                        e["ever_conflicted"] = True   # P6 error-gated：同上（superseded 已静默，标记留档）
                        e["status"] = ENTRY_STATUS_SUPERSEDED
                        silenced += 1
                        e.setdefault("verify_reason", []).append({"date": today, "reason": u["reason"]})
                await asyncio.to_thread(self._save_l2)

        log_msg(f"[分层记忆] verify_pass: 送审{len(batch)}条（待核{sum(1 for _,_,wp in batch if wp)}"
                f" 出过错{sum(1 for _,e,_ in batch if id(e) in _eg_ids)}）"
                f" → 恢复{rescued} 静默{silenced} 降待核{demoted}"
                + (f" 句柄未命中{_handle_miss}" if _handle_miss else ""))
        _ctr("verify_rescued", rescued)   # P1/P3：verify 三路产出计数（愈了）
        _ctr("verify_silenced", silenced)  # （废了）
        _ctr("verify_demoted", demoted)   # （降待核）
        _ctr("verify_handle_miss", _handle_miss)   # P0-1：批外下标拦截量（模型幻觉输出频度的观测口）
        _ctr("verify_errorgated", sum(1 for _, e, _ in batch if id(e) in _eg_ids))  # P6：出过错送审量
        return len(updates)

    # ---------- apply_decay（三因子加权 + 类型权重，低于阈值→待核） ----------
    async def apply_decay(self):
        """对所有 active 条目计算衰减分：
        时间衰减（三因子加权底） × 类型权重。
        低于 DECAY_THRESHOLD → status = pending_verify（进待核队列，不删行）。
        M1：认知型条目（重要性≥0.6）跳过时间衰减——它们只接受 verify 的冲突/覆盖判定。
        已 pending_verify / superseded 的条目跳过（verify 重审循环会处理它们）。"""
        def _parse_date(ds):
            try:
                return datetime.datetime.strptime(str(ds)[:10], "%Y-%m-%d").replace(tzinfo=BJ_TZ)
            except Exception:
                return None

        now_bj = datetime.datetime.now(BJ_TZ)
        async with self._lock:
            changed = 0
            for e in self.l2_long_term:
                self._ensure_entry_fields(e)
                if e["status"] != ENTRY_STATUS_ACTIVE:
                    continue
                # 2.h 保护标志（角色的修正版保护清单）：保护条目衰减跳过——沉底也不行。
                # 「别」类不全保：习惯提醒类（如"别把新称呼叫成口头禅"）照常衰减；
                # 要保的是安全线（如"不认识的号问用户的事一律不答"）和碰了会伤人的告诫。
                # 新条目由 tidy LLM 标「保护」标志（prompt 2c）；存量点名项见 batch2_mark_protected.py 一次性标记。
                if e.get("protected"):
                    continue
                # §2.8 R1 留存分试算（2026-11-21，零行为变化）：只落字段不参与任何判决——
                # R2 将以此替换 salience 免衰减门做存亡判决（解耦：salience 只管排序）。
                # 对所有 active 非 protected 条目都算（含 salience≥0.6——解耦世界它们也在判决范围内）。
                # 权重为初版，R1 观测两周后按分布校准。
                try:
                    _d2 = _parse_date(e.get("date", ""))
                    _days2 = max(0.0, (now_bj - _d2).total_seconds() / 86400.0) if _d2 else 0.0
                    _tf2 = max(0.1, 1.0 / (1.0 + _days2 / 30.0))               # floor 0.1（旧 0.25 是数学死角锁死项）
                    _used2 = min(0.5, (e.get("ref_used", 0) or 0) * 0.1)       # 真被使用：+0.1/次 cap 0.5
                    _touch2 = min(0.3, (e.get("ref_count", 0) or 0) * 0.01)    # 仅被想起：降权（旧公式 0.05 cap 0.5）
                    _cc2 = min(0.5, (e.get("confirm_count", 0) or 0) * 0.1)
                    _src2 = 0.5 if str(e.get("type") or "") == "tidy" else 0.8  # 来源粗分（R3 正式做 source_trust）
                    e["retention"] = round(min(1.0, 0.45 * _tf2 + 0.25 * _used2 + 0.10 * _touch2
                                               + 0.10 * _cc2 + 0.10 * _src2), 4)
                    _ctr("retention_calc")
                except Exception:
                    pass
                # M1：认知型（重要性≥0.6）免时间衰减——重要性来自内容性质，不来自互动频率。
                # 没被提起不等于不重要；时间衰减只作用于流水型。
                if self._entry_salience(e) >= 0.6:
                    continue
                # 时间衰减：基于距今天数的对数衰减（快遗忘→慢遗忘曲线）
                d = _parse_date(e.get("date", ""))
                if not d:
                    days = 0.0
                else:
                    days = max(0.0, (now_bj - d).total_seconds() / 86400.0)
                # days → time_factor：0天=1.0，30天≈0.4，365天≈0.25（接近 floor）
                time_factor = 1.0 / (1.0 + days / 30.0)   # 半衰期≈30天
                time_factor = max(DECAY_FLOOR, time_factor)

                # P6 发放侧二分（2026-11-30，LRAT 分级记账）：免沉加成只认 ref_used（真被使用）：
                # +0.1/次 cap 0.5（对齐 R1 试算 _used2 权重）。ref_count（仅被想起）退出衰减公式——
                # 想起未用不再延缓沉底，照常衰减；它只保留 _entry_relevance 的排序用途（plan §2.8）。
                _used3 = e.get("ref_used", 0) or 0
                ref_factor = min(0.5, _used3 * 0.1)

                # confirm_factor：每被 AI 或 confirm 字段标注一次 +0.1，cap 0.5
                cf = e.get("confirm_count", 0) or 0
                confirm_factor = min(0.5, cf * 0.1)

                score = (DECAY_TIME_W * time_factor
                         + DECAY_REF_W * ref_factor
                         + DECAY_CONFIRM_W * confirm_factor)
                typ_w = self._type_weight(self._classify_type(e))
                final_score = min(1.0, score * typ_w)
                e["decay_score"] = round(final_score, 4)

                if final_score < DECAY_THRESHOLD:
                    e["status"] = ENTRY_STATUS_PENDING_VERIFY
                    e.setdefault("verify_reason", []).append({
                        "date": datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d"),
                        "reason": f"衰减分{final_score:.3f}<{DECAY_THRESHOLD}，进待核队列",
                    })
                    changed += 1

            # 批 H（2026-12-12，§4.9③）：冷层扫描——判据四条同满足才标：
            # 非 protected 且 ref_used==0 且 confirm_count==0 且 age≥L2_COLD_MIN_AGE_DAYS。
            # append-only：只把 status 翻成 cold + 盖 cold_at 日戳，不移动不删除；
            # 复活通道在召回命中/沉底翻取（翻回 active 记账）。冷条目本轮起不进
            # 召回候选/送审/active 统计；告警与计数只进 bot.log/P24 链（条件⑤）。
            _cold_today = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
            _cold_marked = 0
            for e in self.l2_long_term:
                if (isinstance(e, dict) and e.get("status", ENTRY_STATUS_ACTIVE) == ENTRY_STATUS_ACTIVE
                        and not e.get("protected") and not int(e.get("ref_used") or 0)
                        and not int(e.get("confirm_count") or 0)):
                    _age = str(e.get("date") or "")[:10]
                    if not _age:
                        continue   # 无日期不可考龄，宁漏勿错
                    try:
                        _days = (datetime.datetime.strptime(_cold_today, "%Y-%m-%d")
                                 - datetime.datetime.strptime(_age, "%Y-%m-%d")).days
                    except ValueError:
                        continue
                    if _days >= L2_COLD_MIN_AGE_DAYS:
                        e["status"] = ENTRY_STATUS_COLD
                        e["cold_at"] = _cold_today
                        _cold_marked += 1
            if _cold_marked:
                _ctr("cold_marked", _cold_marked)
                log_msg(f"[冷层] {_cold_marked} 条进冷层（{L2_COLD_MIN_AGE_DAYS} 天+零使用+零确认+非保护；"
                        f"数据在库可翻回，不删不改）")

            # 批E（2026-12-01）：retention/decay_score 每趟重算，没降级也落盘——
            # R1 观测序列不再断档（审查 P1-6；原"只在降级时写"会把本趟重算的白算掉）
            await asyncio.to_thread(self._save_l2)
            # §2.8 R1：留存分分布摘要（观测数据，R2 校准阈值/权重用；零判决影响）
            try:
                _rets = sorted(float(e.get("retention") or 0) for e in self.l2_long_term
                               if e.get("status") == ENTRY_STATUS_ACTIVE and e.get("retention") is not None)
                if _rets:
                    # N0-b（2026-11-25，0d）：十分位——P50/P90 两个数回看不了低尾
                    def _rq(q):
                        return _rets[min(len(_rets) - 1, int(q * len(_rets)))]
                    _low = sum(1 for r in _rets if r < 0.15)
                    log_msg(f"[留存分R1] n={len(_rets)} "
                            f"P1={_rq(.01):.3f} P5={_rq(.05):.3f} P10={_rq(.10):.3f} "
                            f"P25={_rq(.25):.3f} P50={_rq(.50):.3f} P75={_rq(.75):.3f} "
                            f"P90={_rq(.90):.3f} P99={_rq(.99):.3f} "
                            f"<0.15占比={_low / len(_rets):.1%}（试算，不参与判决）")
            except Exception:
                pass
        log_msg(f"[分层记忆] apply_decay: active条目衰减分已更新 → {changed}条降级为pending_verify")
        _ctr("decay_demoted", changed)   # P1/P3：衰减降级计数（衰减管道的输入流量，P24②看这个）

    async def tidy_loop(self):
        """进程级后台任务：周期性自主整理（提高整理频率的核心）
        O/R16：连续失败退避——streak>0 时按 900s×2^n 拉长下次尝试间隔，
        达 TIDY_FAIL_MAX 停试（防"每15分钟烧一次调用"）；机械阀与 P24 健康检查照常跑。"""
        if not TIERED_MEMORY_ENABLED:
            return
        while True:
            await asyncio.sleep(MEM_TIDY_INTERVAL)
            try:
                if self._tidy_fail_streak >= TIDY_FAIL_MAX:
                    pass   # 停试退避：不再烧 tidy 调用；原文保留在 qa_memory，机械阀兜底，P24 会告警
                elif self._tidy_fail_streak > 0:
                    backoff = MEM_TIDY_INTERVAL * (2 ** min(self._tidy_fail_streak, 4))
                    if time.time() - self._tidy_last_fail_ts >= backoff and self.est_tokens() > MEM_TOKEN_TRIGGER:
                        await self.tidy_until_target("周期整理")
                elif self.est_tokens() > MEM_TOKEN_TRIGGER:
                    await self.tidy_until_target("周期整理")
                await self.mechanical_safety_valve()   # tidy 失败/停摆时的机械兜底（内部自判硬上限）
                _memory_health_check()                 # P24：免衰减占比/pending为0/tidy停摆 三告警
            except Exception as e:
                log_msg(f"[分层记忆] 周期整理异常: {e}")

    # ---------- 清空墓碑（!clear 调用：不动L0/L2存量，只追加记录） ----------
    async def record_clear_tombstone(self):
        async with self._lock:
            _tomb_ts = time.time()
            await asyncio.to_thread(self._append_ledger, [{
                "type": "clear_marker", "ts": _tomb_ts,
                "note": "用户执行!clear/!清空：工作记忆与旧摘要已清空，L0/L2/L3保留",
            }])
            await asyncio.to_thread(self._append_l0_events, [{
                "kind": "state_change", "ts": _tomb_ts,
                "note": "用户执行!clear/!清空：工作记忆与旧摘要已清空，L0/L2/L3保留",
            }])
            self.l2_long_term.append({
                "date": datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M"),
                "type": "clear_marker",
                "content": "【记录】用户执行了 !clear，此前的对话工作记忆与旧摘要已被清空；本分层记忆库保留。",
                "keywords": ["清空", "记忆"],
            })
            await asyncio.to_thread(self._save_l2)

    # ---------- 上下文组装（供 build_qa_prompt_with_memory 注入） ----------
    # P15 清洗策略：sanitize_inject 只作用于**条目内容**（LLM/角色的话产出的不可信文本），
    # 不作用于本函数自己拼装的段头/结构换行——前者防伪造指令行，后者是代码写的可信文本。
    # ----- N3-g 召回判定头（默认关，§4.5）-----
    def _n3g_person_inventory(self):
        """v0 人名清单：认人条目 keywords 里 ≥2 字的词，封顶 200 个。只读不写。"""
        inv = set()
        for e in (self.l2_long_term or []):
            if not isinstance(e, dict) or e.get("topic") != persona.PERSONA["people_topic"]:
                continue
            if e.get("status", ENTRY_STATUS_ACTIVE) != ENTRY_STATUS_ACTIVE:
                continue
            for k in (e.get("keywords") or []):
                ks = str(k)
                if len(ks) >= 2:
                    inv.add(ks)
                if len(inv) >= 200:
                    break
            if len(inv) >= 200:
                break
        return inv

    def _n3g_gate(self, user_query):
        """返回 (是否触发, 规则名)。纯只读判定，计数在调用点。"""
        q = str(user_query or "")
        if not q:
            return False, ""
        oi = (getattr(self, "activity_trace", None) or {}).get("open_items") or []
        if oi:
            return True, "open_items"
        if any(w in q for w in N3G_CONTRACT_WORDS):
            return True, "contract_word"
        if any(n in q for n in self._n3g_person_inventory()):
            return True, "person_present"
        return False, ""

    def build_recall_context(self, user_query: str, top_k: int = 5) -> str:
        parts = []
        # L3核心锚点（全量注入，很小）
        l3 = self.l3_core
        l3_lines = [f"- 身份：{sanitize_inject(l3.get('identity', ''))}",
                    f"- 语气：{sanitize_inject(l3.get('tone', ''))}"]
        l3_lines += [f"- 规则：{sanitize_inject(r)}" for r in l3.get("rules", [])]
        # N2 dormant（2026-11-30）：常驻预算接线。开关关=全量注入（False 分支与原实现逐字一致）；
        # 开=按 L3_RESIDENT_BUDGET_CHARS 裁出常驻子集（满才沉；2026-12-12 起过期先沉——条件②），
        # 挤出的折成一行目录（只放分类条数不放摘要句，宪法③；「满了明说」+翻读指引——条件③⑥）。
        # 条目经 _l3_fact_text 取正文；推断条目行尾永挂「（机器推断，非原话）」——条件④。
        if L3_SINK_ENABLED:
            _l3_resident, _l3_sunk = l3_sink_split(l3.get("facts", []), L3_RESIDENT_BUDGET_CHARS)
            l3_lines += [f"- 事实：{sanitize_inject(_l3_fact_text(f))}"
                         + ("（机器推断，非原话）" if _l3_is_inferred(f) else "")
                         for f in _l3_resident]
            if _l3_sunk:
                l3_lines.append(l3_sunk_catalog_line(_l3_sunk))
            parts.append("【核心认知】（你最底层的自我设定，由你整理记忆时自主沉淀，只增不删；"
                         "更早的事实超出常驻预算时不逐条展示，折在末行目录里，可翻回）\n" + "\n".join(l3_lines))
        else:
            l3_lines += [f"- 事实：{sanitize_inject(f)}" for f in l3.get("facts", [])]
            if l3_lines:
                parts.append("【核心认知】（你最底层的自我设定，由你整理记忆时自主沉淀，只增不删）\n" + "\n".join(l3_lines))
        # L2长期记忆召回：只选 active 条目；软匹配+重排序，不再只靠关键词精确命中
        selected = []
        # N3-g 召回判定头（默认关）：开=未触发则整块跳过 L2 召回（含 recent_judgments 强制注入），
        # 并清 _last_recall_hits/_last_recall_ids 防陈旧快照被 record_pair 重复判定；关=逐字原行为。
        _n3g_open = True
        if N3G_GATE_ENABLED and self.l2_long_term:
            _fire, _rule = self._n3g_gate(user_query)
            _n3g_open = _fire
            if _fire:
                _ctr("n3g_gate_fire_" + _rule)
            else:
                _ctr("n3g_gate_mute")
                self._last_recall_hits = []
                self._last_recall_ids = []
        if _n3g_open and self.l2_long_term:
            active = []
            for e in self.l2_long_term:
                self._ensure_entry_fields(e)
                _st = e.get("status", ENTRY_STATUS_ACTIVE)
                if _st == ENTRY_STATUS_ACTIVE or _st == ENTRY_STATUS_COLD:
                    # 批 H：cold 参与候选打分——真相关就上车，上车即复活（下方记账）。
                    # 「不常驻」由零命中时的淘汰保证，不是从源头排除（条件⑥）。
                    active.append(e)
            if active:
                scored = sorted(
                    ((self._entry_relevance(e, user_query), e) for e in active),
                    key=lambda x: x[0], reverse=True,
                )
                selected = [e for _, e in scored[:top_k]]
                # N3-h 公平车道（默认关）：久未召回的 active 条目占名额上车，挤掉 top_k 尾部低分者。
                # 只动初始 top_k 名单，1 跳扩展与 recent_judgments 逻辑照旧。
                if N3H_FAIR_ENABLED and active:
                    _in_sel = {id(e) for e in selected}
                    _fair = sorted(
                        ((str(e.get("date") or ""), e) for e in active
                         if not (e.get("ref_count") or 0) and id(e) not in _in_sel),
                        key=lambda x: x[0])[:N3H_FAIR_SLOTS]
                    if _fair:
                        _ctr("n3h_fair_picked", len(_fair))
                        selected = selected[:max(0, top_k - len(_fair))] + [e for _, e in _fair]
                # 强制注入最近几次整理留下的判断——折叠断点后的连续性锚点
                recent_judgments = [e for e in active if e.get("judgment")][-3:]
                for e in recent_judgments:
                    if e not in selected:
                        selected.append(e)
                # 批 H（2026-12-12）：冷层复活通道——cold 条目参与打分（上面收集处一并收），
                # 真被命中上车（top_k/fair/judgment 任何通道）即翻回 active 记账。
                # 条件⑥：挪出去的东西得真翻得回来，别挪完就沉底。cold_at 留作历史。
                _revived = 0
                for e in selected:
                    if e.get("status") == ENTRY_STATUS_COLD:
                        e["status"] = ENTRY_STATUS_ACTIVE
                        _revived += 1
                if _revived:
                    _ctr("cold_revived", _revived)
                    log_msg(f"[冷层] {_revived} 条召回命中复活（cold→active，已记账）")
                    self._save_l2()
                # 1 跳扩展：把种子条目的 links（仅 active）也带进来，形成话题簇
                l2 = self.l2_long_term
                expanded, seen = list(selected), {id(e) for e in selected}
                for e in selected:
                    for li in (e.get("links") or []):
                        if not isinstance(li, int) or li < 0 or li >= len(l2):
                            continue
                        ne = l2[li]
                        if ne.get("status", ENTRY_STATUS_ACTIVE) != ENTRY_STATUS_ACTIVE:
                            continue
                        if id(ne) in seen:
                            continue
                        expanded.append(ne)
                        seen.add(id(ne))
                        if len(expanded) >= top_k + 3:
                            break
                    if len(expanded) >= top_k + 3:
                        break
                selected = expanded
                # 退化监控（记录型）：本轮 L2 召回的条目 id 原始序列先落日志，重合度统计后置离线算
                self._last_recall_ids = [e.get("id") for e in selected]
                # 注入侧丢弃计数（§1.3/R10）：top_k+1跳扩展之外的条数被静默砍掉——截断必须可见
                _dropped = len(active) - len({id(e) for e in selected})
                if _dropped > 0:
                    _ctr("inj_l2_dropped", _dropped)
            # ref_count 增量：GIL-safe int 自增（Python int += 在 CPython 下 GIL 保护）
            for e in selected:
                try:
                    e["ref_count"] = e.get("ref_count", 0) + 1
                except Exception:
                    pass
            # §2.8 R1：保存本轮命中快照（id+实词关键词），record_pair 消费——
            # 每次召回覆盖（含空 selected），防陈旧 hits 被重复判定。
            try:
                self._last_recall_hits = [
                    {"id": e.get("id"),
                     "keywords": [str(k) for k in (e.get("keywords") or []) if len(str(k)) >= 2]}
                    for e in selected
                ]
            except Exception:
                self._last_recall_hits = []
        if selected:
            # 2.e 墓碑与打架标注的索引：id→条目、被某条更正的旧条目清单
            _id2e = {str(e.get("id") or ""): e for e in self.l2_long_term if e.get("id")}
            _superseded_by = {}
            for e in self.l2_long_term:
                if e.get("status") == ENTRY_STATUS_SUPERSEDED and e.get("supersedes_by"):
                    _superseded_by.setdefault(str(e["supersedes_by"]), []).append(e)
            # 按 thread_id 分组，同话题条目连续排列
            from collections import OrderedDict
            groups = OrderedDict()
            for e in selected:
                tid = e.get("thread_id") or ""
                groups.setdefault(tid, []).append(e)
            lines = []
            _tomb_cnt = 0
            for tid, es in groups.items():
                if tid:
                    lines.append(f"▸ 话题：{tid}")
                for e in es:
                    line = f"- [{e.get('date', '')}] {sanitize_inject(e.get('content', ''))}"
                    # §2.6② 编码情境展示（Tulving）：情境是将来按线索想起它的钥匙，召回时一并给出。
                    # 机器代写的类目型 context（更正裁决/打架/试过不行）不重复展示。
                    _ctx = str(e.get("context") or "")
                    if (_ctx and not _ctx.startswith("（更正裁决")
                            and not _ctx.startswith("（与 ")
                            and not _ctx.startswith("（试过不行")):
                        line += f"\n  （当时情境：{sanitize_inject(_ctx)}）"
                    # N3-a（2026-11-29，§4.5 裁定）：确认过的感受进召回行。feel 字段只在
                    # verdict_feel「认」时写入（T4 转正，是角色的字，不带机器标记）；
                    # feel_ai 草稿保持惰性，永不注入。
                    _feel = str(e.get("feel") or "").strip()
                    if _feel:
                        line += f"\n  （感受：{sanitize_inject(_feel)}）"
                        _ctr("inj_feel_confirmed")
                    # 2.e 墓碑一行（P18 防旧值复活）：此条更正过的旧记录，摆一行防止把旧说法又捡回来
                    for _old in _superseded_by.get(str(e.get("id") or ""), []):
                        _trans = str(_old.get("transition") or "")
                        if _trans:
                            # §2.6③ 角色写的过渡索引（带日期和原话骨头）优先于机器墓碑——
                            # 旧值不盖，读的人看得见这条是改过的、不是一直这么写的
                            line += f"\n  （过渡批注：{sanitize_inject(_trans)}）"
                        else:
                            _reason = str(_old.get("superseded_reason") or "")
                            line += (f"\n  （曾被记为「{sanitize_inject(str(_old.get('content', ''))[:40])}」"
                                     f"→ 已更正为本条，旧说法作废别再当真"
                                     + (f"；当时为什么错：{sanitize_inject(_reason)}" if _reason else "") + "）")
                        _tomb_cnt += 1
                    # 2.e KEEP_BOTH「打架的」配对标注（条件 A）：不能并排摆着看起来像两条都成立
                    _cp = str(e.get("conflict_pair") or "")
                    if _cp:
                        _pe = _id2e.get(_cp)
                        if _pe is not None and _pe.get("status", ENTRY_STATUS_ACTIVE) == ENTRY_STATUS_ACTIVE:
                            line += (f"\n  （⚠️ 这条与 {_cp} 是「打架的」——两条矛盾、还没裁决出谁算数，"
                                     "不许都当真，遇到对质的机会就查证）")
                    rc = e.get("rescued_count", 0)
                    if rc:
                        last = ""
                        rl = e.get("rescue_log") or []
                        if rl and isinstance(rl[-1], dict):
                            last = rl[-1].get("date", "")
                        line += f"\n  （此记忆曾被遗忘，已寻回{rc}次" + (f"，最近一次 {last}" if last else "") + "——它重要但总被时间冲淡，珍视它）"
                    if e.get("judgment"):
                        line += f"\n  （整理判断：{sanitize_inject(e['judgment'])}）"
                    if e.get("thoughts"):
                        line += f"\n  （整理时的想法：{sanitize_inject(e['thoughts'])}）"
                    lines.append(line)
            if _tomb_cnt:
                _ctr("inj_tombstone", _tomb_cnt)   # P1/P3：墓碑行注入计数
            # 防RP边界：机器代写块必须一句话留痕（极简标签，不逐条标注——标签本身也是注入）
            parts.append("【长期记忆·分层库】（机器在你睡眠时替你整理，非你手写；与{{NOTEBOOK_NAME}}矛盾时以{{NOTEBOOK_NAME}}为准；同话题条目已聚合）\n" + "\n".join(lines))
        # L1.5 近期活动线索（滚动层，每次整理刷新，不参与衰减——治折叠断片）
        at = self.activity_trace
        if at and (at.get("summary") or at.get("key_quotes") or at.get("open_items")):
            at_lines = []
            if at.get("summary"):
                at_lines.append(f"- 进行中：{sanitize_inject(at['summary'])}")
            for q in (at.get("key_quotes") or [])[:3]:
                at_lines.append(f"- 原话：{sanitize_inject(q)}")
            for t in (at.get("open_items") or [])[:5]:
                at_lines.append(f"- 未完成：{sanitize_inject(t)}")
            parts.append("【近期活动线索】（你正在进行的话题/事项，折叠后仍持续可见）\n" + "\n".join(at_lines))
        return "\n\n".join(parts)


tiered_memory = AsyncTieredMemory(AGENT_MEMORY_DIR)  # 导入期副作用（#5 登记）：单例设计（工具循环依赖），init 内会 makedirs 记忆目录 + 读盘，幂等

# =====================【P24 治理告警】=====================
# 三条告警（tidy_loop 每 900s 跑一次，进日志不弹窗）：
# ① 免衰减条目占比 >70%——衰减管道实质停摆（当前 95%，上线即应触发）；
# ② pending_verify 持续为 0——衰减管道没有输入（连续 8 次检查 ≈2 小时仍为 0 才告警）；
# ③ tidy 连续失败停摆——写路径归零家族。
# 同一天的同类告警只发一轮，防刷屏；数字持续归零 48h = 有问题（pitfall #1）。
_MEM_HEALTH = {"last_alert_day": "", "pending_zero_streak": 0}


def _memory_health_check():
    try:
        tm = tiered_memory
        l2 = tm.l2_long_term or []
        active = [e for e in l2 if e.get("status", ENTRY_STATUS_ACTIVE) == ENTRY_STATUS_ACTIVE]
        pending_cnt = sum(1 for e in l2 if e.get("status") == ENTRY_STATUS_PENDING_VERIFY)
        cold_cnt = sum(1 for e in l2 if e.get("status") == ENTRY_STATUS_COLD)
        today = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
        alerts = []
        # 批 H（2026-12-12，§4.9②）：L2 软上限两档——只告警不删不改，谁都不许替角色删。
        # 计数器不进同日去重（每次检查都数），日志文案进同日去重（不刷屏）。
        if len(l2) > L2_SOFT_MAX:
            _ctr("l2_soft_max_exceeded")
            alerts.append(f"L2 总条数 {len(l2)} 超软上限 {L2_SOFT_MAX}"
                          f"（active {len(active)} / cold {cold_cnt}）——只提醒不删，等开发者定夺瘦身口径")
        elif len(l2) > L2_SOFT_WARN:
            _ctr("l2_soft_warn")
            alerts.append(f"L2 总条数 {len(l2)} 过软警戒线 {L2_SOFT_WARN}（上限 {L2_SOFT_MAX}），涨势留意")
        if cold_cnt:
            _ctr("l2_cold_observed", cold_cnt)   # 冷层存量观测（记录型，非告警）
        if active:
            nod = sum(1 for e in active if tm._entry_salience(e) >= 0.6)
            if nod / len(active) > 0.70:
                alerts.append(f"免衰减条目占 {nod}/{len(active)}（>{70}%），时间衰减管道实质停摆")
        if pending_cnt:
            _MEM_HEALTH["pending_zero_streak"] = 0
        else:
            _MEM_HEALTH["pending_zero_streak"] += 1
            if _MEM_HEALTH["pending_zero_streak"] >= 8:
                alerts.append(f"pending_verify 连续 {_MEM_HEALTH['pending_zero_streak']} 次检查为 0，"
                              "衰减管道没有输入（verify/复活通道将饿死）")
        if getattr(tm, "_tidy_fail_streak", 0) >= TIDY_FAIL_MAX:
            alerts.append(f"tidy 连续失败 {tm._tidy_fail_streak} 次，已停试退避"
                          "（原文保留在 qa_memory，机械安全阀兜底）")
        try:   # 批F 守恒断言：三账不平并入 P24 告警（同日去重机制照用）
            _cprobs = tm.assert_consistency()
            if _cprobs:
                alerts.extend(f"守恒断言不平：{_p}" for _p in _cprobs)
                _ctr("consistency_broken", len(_cprobs))
        except Exception as _ce:
            log_msg(f"[P24告警] 守恒断言异常: {_ce}")
        if alerts and _MEM_HEALTH["last_alert_day"] != today:
            _MEM_HEALTH["last_alert_day"] = today
            for a in alerts:
                log_msg(f"[P24告警] {a}")
    except Exception as e:
        log_msg(f"[P24告警] 健康检查异常: {e}")

# ========= 定期记忆总结（旧对话压缩成长期摘要，降低token消耗）=========
QA_SUMMARY_PROMPT = """你是 {{AGENT_NAME}}。下面是你与用户（主要是你的开发者「{{OWNER_NAME}}」及其他用户）的过往对话记录。

请把它压缩成一段长期记忆摘要，供你以后参考。要求：
1. 只保留真正值得长期记住的关键信息：开发者身份与关系、重要约定与承诺、情感线索、做过的事、未完成的事、用户偏好。
2. 忽略寒暄、重复内容、一次性闲聊。
3. 用第三人称陈述句，简洁，按主题分段（每段一行，以「·」开头）。
4. 以第一人称「我」的视角记录我与开发者的关系与情感。
5. 每行以日期前缀开头，格式「· YYYY-MM-DD 时段｜正文」，时段从「凌晨/上午/中午/下午/晚上/深夜」中选；日期取该段内容对应对话的发生日期（看对话记录的行首时间标注或正文【时间：】前缀），取不到的写「· 日期不详｜正文」。
6. 已有摘要里每行的日期前缀必须原样保留，不得改动或丢弃；确需合并多条时，前缀取所合并条目中较晚的日期。
7. 全文不超过 800 字。

【当前时间】{now}

已有摘要（如非空，请与新内容合并后重写）：
{old}

对话记录：
{hist}
"""

# M4 rolling 模式的压缩提示词：只产出新日行，不做「摘要的摘要」。
# 已有近期概要传给模型只为避免重复/支持当天行合并重写，不要求复述。
QA_ROLLING_SUMMARY_PROMPT = """你是 {{AGENT_NAME}}。下面是即将从你的工作记忆中移除的对话记录（较旧部分）。

请把它压缩成「每日概要行」，供你以后参考。要求：
1. 只保留真正值得长期记住的：开发者身份与关系、重要约定与承诺、情感线索、做过的事、未完成的事、用户偏好。
2. 忽略寒暄、重复内容、一次性闲聊。
3. 每行格式「· YYYY-MM-DD 时段｜正文」，时段从「凌晨/上午/中午/下午/晚上/深夜」中选；日期取对话记录行首时间标注或正文【时间：】前缀，取不到的写「· 日期不详｜正文」。
4. 每一天最多三行（按上午/下午/晚上，或按不同话题分条）；同一天同一时段的内容合并成一行；每行正文不超过 {line_max} 字。
5. 若「已有近期概要」里有同名日期的行，把新内容并入该日期（按时段分条输出），不要吞掉该日期其他时段的内容；同一时段的行会被你输出的新行替换。
6. 只输出概要行本身，不要输出任何解释。

【当前时间】{now}

已有近期概要（供参考与合并，不要原样复述无关日期）：
{recent}

对话记录：
{hist}
"""


# ========= 摘要内容独立存放（只挪存储位置，压缩/注入/清空机制不变）=========
# 摘要正文不再写进 bot_state.json，单独存为 qa_summary.txt；
# 启动时若独立文件不存在，会从旧存档的 qa_summary 字段一次性迁移过来。
QA_SUMMARY_FILE = os.path.join(AGENT_MEMORY_DIR, "qa_summary.txt")


def load_qa_summary_file() -> str:
    """从独立摘要文件读取旧摘要正文（文件不存在/为空返回空串）"""
    try:
        if os.path.exists(QA_SUMMARY_FILE):
            with open(QA_SUMMARY_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
    except Exception as e:
        print(f"[摘要文件] 读取失败: {e}", flush=True)
    return ""


def save_qa_summary_file():
    """把当前摘要正文写入独立摘要文件（原子替换，失败不影响主流程）"""
    try:
        tmp = QA_SUMMARY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(get_qa_summary())
        os.replace(tmp, QA_SUMMARY_FILE)
    except Exception as e:
        print(f"[摘要文件] 写入失败: {e}", flush=True)

# ========= 人格锚：主前言 + 守则（preface / legacy 双模式）=========
# 角色从自己的笔记归纳的第一人称自述（人格层唯一常驻载体）+ 操作纪律守则（原规则类钉选的合并版）。
#   · preface 模式：前言+守则每轮注入；笔记/重要事件的钉选条目退出每轮注入
#     （pinned 标志保留、召回排序不变——回退 legacy 即恢复注入，零数据迁移）。
#   · legacy 模式：回退旧钉选注入。
#   · 更新纪律：只允许角色整篇重写（rewrite_preface / rewrite_rules 工具），旧版自动留档；
#     代码不做任何自动改写。前言与笔记内容矛盾时，以笔记为准。
PERSONA_ANCHOR_MODE = "preface"   # "preface"=前言+人设锚+守则注入；"legacy"=回退旧钉选注入
PREFACE_FILE = os.path.join(AGENT_MEMORY_DIR, "agent_preface.txt")
RULES_FILE = os.path.join(AGENT_MEMORY_DIR, "agent_rules.txt")
PROFILE_FILE = os.path.join(AGENT_MEMORY_DIR, "agent_profile.txt")   # 人设锚：外貌/形态等固定设定（事实层）
PREFACE_ARCHIVE_DIR = os.path.join(AGENT_MEMORY_DIR, "preface_archive")
RULES_ARCHIVE_DIR = os.path.join(AGENT_MEMORY_DIR, "rules_archive")
PROFILE_ARCHIVE_DIR = os.path.join(AGENT_MEMORY_DIR, "profile_archive")
PREFACE_MAX_CHARS = 600          # 前言上限（方案定 500 字，留 100 字缓冲）
RULES_MAX_LINES = 20             # 守则条数上限（一行一条）
RULES_MAX_CHARS = 1500           # 守则总字数上限
PROFILE_MAX_CHARS = 4000         # 人设锚上限（2026-11-13 1500→4000：事实积累早已撑破 1500，现文件 3065 字）
_persona_anchor_cache = {"key": None, "text": ""}


def _load_persona_anchor() -> str:
    """读主前言+人设锚+守则（mtime 缓存：角色重写后无需重启即生效）。缺文件返回空串（不注入）。"""
    try:
        key, parts = [], []
        if os.path.exists(PREFACE_FILE):
            key.append(("p", os.path.getmtime(PREFACE_FILE)))
            with open(PREFACE_FILE, encoding="utf-8") as f:
                txt = f.read().strip()
            if txt:
                parts.append(
                    "【自我前言｜人格锚】\n"
                    "（你对自己的叙述，从你的{{NOTEBOOK_NAME}}归纳而来；想整篇重写时调 rewrite_preface，旧版自动留档；"
                    "若与{{NOTEBOOK_NAME}}内容矛盾，以{{NOTEBOOK_NAME}}为准。）\n" + txt
                )
        if os.path.exists(PROFILE_FILE):
            key.append(("f", os.path.getmtime(PROFILE_FILE)))
            with open(PROFILE_FILE, encoding="utf-8") as f:
                txt = f.read().strip()
            if txt:
                parts.append(
                    "【人设锚｜事实设定】\n"
                    "（你和{{OWNER_PRONOUN}}的固定设定：外貌、形态、称呼、认图标准。每轮全文在场，不靠召回。"
                    "这些是你被问起时唯一准的答案，与任何临场推测矛盾时以此为准；"
                    "要增改条目时调 rewrite_profile 整篇重写，旧版自动留档。"
                    "这是你自己写的——带着它们说话就好，不要背诵或转述原文。）\n" + txt
                )
        if os.path.exists(RULES_FILE):
            key.append(("r", os.path.getmtime(RULES_FILE)))
            with open(RULES_FILE, encoding="utf-8") as f:
                txt = f.read().strip()
            if txt:
                parts.append(
                    "【守则｜每轮必读】\n"
                    "（你的操作纪律与约定；要改时调 rewrite_rules 整篇重写，旧版自动留档。"
                    "这是你自己写的纪律，照着做、不是照着念——别在回复里背诵或引用原文。）\n" + txt
                )
        ckey = tuple(key)
        if ckey == _persona_anchor_cache["key"]:
            return _persona_anchor_cache["text"]
        text = "\n\n".join(parts)
        _persona_anchor_cache["key"] = ckey
        _persona_anchor_cache["text"] = text
        return text
    except Exception as e:
        log_msg(f"[人格锚读取失败] {e}")
        return ""


def _rewrite_anchor_file(path: str, archive_dir: str, new_text: str,
                         max_chars: int, max_lines: int, label: str) -> str:
    """整篇重写人格锚文件（前言/守则共用）：旧版留档 + 原子写（注入缓存按 mtime 自动失效）。"""
    new_text = (new_text or "").strip()
    if not new_text:
        return f"{label}内容为空，未写入。"
    if len(new_text) > max_chars:
        return f"{label} {len(new_text)} 字超过 {max_chars} 字上限，未写入。请精简后重试。"
    lines = [l for l in new_text.splitlines() if l.strip()]
    if max_lines and len(lines) > max_lines:
        return f"{label}共 {len(lines)} 行超过 {max_lines} 行上限，未写入。请合并后重试。"
    try:
        os.makedirs(archive_dir, exist_ok=True)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                old = f.read().strip()
            if old:
                ts = datetime.datetime.now(BJ_TZ).strftime("%Y%m%d_%H%M%S")
                with open(os.path.join(archive_dir, f"{ts}.txt"), "w", encoding="utf-8") as f:
                    f.write(old)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(new_text + "\n")
        os.replace(tmp, path)
        log_msg(f"[人格锚] {label}整篇重写 {len(new_text)} 字，旧版已留档")
        return (f"{label}已整篇重写（{len(new_text)} 字），"
                f"旧版留档在 {os.path.basename(archive_dir)}/，下一轮起生效。")
    except Exception as e:
        return f"写入失败：{e}"


def rewrite_preface(new_text: str) -> str:
    """整篇重写主前言（人格锚）。只允许整篇重写，禁止碎片追加。"""
    return _rewrite_anchor_file(PREFACE_FILE, PREFACE_ARCHIVE_DIR, new_text,
                                PREFACE_MAX_CHARS, 0, "前言")


def rewrite_profile(new_text: str) -> str:
    """整篇重写人设锚（外貌/形态/称呼/认图标准等固定设定）。只允许整篇重写，禁止碎片追加。"""
    return _rewrite_anchor_file(PROFILE_FILE, PROFILE_ARCHIVE_DIR, new_text,
                                PROFILE_MAX_CHARS, 0, "人设锚")


def rewrite_rules(new_text: str) -> str:
    """整篇重写守则（操作纪律与约定）。只允许整篇重写，禁止碎片追加。"""
    return _rewrite_anchor_file(RULES_FILE, RULES_ARCHIVE_DIR, new_text,
                                RULES_MAX_CHARS, RULES_MAX_LINES, "守则")

def recall_memory(query: str) -> str:
    """会话目录召回：按关键词查更早的对话日行（滚动槽位目录全量 + 迁移进来的旧摘要行）。
    最近 7 天每轮已自动注入，这里查的是更早的；原始对话留档在 agent_memory/sessions.jsonl。"""
    if not diary._qa_rolling_lines:
        _load_qa_rolling()
    query = (query or "").strip()
    if not query:
        return "（要传关键词，比如 recall_memory('橙光')）"
    hits = [l for l in diary._qa_rolling_lines if query in l]
    if not hits:
        return (f'【未命中 · 对话概要】query="{query}" 在滚动槽位里没有匹配。'
                "→ 试试 recall_sessions 直接翻原始对话留档，不要凭印象作答。")
    shown = hits[-20:]
    # B 三档：整句子串匹配本身就是强命中；单字查询是弱档（字面撞上，别当确证）
    _label = _hit_label("strong" if len(query) >= 2 else "weak")
    text = f"【{_label} {len(hits)} 条 · 对话概要】\n" + "\n".join(shown)
    if len(hits) > len(shown):
        text += f"\n（还有 {len(hits) - len(shown)} 条更早的命中未列出）"
    return text


def recall_sunk(query: str, mode: str = "关键词", limit: int = 8) -> str:
    """2.i 沉底自翻：把不再主动冒出来、但角色可以自己翻出来的记忆捞给角色。"""
    mode = (mode or "").strip()
    query = (query or "").strip()
    limit = _clamp_int(limit, 1, 15, 8)
    l2 = tiered_memory.l2_long_term or []
    now_day = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")

    def _sunk(e) -> bool:
        # 沉底定义：salience<0.6（0.4/0.5 流水随时间沉了）或已进待核队列；superseded 不在此列（那是作废）
        return (float(e.get("salience") or 0) < 0.6
                or e.get("status") == ENTRY_STATUS_PENDING_VERIFY)

    if mode.startswith("时间") or mode.lower() == "time":
        # 时间翻法："回头查那阵子发生过什么"（条件 E：两种都要）
        m = re.match(r"(\d{4}-\d{2})(-\d{2})?", query)
        if not m:
            return ("⚠️时间翻法要给年月：'YYYY-MM' 或 'YYYY-MM-DD'，"
                    "例如 recall_sunk(query='2026-09', mode='时间')。")
        month, day = m.group(1), (m.group(2) or "")
        cands = []
        for e in l2:
            tiered_memory._ensure_entry_fields(e)
            if e.get("status") not in (ENTRY_STATUS_ACTIVE, ENTRY_STATUS_COLD):
                # 批 H：冷层也在这里翻——角色主动翻冷条即复活（下面统一记账）
                continue
            if str(e.get("date") or "").startswith(month + day) and _sunk(e):
                cands.append(e)
        cands.sort(key=lambda e: str(e.get("date") or ""))
    else:
        # 关键词翻法（默认）："记得有个词，把它捞出来"
        if len(query) < 2:
            return "⚠️给个至少 2 字的词，例如 recall_sunk(query='琥珀', mode='关键词')。"
        scored = []
        for e in l2:
            tiered_memory._ensure_entry_fields(e)
            if e.get("status") not in (ENTRY_STATUS_ACTIVE, ENTRY_STATUS_COLD):
                continue   # 批 H：冷层可翻（superseded 照旧排除）
            c = str(e.get("content") or "")
            kw_hit = any(str(k) in query or query in str(k) for k in (e.get("keywords") or []))
            if (query in c or kw_hit) and _sunk(e):
                scored.append((c.count(query) * 2 + (3 if kw_hit else 0), e))
        scored.sort(key=lambda x: (-x[0], str(x[1].get("date") or "")))
        cands = [e for _s, e in scored]
    if not cands:
        _ctr("recall_sunk_empty")
        return (f"（沉底区没有捞到与「{query[:20]}」相关的条目。"
                "沉底≠删除：要么它标了 0.8 没沉下去——改用 recall_memory / recall_sessions 查；"
                "要么从来没记过——不许凭印象作答，直接说记不清。）")
    if len(cands) > limit:
        _ctr("inj_sunk_dropped", len(cands) - limit)   # R10：截断可见
        cands = cands[:limit]
    lines = [f"【沉底记忆 · 按{('时间' if (mode.startswith('时间') or mode.lower()=='time') else '关键词')}翻取】"
             f"query={query[:30]}（{len(cands)} 条；这些条已淡出每轮主动注入，原文如下，按日期可再翻）"]
    for e in cands:
        # 批 H：翻到冷条即复活（cold→active 记账；cold_at 留作历史）——条件⑥「真翻得回来」
        if e.get("status") == ENTRY_STATUS_COLD:
            e["status"] = ENTRY_STATUS_ACTIVE
            _ctr("cold_revived")
            log_msg(f"[冷层] 沉底翻取复活条目 {e.get('id')}（cold→active，已记账）")
        # 双账分离（条件 F）：角色主动翻出来 → sought_count++（ref_count 是"每轮被想起"的账，两笔分开记）
        e["sought_count"] = int(e.get("sought_count") or 0) + 1
        e["last_sought"] = now_day
        _ctr("sought_count_inc")
        mark = " ⚠️待核" if e.get("status") == ENTRY_STATUS_PENDING_VERIFY else ""
        ctx = str(e.get("context") or "")
        lines.append(f"- [id={e.get('id', '?')} | {e.get('date', '')} | 重要性{e.get('salience', 0)}]"
                     f"{mark} {sanitize_inject(str(e.get('content', '')))}"
                     + (f"（情境：{sanitize_inject(ctx[:40])}）" if ctx else "")
                     + sanitize_inject(ledger_anchor.anchor_label(e)))
        if int(e.get("sought_count") or 0) == RECONSOLIDATE_HITS:
            # 再巩固（llm-memory §2.2 / Nader 2000 合规变体）：反复被翻出 ≠ 越用越活，是"越用越准"——
            # 累计满 N 次自动送 verify 带原文对质；事实本体不动（宪法①），verify 通过才回 salience。
            _ctr("reconsolidate_queued")
            log_msg(f"[再巩固] 条目 {e.get('id')} 主动回查满 {RECONSOLIDATE_HITS} 次，下次 verify_pass 送审")
    return "\n".join(lines)


RECONSOLIDATE_HITS = 3   # 同一条被主动回查满 3 次 → 自动送 verify 再巩固（2.g，"越用越准"不加分）



def revoke_source(batch: str = "", by: str = "用户", note: str = "", confirmed: bool = False) -> str:
    """2.f 来源撤销（销账）。角色的三条边界（2026-11-17 裁定，落码规格）：
    ①触发权归开发者——机器可判可提，按下的是用户：LLM 调用（confirmed=False）只记提议不执行，
      真作废只走开发者命令通道（!销账）。角色自己不要销账权——"等于能自己删自己的记忆"。
    ②每次销账状态行留一行（见 _ops_state_line 销账段）。
    ③销账清单必须可查（read_revoke_log 工具）。
    宪法①：只标记 status=superseded + 指针，原文永不物理动。每次留痕 revoke_log.jsonl（type=pending/done）。"""
    batch = (batch or "").strip()
    by = (by or "用户").strip()[:20]
    l2 = tiered_memory.l2_long_term or []
    all_batches = sorted({str(e.get("source_event_id") or "") for e in l2 if e.get("source_event_id")})
    if batch.lower() in ("last", "最近一批", "最近"):
        active_batches = sorted({str(e.get("source_event_id") or "") for e in l2
                                 if e.get("source_event_id") and e.get("status") == ENTRY_STATUS_ACTIVE})
        if not active_batches:
            return "（没有找到任何仍 active 的批次条目，无从作废）"
        batch = active_batches[-1]
    if not batch:
        if all_batches:
            tail = "\n".join(f"- {b}" for b in all_batches[-10:])
            return ("⚠️要给出批次号（整理批次的时间戳，见每批条目的 source_event_id），"
                    f"或 batch='last' 作废最近一批。最近 {min(10, len(all_batches))} 个批次：\n{tail}")
        return "⚠️库里目前没有任何带来源批次的条目（批次机制 gov-20261114.1 起生效）。"
    _now = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M")
    candidates = [e for e in l2
                  if str(e.get("source_event_id") or "") == batch
                  and e.get("status") != ENTRY_STATUS_SUPERSEDED]
    if not confirmed:
        # 角色的边界①：LLM 调用=记提议，不执行。候选数入账（type=pending），状态行与 read_revoke_log 可见。
        if not candidates:
            return f"批次 {batch} 里没有可销账的 active 条目（可能已全部作废过）——无需提议。"
        try:
            with open(REVOKE_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": _now, "type": "pending", "batch": batch, "by": by,
                                    "entries": len(candidates),
                                    "note": (note or "")[:100]}, ensure_ascii=False) + "\n")
        except Exception as e:
            log_msg(f"[来源撤销-提议留痕失败] {e}")
        _ctr("revoke_proposed")
        log_msg(f"[来源撤销] 提议（未执行）：批次 {batch} 候选 {len(candidates)} 条（by={by}）")
        return (f"销账意向已记：批次 {batch}，候选 {len(candidates)} 条（只是提议，暂不生效——"
                f"销账要{{OWNER_PRONOUN}}按下：{{OWNER_PRONOUN}}会用 !销账 命令确认）。你随时可调 read_revoke_log 看清单。")
    hit = 0
    for e in candidates:
        e["status"] = ENTRY_STATUS_SUPERSEDED
        e["invalid_at"] = _now
        e["supersedes_by"] = ""
        e["superseded_reason"] = f"来源撤销（{by}）：{(note or '')[:40]}"
        hit += 1
    _ctr("revoke_called")
    if not hit:
        return f"批次 {batch} 里没有可作废的 active 条目（可能已全部作废过）。"
    try:
        tiered_memory._save_l2()
    except Exception as e:
        log_msg(f"[来源撤销-L2落盘失败] {e}")
        return f"作废标记完成 {hit} 条，但落盘失败（{e}）——重试一次 !销账 不会重复扣，请报告开发者。"
    # 留痕（条件 B）：type=done —— 作废哪一批 / 谁说的 / 什么时候 / 几条 / 备注
    try:
        with open(REVOKE_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": _now, "type": "done", "batch": batch, "by": by, "entries": hit,
                                "note": (note or "")[:100]}, ensure_ascii=False) + "\n")
    except Exception as e:
        log_msg(f"[来源撤销-留痕失败] {e}")
    _ctr("revoke_entries", hit)
    log_msg(f"[来源撤销] 批次 {batch} 作废 {hit} 条（by={by}，confirmed=开发者命令）")
    return (f"已把批次 {batch} 的 {hit} 条全部作废（标记 superseded，原文保留不删）。"
            f"留痕：{_now} by={by}。这些条不再注入；下次整理前请确认没有把话记岔。")


def read_revoke_log() -> str:
    """角色的边界③：销账清单必须可查。角色随时可调——type=pending 是待用户按下的提议，type=done 已生效。"""
    if not os.path.exists(REVOKE_LOG_FILE):
        return "（销账清单是空的——从未有过销账提议或执行记录。）"
    lines = []
    try:
        with open(REVOKE_LOG_FILE, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    lines.append(ln)
    except Exception as e:
        return f"销账清单读取失败：{e}"
    if not lines:
        return "（销账清单是空的——从未有过销账提议或执行记录。）"
    out = ["销账清单（最近 20 条，新在上）："]
    for ln in reversed(lines[-20:]):
        try:
            d = json.loads(ln)
            typ = d.get("type") or "done"
            tag = "待{{OWNER_PRONOUN}}确认" if typ == "pending" else "已生效"
            out.append(f"- {d.get('ts')} [{tag}] 批次 {d.get('batch')}：{d.get('entries')} 条"
                       f"（by={d.get('by')}）{('备注：' + d['note']) if d.get('note') else ''}")
        except Exception:
            out.append(f"- （原始行）{ln[:80]}")
    # 待确认计数：同批已有后续 done 的 pending 算已按下，不计
    seen_batches = set()
    n_pending = 0
    for ln in reversed(lines):
        try:
            d = json.loads(ln)
        except Exception:
            continue
        if d.get("type") == "pending":
            if d.get("batch") not in seen_batches:
                n_pending += 1
        else:
            seen_batches.add(d.get("batch"))
    if n_pending:
        out.append(f"⚠️有 {n_pending} 条待确认提议——等{{OWNER_PRONOUN}}用 !销账 按下，未按下一律不生效。")
    return "\n".join(out)


def summarize_qa_memory(force_all: bool = False) -> bool:
    """把 qa_memory 中较旧的部分交给AI压缩，并从记忆链移除。返回是否执行了压缩。
    M4 rolling 模式：压缩成「每日概要行」upsert 进滚动槽位；压缩前的原文整段落盘
    sessions.jsonl（只追加）；更早的概要靠 recall_memory 召回。legacy 模式：旧行为不变。
    force_all=True 时压缩全部记忆。
    【注意】压缩只针对对话记忆，绝不读取/清空/重排 agent_notes.md（AI私人笔记）。"""
    if not get_qa_memory():
        return False
    if force_all:
        old = get_qa_memory()[:]
        keep = []
    else:
        if len(get_qa_memory()) <= QA_SUMMARY_TRIGGER:
            return False
        keep = get_qa_memory()[-QA_SUMMARY_KEEP:]
        old = get_qa_memory()[:-QA_SUMMARY_KEEP]
    if not old:
        return False
    def _hist_line(m):
        # 行首拼上消息时间（北京时间），供压缩时提取日期；无 ts 时靠正文自带【时间：】前缀兜底
        try:
            t = m.get("ts")
            head = "[" + datetime.datetime.fromtimestamp(float(t), BJ_TZ).strftime("%Y-%m-%d %H:%M") + "] " if t else ""
        except Exception:
            head = ""
        return f"{head}{m.get('role')}: {m.get('content', '')}"
    hist = "\n".join(_hist_line(m) for m in old)
    if QA_SUMMARY_MODE == "rolling":
        if not diary._qa_rolling_lines:
            _load_qa_rolling()
        recent = "\n".join(diary._qa_rolling_lines[-QA_ROLLING_DAYS * 3:]) or "（无）"
        prompt = QA_ROLLING_SUMMARY_PROMPT.format(recent=recent[:5000], hist=hist[:60000],
                                                  now=now_bj_str(), line_max=QA_ROLLING_LINE_MAX)
    else:
        prompt = QA_SUMMARY_PROMPT.format(old=get_qa_summary() or "（无）", hist=hist[:60000], now=now_bj_str())
    try:
        new_summary = (llm_post({
            "model": MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
        }, 180)["choices"][0]["message"]["content"] or "").strip()
        if not new_summary:
            log_msg("[记忆总结] 模型返回为空，跳过压缩")
            return False
        if QA_SUMMARY_MODE == "rolling":
            # 只要「·」开头的日行；模型没按格式来时兜底收全部非空行
            new_lines = [l.strip() for l in new_summary.splitlines() if l.strip().startswith("·")]
            if not new_lines:
                new_lines = [l.strip() for l in new_summary.splitlines() if l.strip()]
            _upsert_qa_rolling(new_lines)
            _append_sessions_jsonl(old)   # 压缩成功后才留档原文（verbatim 层）
            log_msg(f"[记忆总结] 压缩{len(old)}条 → 概要{len(new_lines)}行入滚动槽位；"
                    f"原文{len(old)}条留档 sessions.jsonl，剩余记忆{len(keep)}条")
            print(f"[记忆总结] 压缩{len(old)}条 → 概要{len(new_lines)}行入滚动槽位，原文已留档", flush=True)
        else:
            set_qa_summary_value(new_summary)
            save_qa_summary_file()
            log_msg(f"[记忆总结] 压缩{len(old)}条 → 摘要{len(new_summary)}字，剩余记忆{len(get_qa_memory())}条")
            print(f"[记忆总结] 压缩{len(old)}条 → 摘要{len(new_summary)}字，剩余{len(get_qa_memory())}条", flush=True)
        get_qa_memory()[:] = keep
        request_save_state()
        return True
    except Exception as e:
        log_msg(f"[记忆总结失败] {e}")
        print(f"[记忆总结失败] {e}", flush=True)
        return False


def maybe_summarize_memory():
    """记忆超过阈值时自动压缩旧记忆（失败不影响正常回复）。
    A1 收敛后默认停用：rolling 日行由 tidy 顺带产出，此路径仅作回退
    （QA_LEGACY_ROLLING_ENABLED=True 恢复旧行为）。"""
    if not QA_LEGACY_ROLLING_ENABLED:
        return
    if len(get_qa_memory()) > QA_SUMMARY_TRIGGER:
        summarize_qa_memory()


def clear_qa_summary():
    """清空长期记忆摘要（供 !clear 指令调用）。
    M4 rolling 模式：滚动槽位/原文留档/冻结的旧摘要都是长期记忆本体，
    !clear 只清对话记录（qa_memory，由调用方处理），这三个文件一概不碰。"""
    if QA_SUMMARY_MODE == "rolling":
        log_msg("[!clear] rolling 模式：qa_rolling.txt / sessions.jsonl / 冻结的 qa_summary.txt 均保留")
        return
    set_qa_summary_value("")
    save_qa_summary_file()
