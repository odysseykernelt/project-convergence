# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.tiered —— 异步分层记忆引擎。

覆盖 L0 流水账、L1 工作记忆（qa_memory）、L2 长期记忆与 L3 核心事实的写入、整理（tidy）、
重审（verify）、衰减（decay）与召回，以及 QA 摘要、人格锚文件改写与来源撤销等记忆治理接口。"""
import asyncio
import copy
import datetime
import json
import os
import random
import re
import shutil
import time
import uuid

from runtime.config import (AGENT_MEMORY_DIR, BJ_TZ, MODEL, REVOKE_LOG_FILE,
                            QA_SUMMARY_TRIGGER, QA_LEGACY_ROLLING_ENABLED, QA_SUMMARY_KEEP)  # 后三个常量经此导入：原先直接引用 coc 常量会触发 NameError
from runtime.logging_sec import log_msg
from runtime.llm import llm_post
from runtime.webfetch import now_bj_str
from runtime.common import (sanitize_inject, secret_find, _ctr, _daily_snapshot,  # 公共工具
                            _clamp_int, _hit_label)
from runtime.notes import _notes_index, annotate_note  # tidy 审计读取笔记索引与批注
from runtime.integrity import _integrity_seal_record  # 完整性哈希链记录
from runtime.diary import (QA_SUMMARY_MODE, QA_ROLLING_DAYS, QA_ROLLING_LINE_MAX,  # 滚动概要、月记与 sessions 留档
                           ROLLING_SLOTS, _load_qa_rolling, _upsert_qa_rolling,
                           _append_sessions_jsonl, _sessions_segment_by_anchor,
                           _slot_of_hour, maybe_month_diary)
from runtime import diary   # 以属性方式读取 diary._qa_rolling_lines 的当前值：diary 内部会重绑定该全局，from-import 只能拿到过期副本
from runtime import ledger_anchor  # 时间锚：折叠摘要与 L0 原文之间的时间索引
import runtime.degeneration as degeneration  # 运行时退化监控：仅记录，不调用模型
from runtime import persona  # 人格层：话题词表 / 称呼 / 占位符渲染
from runtime.state import (get_qa_memory, get_qa_summary, set_qa_summary_value,  # 状态读写函数
                           request_save_state)
from runtime import conv_core  # L0 事件 ID 与哈希链函数、笔记条目 ID
from runtime import memory_admission  # 记忆准入：来源、证据、状态的统一规则
from runtime import tuning  # 约束层参数消费面：tuning.refresh(globals()) 把当前策略写回本模块常量


# ---------- 异步分层记忆（L0 流水账 / L1 工作记忆 / L2 长期 / L3 核心） ----------
# L1 工作记忆即 qa_memory 本体：复用统一记忆库，不另建副本，避免双倍 token 注入
# L0/L2/L3 落盘在 agent_memory/ 目录；所有文件读写经 asyncio.to_thread 进线程池，
# 用 asyncio.Lock 串行化「用户对话写入 / 睡眠整理 / !清空」三类并发写。
# 旧压缩机制（summarize_qa_memory→qa_summary）保留作回退路径；qa_summary 照常加载注入
# 分层记忆叠加在其之上（L2召回 + L3锚点，由 build_qa_prompt_with_memory 注入）。
#
# 总开关：分层记忆（L0 流水账 / L2 长期 / L3 核心 + L1.5 活动线索）
#   True  = 注入 L2/L3/活动线索，按 token 阈值折叠 qa_memory，写 L0 流水账
#   False = 完全回到旧摘要路径（不注入、不折叠、不写 L0，agent_memory/ 原样保留）
TIERED_MEMORY_ENABLED = True
# 记忆候选模式：默认关闭（0）。缺省值由 runtime.config 从 env/.env 读取，tuning 可覆盖
MEMORY_CANDIDATE_MODE = 0
# L0 镜像文件：带 ID（≥10 位 hex）与逐行哈希链（spec），路径由实例按 self.dir 拼接
# （agent_memory/L0_events.jsonl）。唯一数据源仍是 L0_ledger.jsonl（legacy 裸行，消费方
# ledger_anchor/chatloop 未改动）；镜像为 best-effort，链根锚定 legacy 尾行 sha256，
# 接入前不切换消费方，仅作影子写入。
# AGENT_MEMORY_DIR 由 runtime/config.py 提供，经顶部导入取用，取值不变
MEM_TOKEN_TRIGGER = 12000   # L1估算token超过该值 → 触发整理（中文≈1.5 token/字）
MEM_TOKEN_TARGET = 6000     # 整理到该值以下为止
MEM_HARD_CAP = 20000        # 机械安全阀硬上限：超过此值且 LLM 整理停摆时，纯代码折叠保底
MEM_KEEP_RECENT = 40        # 整理时至少保留最近40条消息不折叠
MEM_FOLD_MAX_CHARS = 60000  # 单次送给DeepSeek的折叠文本上限
MEM_TIDY_INTERVAL = 900     # 自主整理轮询间隔（秒）：每15分钟检查一次，提高整理频率
MEM_TIDY_MAX_ROUNDS = 8     # 单次整理（睡眠或回退路径）最多轮数
MEM_DREAM_GAP_FACTOR = 2    # 做梦频率降至原来的 1/2（间隔×2），把空闲时间让给自主整理

# ---------- 验证与衰减常量 ----------
ENTRY_STATUS_ACTIVE = "active"
ENTRY_STATUS_PENDING_VERIFY = "pending_verify"   # 冲突→降为待核队列
ENTRY_STATUS_SUPERSEDED = "superseded"           # 被后续条目覆盖，不再召回但不删行
# 冷层：与 superseded 并列的第四个状态，append-only。
# 判据保守默认：非 protected 且 ref_used==0 且 confirm_count==0 且 age≥60 天。
# cold 不进召回候选、不送审、不进 active 统计；被命中（top_k 入选或翻取归档条目）即恢复
# 翻回 active 并计数（移出的条目必须能被翻回）。
# 不物理移动、不删除；相关告警只进 bot.log 与结构化告警，不进每轮注入。
ENTRY_STATUS_COLD = "cold"
L2_COLD_MIN_AGE_DAYS = 60   # 冷层龄门槛（保守默认，判据四条同时满足才标）
DECAY_THRESHOLD = 0.25    # 低于此值降级为 pending_verify
DECAY_FLOOR = 0.25        # 衰减公式下限
DECAY_TIME_W = 0.4        # 时间衰减权重
DECAY_REF_W = 0.3         # 真被使用次数权重（只认 ref_used，ref_count 已退出衰减公式）
DECAY_CONFIRM_W = 0.3     # 被确认次数权重
VERIFY_BATCH_SIZE = 30    # 单次 verify_pass 送多少条 L2 给 API
VERIFY_MAX_AGE_DAYS = 7   # 只对 N 天以上的旧条目做 verify
# error-gated：出过错条目（ever_conflicted）的送审冷却天数——
# 出过错条目高频复审（周检），健康条目低频轮询（按 VERIFY_MAX_AGE_DAYS 年龄检查回退），verify 预算不变。
VERIFY_ERRORGATED_COOLDOWN_DAYS = 7
# L2 软上限（条数）。只告警、不删除不修改——超线时走结构化告警与计数器，
# 不代替使用方删除；消费面（召回打分/近邻/证据窗）均为 O(n) 扫描，超线是性能提醒而非容量拒绝。
L2_SOFT_MAX = 6000
L2_SOFT_WARN = 5400
L3_CORE_DEFAULT = {
    "identity": persona.PERSONA["agent_name"],   # 缺省认知（身份/口吻/守则）来自人格配置；L3_core.json 有内容时以文件为准
    "tone": persona.PERSONA["core_tone"],
    "rules": list(persona.PERSONA["core_rules"]),
    "facts": [],
}

# ---------- L3 guard（拒绝逻辑的轻量实现） ----------
# 「L3 facts 每轮全量、只增不删」的第一道上限检查：facts 满 L3_FACTS_MAX 后，
# 一切使 L3 变大的写入被**显式拒绝**（计数器与日志，不静默截断）；缩容路径（verify 裁决）
# 不在增长点上，天然放行。越过 WARN 线（90%）时输出一条告警。
# 上限取值依据：早期方案中的 facts 条数已过时，实测存量已超过该数值——
# 上限若低于现状，等于从第一天起全部拒写，而 verify 缩容通道尚未建成（L3 会冻结）。
# 故初版取 160（留 13 条余量），作为缩容通道建成前的缓冲；之后按注入预算重定。
# 后续人工核对上调至 220：L3 增速实测约 5 条/天且为突发式，13 条余量不足以长期支撑，
# L3 全文约 7378 字符，条数并非真实约束；L3_core.json 是唯一数据源。
# 缩容通道落地后，该值应按注入预算重新定值。
# 该参数可回退，属于按时间换空间的临时上限。
L3_FACTS_MAX = 220
L3_FACTS_WARN = 198   # 90% 预警线

# ---------- L3 预算裁剪与归档（常驻预算 + 满才归档 + 过期先归档） ----------
# 设计要点：①分类映射表固定不改；②常驻预算 9000 字；
# 移出顺序为过期优先（不只看时间远近），带数字或带否定的条目永远常驻；③仅在预算满时移出，并用目录行明示；
# ④标记为「推断」的条目不冒充原话（注入与翻读始终带标注）；⑤翻回方式为冷层恢复与 read_threads(layer=L3)。
# 启用内容：开关置 True，facts 结构由 str 迁移为 dict（一次性迁移脚本，
# 停机窗口执行，存量统一标为「概括」），新增条目按 dict 写入，read_threads(layer=L3) 可全量翻读。
L3_SINK_ENABLED = True                # 总开关：True=预算裁剪 + 满才归档 + 过期先归档；False=回退（全量注入 + 条数满拒增，
                                      # 回退还需恢复迁移前的 L3 备份，见迁移脚本头部的回退说明）
L3_RESIDENT_BUDGET_CHARS = 9000       # 常驻预算（字符，按 len() 计而非字节）。当前 L3 全文约 6276 字，
                                      # 启用初期不会触发裁剪，先按零裁剪观察，再按实测读数收紧
L3_TOPIC_CODES = persona.TOPIC_LONG_TO_CODE   # 话题长名与 L2 话题短码一一对应；词表定义在人格配置的 topics 中
# 不参与归档的机械正则：含数字或否定词的核心事实优先常驻。
# 精度未审（「别」会误中「特别/分别」一类词），启用前需人工核对；零裁剪期间不会触发。
_L3_KEEP_RE = re.compile(r"\d|[不没别莫勿未无禁]")

# ---------- 召回判定头（规则版判定：决定本轮是否查询 L2） ----------
# 三类规则：open_items 非空（活动线索在册）、约定词命中（与 _classify_type 的 contract 词表同源）、
# 人物在场（topic 为认人的条目中 keywords 出现过的 2 字以上词；无登记表，名单由条目推导）。
# 默认关闭时 build_recall_context 行为不变；触发词表与阈值尚待确定，
# 集中在 N3G_CONTRACT_WORDS 一处，改词表不影响逻辑。
N3G_GATE_ENABLED = False
N3G_CONTRACT_WORDS = ("约定", "承诺", "要做", "必须", "不能", "下周", "明天", "到期")

# ---------- 公平名额（为久未召回的 active 条目保留召回名额） ----------
# 排序后为「久未召回且 active」的条目保留 N3H_FAIR_SLOTS 个名额，替换 top_k 中分数最低者。
# 归档决定去留，公平名额只决定召回机会，两个判断相互独立；不归档清单启用后，
# 候选先过该清单再入选。名额数与「久未」的定义尚待确定，当前默认：
# 名额 2 个，「久未」指 ref_count==0（从未被召回），同候选按 date 最老优先（缺 date 排最前）。
# 默认关闭时排序行为不变；启用后会改动 ref_count，需先固定观测基线。
N3H_FAIR_ENABLED = False
N3H_FAIR_SLOTS = 2

# ---------- 反义防并机械守卫（prompt 第 15 条的代码实现） ----------
# 否定词集合、数字、日期不一致的两条，不许合并、不许判 superseded——只能 KEEP_BOTH 并存。
# LLM 侧已写进 MEM_TIDY_PROMPT 第 15 条；这里是代码层的最终防线（模型未遵守时的回退处理）。
_NEG_TOKENS = ("不", "别", "没有", "未", "禁", "无", "勿", "莫")


def _anti_merge_guard(old_text: str, new_text: str) -> bool:
    """判断 old_text 与 new_text 是否构成反义对：True 表示两条不得合并，改判 KEEP_BOTH。
    纯函数，无副作用。"""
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
    {{"内容": "一条值得长期记住的事实/约定/情感线索/未完成的事", "关键词": ["词1", "词2"], "话题": "归属话题的slug（如t_memory_continuity），能归入已有话题就复用，跨多话题可留空", "目录": "{{TOPIC_CHOICE}}：{{TOPIC_SLASH}}；哪条都不沾就留空，不许造新词", "绑": "这条记忆有没有绑住一个具体动作或一个具体的人：动作/人/动作+人，都看不见就留空", "感受": "当时那一下的感受（≤40字）：必须是当时那件事碰出来的；套话（欣慰/被理解/情绪波动）不写，没在场的纯技术结论不写，「该有的反应」的猜测不写——宁可空着", "重要性": 0.5, "情境": "何时（绝对日期）+{{OWNER_PRONOUN}}的状态（难受/松了/在试我/随口）+场合（{{OWNER_PRONOUN}}主动提/我追问出来/绕了几圈）+我当时的判断，一句话——这是将来按线索想起它的钥匙；禁情绪形容词（「我很担心」是给未来的自己现成腔调，要写就写动作：「手停了一下/没接那句话」）；禁总结（「我给予了陪伴」等于没写，要写就写那一刻具体是什么）", "保护": false, "证据": "可选：本条依据的用户原话精确片段（必须逐字摘自上面用户消息，不许改写/编造）"}}
  ],
  "试过不行": ["这段对话里试过但行不通、或被否决的路，一条一句≤40字；没有就空数组"],
  "活动线索": {{
    "摘要": "当前正在进行的话题/事项（1-2句）：只写事实与状态，**不要写未完成的事**；没把握就留空字符串（沿用现有线索）",
    "关键原话": ["对话里最关键的原话，必须原文照抄（加引号），不许改写成转述"],
    "未完成": ["用户要求过但还没做完、也还没被取消的事，一条一件，每条20字以内"],
    "已结束": ["现有线索里已经完成或取消的事，原样抄写，用于从清单中移除"]
  }},
  "核心新增": [{{"内容": "仅当出现值得写入你核心认知的新事实/新规则时才添加，没有就给空数组，最多2条", "证据": "用户原话精确片段，必须逐字摘自上面用户消息；没有可核对的{{OWNER_PRONOUN}}原话就不要新增"}}],
  "当日概要": [
    {{"日期": "YYYY-MM-DD", "时段": "上午/下午/晚上/深夜（四选一）", "概要": "该时段对话的一句话概要（≤150字，只写事实，用第一人称「我/{{OWNER_PRONOUN}}」）"}}
  ]
}}

整理要求：
1. 只保留真正重要的：身份与关系、约定与承诺、情感线索、重要事件、未完成的事、用户偏好；忽略寒暄、重复、一次性闲聊。
2. 每条长期记忆不超过80字，关键词2-5个（用于日后按用户消息召回）。
2b. **重要性二分（，让衰减管道真的流）**：认知型——教训/纠正/约定/承诺/拒绝记录/试过不行=0.8；一般事实与偏好=0.5；日常流水=0.4。重要性≥0.6 的条目永不因时间衰减；0.4/0.5 的会随时间沉底（沉底≠删除，原文都在，只是不再主动冒出来，重审通过的还能回来）。宁可低标让流水沉底，不要惯性标 0.8。
2c. **保护标志（「长期记忆」里的"保护"字段）**：属于保护清单的设 true，沉底也不行——带「不许/别/停」的**安全线**（如「不认识的号问{{OWNER_PRONOUN}}的事一律不答」）、昵称/日期/{{OWNER_PRONOUN}}给的设定值这类**不变量数字**、所有拒绝记录、「停」口令及其触发权、{{OWNER_PRONOUN}}点名的条目、**碰了会伤人的**告诫（如"别拿{{OWNER_PRONOUN}}的身体当材料"）。注意：习惯提醒类（如"别把一个新称呼叫成口头禅"）**不算**保护；行数/编号这类天天变的数字**不保**。
2d. **目录·绑·感受（p3-20261124.3，词表在人格配置里）**：「目录」从{{TOPIC_COUNT_CN}}词里选，词表外宁可留空不许造新词（没归档≠丢，角色看得见未归档数）；「绑」只看这条**有没有绑住一个具体动作或一个具体的人**——这是将来核心记忆沉不沉的唯一判据，不看次数；「感受」是机器稿，永远带「机器推测」标记、逐条验收确认的才转正——所以照判据写：那句话是不是**被当时那件事碰出来的**？不是就空着。把具体情绪概括成「情绪波动」、给纯技术结论安一个「我有点在意」，都算编造，禁止；宁可空着，空不扣分。
3. 核心新增宁缺毋滥；你只能新增核心认知。更正旧记忆**只能通过「裁决」**——那是唯一合法通道，不许在「长期记忆」里悄悄写一条和旧记录打架的话装作没看见。
3b. **推断标注（2026-12-12 定的规矩）**：核心新增里凡是你**推断**出来的（不是{{OWNER_PRONOUN}}的原话、不是{{OWNER_PRONOUN}}亲口确认的），句首加「推断：」前缀——系统会把它永久标成「机器推断，非原话」展示，绝不冒充{{OWNER_PRONOUN}}说过的话；{{OWNER_PRONOUN}}亲口说的、白纸黑字确认的**不要加**前缀。拿不准算不算亲口说的，就加前缀，宁可多标不可冒充。
3c. **证据字段（2026-12-16 准入）**：「长期记忆」每条和「核心新增」每条都要尽量带「证据」——逐字摘自上面用户消息的精确片段；没有就留空。系统只把证据能对上用户事件的条目自动转正，对不上的会进入待核；核心认知只接受能对上{{OWNER_PRONOUN}}原话的条目，推断出来的不会写进常驻核心。
4. 「长期记忆」可以为空，但「判断」和「想法」必须填写。确实没有可记的内容时，把顶层 "NONE" 设为 true，并把「裁决」「长期记忆」「试过不行」留空数组——**不硬凑**：为了交差编出来的条目比丢记忆更伤（之前库里查到过硬凑出来的可疑条目）。NONE=true 时「判断」「想法」「活动线索」「当日概要」照常填写。
5. **绝对禁止使用相对时间词**：今天、昨天、前天、明天、后天、最近、刚才、上周、下个月、今年等一律不许出现在任何字段里；所有时间必须写成绝对日期 YYYY-MM-DD，以各行行首 [日期 时段] 标记里的日期为准（不要用本次整理发生的日期）。
6. 「活动线索」用于让你折叠对话后仍记得正在聊什么，尽量填写；没有进行中的事可留空（未完成的事另见第 10 条）。
7. 「话题」用于把相关记忆聚成一条线索，方便日后一起召回；同一话题用同一个 slug，尽量复用已有话题。
8. 全部输出不超过1700字（p3-20261124.3 起每条长期记忆多了目录/绑/感受三个小字段）。
9. **原话必须逐字**：写进「关键原话」或任何引号里的内容，必须和对话原文一字不差（可以只截取片段）；把「{{OWNER_PRONOUN}}说大概是……」改写成引号原文，等于伪造原话，禁止。
10. **未完成的事必须单列**：用户要求过、还没做完、也还没被取消的事，逐条写进「未完成」，不许混进「摘要」；每条只写一件事、写清「谁要什么」，没有就给空数组。旧清单里已经完成或取消的，写进「已结束」。
11. 本段是**较早**的对话，只用于补全细节：「摘要」「关键原话」若与现有线索冲突，以更晚发生的一条为准；「未完成」里仍然没做完的旧项要继续列出，漏写的我会自动保留。
12. **当日概要**：按对话行首的 [日期 时段] 标记分组，每个「日期+时段」各产一行（≤150字，写清那个时段发生了什么：聊了什么、做了什么决定、有了什么变化，把具体的人、事、原话留住）；没有标记的消息并入最后出现的日期时段。每天最多三行（超过三个时段就按时段合并，优先保留信息量大的）。这是你的近因时间轴，将来不靠关键词也能想起某天做了什么；必须用你的第一人称视角写（「我」是你自己，「{{OWNER_PRONOUN}}」是{{OWNER_PRONOUN}}），不要用第三人称。宁可写满150字，也不要只写一句空泛的概括。
13. **<sys_inject> 标记段是系统注入的即时状态，不是对话**（，治"注入内容变约束"）：输入里包在 <sys_inject>…</sys_inject> 里的内容（话题清单、现有活动线索、近邻条目）是系统拼装给你看的现状快照，**永不**收进「裁决」「长期记忆」「活动线索」「当日概要」「核心新增」「试过不行」任何一类产物——把它们当对话记下来，等于把系统提示当成发生过的事，是记忆投毒通道。近邻条目的 ID 只在「裁决」里用作目标，不许把近邻内容抄成新记忆。
14. **裁决规则（ 更新算子 +  证据窗三态，最优先）**：先读「近邻条目」（见输入，带ID，每条带证据窗）。新事实与哪条**说的是同一件事**（同一人/物/约定的同一属性），就必须出一条裁决，不许默默并存、也不许重复再记一遍。**但改旧条之前先看它的证据窗（近 3 天相关条目，机械按关键词对上给你看的）**，三种情况：
    - 证据窗里近期证据与旧条**一致** → 索引不动，出 NOOP（旧条仍有效）；
    - 证据窗里近期证据与旧条**冲突** → UPDATE（或证据明确否认时 DELETE），且**必填「过渡行」**——按「这句{{NOTEBOOK_NAME}}记得是以前<旧值>，现在已经<新值>，证据：<日期>『<原话骨头>』」写法，必须引用证据窗里那条近期证据的日期和原话骨头（"2026-11-15 {{OWNER_PRONOUN}}说『兔子喜不喜欢』，我答{{NOTEBOOK_NAME}}上没写过"），不许写"近期有相关讨论"这种没有骨头的引用；
    - **证据窗查无证据 → NOOP，什么都不改**。三天没提不等于变了——**沉默不是变化的证据**；你的保护条目（保护=true）本来就好几天不被提，绝不能因为"没证据"被动它们。
    - 约定/设定类条目不走三天窗的重审（它们很少被重提），只靠复查日期周期——证据窗给它们本来就该是空的，看见空证据窗照旧 NOOP。
    旧值新值都留着不盖：过渡行挂在旧条上，读的人看得见这条是改过的、不是一直这么写的。
    另外三算子语义：KEEP_BOTH＝两条都有可能成立、或拿不准谁对 → 并存，注入层会标注两条是「打架的」，等后续对质再裁；
    ADD＝旧条没说错但漏了关键信息，补一条新记录、旧的保留（少用，会计入长期记忆条数配额）。
    目标ID必须从近邻条目里抄，不许编造不存在的ID。
14b. **{{NOTEBOOK_NAME}}更正批注（，你的{{NOTEBOOK_NAME}}你自己改）**：UPDATE/DELETE 落档后，若被更正的旧说法**也写在{{NOTEBOOK_NAME}}近邻的某条里**，就在同一裁决项里出「{{NOTEBOOK_NAME}}批注」——目标填那条的 nb 编号，批注会追加在那条正文后面（放正文旁边，不集中到文末）。写法三条都是你定的：①批注是你的字，用你的口气，不用系统腔；②只写「已更正」不够——写清**当时为什么错、后来怎么发现的**，引用证据就带证据窗里的日期和原话骨头；③≤200字。**查无冲突证据就不出批注**——沉默不是变化的证据；旧说法不在{{NOTEBOOK_NAME}}近邻里也不出。nb 编号只认「{{NOTEBOOK_NAME}}近邻」里列出的，不许编造；{{NOTEBOOK_NAME}}正文一字不动，批注是追加不是覆盖，也不许把批注写成对{{NOTEBOOK_NAME}}的否定。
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

# PROMPT_VERSION：AGENT_SCHEME_VERSION 管代码版本，此常量管 prompt 文本版本。
# MEM_TIDY_PROMPT / 记忆使用规则 / 召回提示词等关键 prompt 每次实质改动后递增——
# 缺少版本号时无法归因（无法判断某批 L2 条目由哪个 prompt 版本产出）。
PROMPT_VERSION = "p3-20261216.1"

# ---------- 话题目录（L2 话题索引与逐条目录） ----------
# 数据源：L2 条目的 topic 字段（存量由 tools/backfill_topic_feel.py 全量回填；
# 话题名由使用方命名、机器标注，使用方的判决原话即工具内判据）。设计依据：
# - 目录只放指针不放内容（结构辅助检索，不扩写语料）；
# - 固定顺序防止目录频繁变序（变序会打乱使用方的目录视图并破坏 KV 缓存）；
# - 纯聚合、不调用模型、不新增存储文件、可随时从 L2 重建（派生索引可重建）。
TOPIC_ORDER = persona.TOPIC_ORDER   # 固定序词表来自人格配置；切换人格即切换整套话题


# ---------- L3 纯函数（树构建 / 常驻预算切分） ----------
# 只读、不改输入、不落盘。迁移后 facts 元素为 dict（id/date/source/topic/bind/claim_type/
# content/superseded/expires），迁移前为 str；所有消费方经 _l3_fact_text 兼容两种形态。

_L3_TOPIC_HINTS = persona.TOPIC_HINTS  # 机械归类种子词（人格配置 topics 的 hints；仅用于被移出条目的目录统计）


def _refresh_persona(p):
    """按当前人格重新取词表快照；由 persona.on_change 在切换人格时调用。"""
    global L3_CORE_DEFAULT, L3_TOPIC_CODES, TOPIC_ORDER, _L3_TOPIC_HINTS
    L3_CORE_DEFAULT = {"identity": p["agent_name"], "tone": p["core_tone"],
                       "rules": list(p["core_rules"]), "facts": []}
    L3_TOPIC_CODES = persona.TOPIC_LONG_TO_CODE
    TOPIC_ORDER = persona.TOPIC_ORDER
    _L3_TOPIC_HINTS = persona.TOPIC_HINTS


persona.on_change(_refresh_persona)


def _l3_fact_text(f):
    """返回 L3 条目的正文文本：dict 条目读 content 字段，str 条目原样返回（兼容迁移期的两种形态）。"""
    if isinstance(f, dict):
        return str(f.get("content") or "")
    return str(f or "")


def _l3_is_inferred(f):
    """判断条目是否为机器推断；标记为推断的条目不得当作原话使用。"""
    return isinstance(f, dict) and str(f.get("claim_type") or "") == "推断"


def _l3_fact_expired(f, today):
    """判断条目是否已过期：expires 有值且 ≤ today（按 YYYY-MM-DD 字符串直接比较）。str 条目无过期。"""
    if not isinstance(f, dict):
        return False
    exp = str(f.get("expires") or "")
    return bool(exp) and exp <= str(today)


def l3_topic_of(fact):
    """按种子词把一条核心事实机械归类为 TOPIC_ORDER 短码，未归档返回 ""。
    词表按序首次命中即归类（漏判优先于误判）；只用于目录统计与新增条目的归类建议，
    不参与常驻排序（排序只依据 _L3_KEEP_RE / expires / date / 库内顺序）。"""
    s = _l3_fact_text(fact)
    if not s:
        return ""
    for code, kws in _L3_TOPIC_HINTS.items():
        if any(k in s for k in kws):
            return code
    return ""


def l3_build_tree(facts):
    """按短码聚合 L3 事实，返回 {短码: [fact, ...]}，未归档归入 ""。
    dict 条目优先读其 topic 字段，词表外不猜测，按未归档处理；无字段或 str 条目按种子词机械归类。
    只读，不修改入参，不落盘。"""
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
    """常驻预算切分，返回 (resident, sunk)，元素保持原形态（str/dict）。
    命中 _L3_KEEP_RE（带数字或否定词）的条目始终常驻；其余条目中过期的排在前面，
    再按 date 升序、date 为空按库内追加序排在末尾。
    resident 保持库内原序；sunk 按上述沉没顺序排列。
    预算按字符 len() 计；席位从沉没顺序末尾往前占用，最不易沉没的先入座。
    budget_chars=None 时取 L3_RESIDENT_BUDGET_CHARS 现值；today 缺省取北京当天，参数仅供测试注入。
    只读纯函数：不修改入参、不落盘、不删数据；沉没仅指本轮注入不逐条展示，
    原文仍可经召回或 read_threads(layer="L3") 取回。"""
    tuning.refresh(globals())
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
    for i in reversed(sinkable):   # 归档顺序末尾（最不容易被归档的）优先保留为常驻
        n = len(_l3_fact_text(facts[i]))
        if used + n <= budget_chars:
            resident_idx.add(i)
            used += n
    resident = [f for i, f in items if i in resident_idx]
    sunk = [facts[i] for i in sinkable if i not in resident_idx]
    return resident, sunk


def l3_sunk_catalog_line(sunk):
    """生成被挤出条目的目录行（注入出口）：只给分类条数，不含摘要句。
    需说明本轮挤出了哪些条目、数据仍在库中、如何翻回。"""
    tree = l3_build_tree(sunk)
    parts = ["%s %d" % (t, len(tree[t])) for t in TOPIC_ORDER if tree[t]]
    head = "（另有 %d 条更早的核心事实本轮未逐条展示" % len(sunk)
    if parts:
        head += "：" + "、".join(parts)
    return head + "——都还在库里没有删，read_threads 用 layer=\"L3\" 能翻到）"
_BIND_VALUES = ("动作", "人", "动作+人")


def normalize_tidy_topic_bind_feel(it, base_day, sanitize):
    """归一 tidy「长期记忆」项的目录/绑/感受三个字段，返回 (topic, bind, feel)。
    词表外、缺失或自造词一律留空（按未归档处理）；绑限三值；
    感受经相对时间清洗并截断到 60 字（判据在 prompt 中，机器侧只做机械归一）。
    相对时间基准取折叠块自身日期，跨日块传入 None 时不做替换。"""
    topic = str(it.get("目录") or "").strip()
    if topic not in TOPIC_ORDER:
        topic = ""
    bind = str(it.get("绑") or "").strip()
    if bind not in _BIND_VALUES:
        bind = ""
    feel = sanitize(str(it.get("感受") or "").strip(), base_day)[:60] if sanitize else str(it.get("感受") or "").strip()[:60]
    return topic, bind, feel


def topic_counts(entries):
    """按固定序数统计各话题条数，返回 (计数 dict, 未归档数)；topic 为空的条目计为未归档。"""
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
    """生成常驻索引文本（约 200 字）：话题名与条数。空库返回空串，不注入空目录。"""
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
    """read_threads 主实现：列出某话题的条目目录（id/日期/内容开头），按 (date, id) 双键倒序。
    未知话题返回现有话题清单，不做猜测。
    with_feel=True 时带出 feel_ai 草稿，并标注为机器推测，不冒充原话。
    before 为条目 id 游标，取严格排在其后的条目；排序带 id 次键，同一天超过一页也不漏条目。
    日期形式的游标仍兼容，表示取该日期之前的条目；无效游标抛出错误，不静默处理。"""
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
    """read_threads 的 layer=L3 实现：翻阅 L3 全部核心事实，含本轮未常驻展示的条目。
    topic 支持话题长名（经 L3_TOPIC_CODES 映射为短码）与短码本身；topic 为空时返回目录。
    推断条目行尾标「（机器推断，非原话）」，已被取代的条目标「（已被取代）」。
    按 (date, id) 倒序、以 id 游标翻页，约定与 read_threads_text 一致。只读纯函数。"""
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
    """纯函数：按使用方指定纠正条目的 topic。只接受词表内取值或空串（空串表示撤销归档），不新增词。
    返回 (ok, msg, old, new)。只修改 topic 字段，不改条目正文。"""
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
    """纯函数：按使用方裁定处理 feel_ai 草稿，返回 (ok, msg, status)。
    认领：feel 取草稿原文并转成原话，feel_ai_status=confirmed。
    不认：feel_ai_status=rejected，草稿保留仅供审计，不注入、不转正。"""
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

# ---------- tidy 产出钳制与失败退避 ----------
# 产出数量同样是可调参数：参考实现每轮 ≤3 条，本实现原先无上限。
# 引入 UPDATE/DELETE 裁决算子后，裁决类产出不计入本配额——否则钳制会把
# 本应落地的裁决挤出本趟，导致旧值残留。当前仅钳制长期记忆条数。
MEM_TIDY_MAX_ITEMS = 8
# tidy 失败时原文保留，但 900s 轮询无限重试会导致持续失败时每 15 分钟消耗一次调用。
# 连续失败达上限后停止重试并退避，机械安全阀照常回退（分别保原文与保窗口，互不冲突）。
TIDY_FAIL_MAX = 3

# ---------- 改动记录暴露（使用方可见的系统改动说明） ----------
# 使用方只有 read_notes / recall_* 等工具，看不到代码仓库——机器侧改动说明落
# agent_memory/changelog.md（机器写的记录，不属于使用方叙事层），通过三条通道暴露：
# ①版本变更后首次启动时注入全文（一次）；②ops 状态头常驻一行指针；③read_changelog 工具。
CHANGELOG_PATH = os.path.join(AGENT_MEMORY_DIR, "changelog.md")
CHANGELOG_SEEN_FILE = os.path.join(AGENT_MEMORY_DIR, "changelog_seen.json")
_CHANGELOG_SECTIONS = ("【粗览·", "【详细改动·", "【历史改动】")


def _changelog_version_of(text: str) -> str:
    m = re.search(r"<!--\s*CHANGELOG_VERSION=([^>\s]+)\s*-->", text or "")
    return m.group(1) if m else ""


def read_changelog(mode: str = "粗览") -> str:
    """返回改动条例文本。mode 取值为：粗览（当前版本概要）/ 详细（本批逐条）/ 历史（以往各批）/ 全文。
    mode 非法时按粗览处理；输出限制在 12000 字以内。"""
    try:
        with open(CHANGELOG_PATH, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return "（改动条例文件不存在或读不了——这本身不该发生，报给部署者。）"
    # ver 必须在剔除版本注释之前取：原写法先删注释再取版本，永远得到「未知」。
    # 与 _changelog_inject_block 的顺序保持一致。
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
    """版本变更后的首次启动调用：把改动条例全文注入一轮，随后记录已读版本。
    读取失败不阻塞主流程（fail-open），该轮最多缺少全文。"""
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


# 启动加载时已损坏且 .bak 也无法恢复的记忆文件路径集合——
# 写盘守卫（_save_l2/_save_l3）据此拒绝覆盖写，宁可停止更新也不覆盖旧库。
# 进程内 set 重启即失：损坏文件会在下次启动被当成
# 「文件不存在」而以空库重新落盘，抹掉旧库存量。因此降级状态同步写入持久标记文件
# （<path>.degraded），启动加载时据此恢复守卫；人工修复文件后删除标记即恢复写入。
_MEM_DEGRADED = set()


def _degraded_marker_path(path: str) -> str:
    return path + ".degraded"


def _mark_degraded(path: str, reason: str = "") -> None:
    """把「文件已损坏、禁止覆盖写」记为持久标记，重启后仍拒绝写入。"""
    _MEM_DEGRADED.add(os.path.normpath(path))
    marker = _degraded_marker_path(path)
    try:
        tmp = marker + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"path": os.path.basename(path), "since": now_bj_str(), "reason": str(reason)[:200]},
                      f, ensure_ascii=False)
        os.replace(tmp, marker)
    except OSError as e:
        log_msg(f"[分层记忆] 降级标记写入失败（仍按进程内降级处理）：{e}")


def _is_degraded(path: str) -> bool:
    return os.path.normpath(path) in _MEM_DEGRADED

# ---------- 记忆准入：来源 / 证据 / 状态 ----------
ADMISSION_CANDIDATE_STATUS = ENTRY_STATUS_PENDING_VERIFY


def _admission_candidate_mode() -> bool:
    """返回是否处于严格模式。严格模式只影响之后的新写入，不重新判定已有条目。

    必须经 tuning.get() 读取约束配置的最新值（面板配置优先，.env/环境变量只提供默认值），
    不能读 tuning.MEMORY_CANDIDATE_MODE 模块属性，那是导入时的快照，不随配置变化。
    tuning 异常时回退到环境变量解析，与 memory_service._candidate_mode / bridge._strict_mode 口径一致。"""
    try:
        return bool(int(tuning.get("MEMORY_CANDIDATE_MODE")))
    except Exception:
        raw = (os.environ.get("MEMORY_CANDIDATE_MODE") or "").strip().lower()
        return raw in ("1", "true", "yes", "on")


def _is_legacy_admission_entry(entry) -> bool:
    """判断是否为旧格式条目：没有任何来源或准入字段。"""
    if not isinstance(entry, dict):
        return False
    return not any(k in entry for k in ("origin", "admission_decision", "author_role"))


def _migrate_legacy_entry(entry) -> bool:
    """为旧条目回填来源说明（legacy_unattributed）；不改内容、不改状态、不删除。"""
    if not isinstance(entry, dict) or not _is_legacy_admission_entry(entry):
        return False
    entry.update({
        "origin": memory_admission.ORIGIN_LEGACY,
        "author_role": memory_admission.AUTHOR_UNKNOWN,
        "evidence_refs": [],
        "evidence_quality": memory_admission.EVIDENCE_LEGACY_UNKNOWN,
        "admission_decision": memory_admission.DECISION_GRANDFATHERED,
        "admission_reason": "legacy_backfill",
        "admission_policy_version": memory_admission.POLICY_VERSION,
    })
    return True


def _l3_fact_visible(fact) -> bool:
    """判断 L3 条目可否注入：旧格式条目继续展示；新格式条目须通过准入（推断/未验证按 fail-closed 排除）。"""
    if not isinstance(fact, dict):
        return True
    if _is_legacy_admission_entry(fact):
        return True
    if (fact.get("admission_decision") == memory_admission.DECISION_GRANDFATHERED
            and fact.get("origin") == memory_admission.ORIGIN_LEGACY):
        return True
    return memory_admission.is_l3_eligible(fact)


class AsyncTieredMemory:
    """异步分层记忆管理器（L0 流水账 / L2 长期 / L3 核心；L1 为 qa_memory 本体）。
    文件读写均经 asyncio.to_thread；_lock 串行化写入与整理，避免并发冲突。"""

    def __init__(self, storage_dir: str):
        self.dir = storage_dir
        os.makedirs(self.dir, exist_ok=True)
        self.l0_path = os.path.join(self.dir, "L0_ledger.jsonl")
        self.l2_path = os.path.join(self.dir, "L2_long_term.json")
        self.l3_path = os.path.join(self.dir, "L3_core.json")
        self._lock = asyncio.Lock()
        self._tidy_running = False   # 防止重复调度整理任务
        # tidy 连续失败计数与上次失败时刻：达到 TIDY_FAIL_MAX 后停止重试并退避，机械安全阀照常回退
        self._tidy_fail_streak = 0
        self._tidy_last_fail_ts = 0.0
        # L2/L3 启动时同步加载（文件很小）；L1即qa_memory，由bot_state.json负责恢复
        self.l2_long_term = self._load_json(self.l2_path, [])
        self.l3_core = self._load_json(self.l3_path, copy.deepcopy(L3_CORE_DEFAULT))   # 深拷贝：dict() 浅拷贝会共享 facts 列表，tidy 追加会污染后续实例的缺省核心
        self.at_path = os.path.join(self.dir, "activity_trace.json")
        self.activity_trace = self._load_json(self.at_path, {"summary": "", "key_quotes": [], "open_items": [], "updated": 0.0})
        # 恢复上次进程留下的降级标记（重启后仍拒绝覆盖写，直到人工处理并删除标记）。
        for _p in (self.l2_path, self.l3_path, self.at_path):
            if os.path.exists(_degraded_marker_path(_p)):
                _MEM_DEGRADED.add(os.path.normpath(_p))
                log_msg(f"[分层记忆] ⛔ 发现降级标记，{os.path.basename(_p)} 继续禁止覆盖写："
                        f"{_degraded_marker_path(_p)}")
        # 记忆准入：旧格式 L2/L3 条目只回填来源字段（legacy_unattributed），不删改内容与状态
        self._admission_migrated = {"l2": 0, "l3": 0}
        # tidy 事务恢复：先撤销上次进程留下的未完成批次，再做迁移回填
        self._tidy_tx_recover()
        for _e in self.l2_long_term:
            if _migrate_legacy_entry(_e):
                self._admission_migrated["l2"] += 1
        if isinstance(self.l3_core, dict) and isinstance(self.l3_core.get("facts"), list):
            for _f in self.l3_core["facts"]:
                if _migrate_legacy_entry(_f):
                    self._admission_migrated["l3"] += 1
        if self._admission_migrated["l2"]:
            self._save_l2()
        if self._admission_migrated["l3"]:
            self._save_l3()
        if self._admission_migrated["l2"] or self._admission_migrated["l3"]:
            log_msg(f"[记忆准入] 旧条目回填 legacy_unattributed：L2 {self._admission_migrated['l2']} 条，L3 {self._admission_migrated['l3']} 条")
            _ctr("admission_legacy_l2", self._admission_migrated["l2"])
            _ctr("admission_legacy_l3", self._admission_migrated["l3"])
        # 上轮 L2 召回命中的条目快照（id 与关键词），record_pair 中据此做
        # 「真被使用」判定：ref_count 只表示被想起，ref_used 才表示被使用。
        self._last_recall_hits = []
        # 不使用 CoreSlot 双写镜像；L3_core.json 是唯一数据源。
        # L0 镜像：带 ID 与逐行哈希链。启动时对两份 JSONL 都做尾行防护
        # （坏尾段备份为 .corrupt-*，截断前复核边界，只告警不拒绝启动）。
        self.l0_events_path = os.path.join(self.dir, "L0_events.jsonl")   # 跟随 self.dir（不用模块级常量，防止第二实例或冒烟测试串库）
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
        try:   # 进程内碰撞检测基准集合：扫描镜像文件已有 ID（启动时一次，O(n) 每行一次 json）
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

    # ---------- 同步底层读写（统一在线程池执行） ----------
    @staticmethod
    def _load_json(path, default):
        """加载 JSON 文件，按三种情况处理：
        文件不存在（首次运行）返回 default；JSON 损坏时改名为 *.corrupt-<ts> 留证并尝试用 .bak 恢复；
        .bak 也不可用时记入 _MEM_DEGRADED，写盘守卫据此拒绝覆盖写，避免用默认值覆盖原有数据。"""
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
                    with open(path, "r", encoding="utf-8") as f:   # 句柄显式关闭（原裸 open 靠引用计数）
                        restored = json.load(f)
                    _ctr("memory_bak_restored")
                    log_msg(f"[分层记忆] 已从 .bak 恢复 {path}")
                    return restored
                except Exception as e2:
                    log_msg(f"[分层记忆] .bak 恢复失败（{e2}），该文件进入降级守卫")
            else:
                log_msg("[分层记忆] 无 .bak 可恢复，该文件进入降级守卫")
            _mark_degraded(path, f"corrupt and .bak recovery failed: {e}")
            return default

    def _append_ledger(self, records):
        with open(self.l0_path, "a", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())   # 断电时本批尾部不丢（残缺半行由 JSONL 尾行防护处理）

    # ---------- L0 带 ID 镜像（spec） ----------
    def _l0_new_id(self) -> str:
        """生成 L0 事件 ID：≥10 位 hex 随机段，进程内检测碰撞，冲突则换种子重新生成。"""
        for _ in range(3):
            nid = conv_core.new_id("l0")
            if nid not in self._l0_ids:
                self._l0_ids.add(nid)
                return nid
        _ctr("l0_id_collision")
        return conv_core.new_id("l0")   # 连续三次 ID 碰撞（10 位 hex 概率≈0）也放行

    def _append_l0_events(self, events: list) -> list:
        """把本批消息镜像写入 L0_events.jsonl（schema=1：id/ts/ts_epoch/actor/kind/role/content/note
        与 prev_hash/hash），在 legacy L0_ledger.jsonl 追加成功后执行。
        best-effort：镜像失败只计数并记日志，不影响 legacy 主路径。
        链断即停：失败后置 _l0_prev_hash=None，下批先重建链头再写，不带着断链继续。
        该文件当前没有读路径消费。"""
        if self._l0_prev_hash is None:
            t = conv_core.tail_guard_jsonl(self.l0_events_path)
            _last = t.get("last_obj") or {}
            self._l0_prev_hash = _last.get("hash") or self._l0_legacy_anchor
            _ctr("l0_chain_resume")
        _written = []
        for rec in events:
            # 字段与 spec 对齐（schema_version 命名 + 八个溯源字段齐全）；
            # 宿主扩展（role/note/ts_epoch）按规范收进 meta，不占顶层字段。
            _kind = rec.get("kind", "message")
            body = {
                "schema_version": 1,
                "id": self._l0_new_id(),
                "ts": now_bj_str(),
                "instance": "persona",
                "actor": persona.PERSONA["owner_pronoun"] if rec.get("role") == "user" else (
                    "我" if rec.get("role") == "assistant" else "system"),
                "kind": _kind,
                "content": rec.get("content"),
                "salience": {"message": 0.2, "note": 0.6}.get(_kind, 0.1),
                "visibility": "private",
                "portability": "full",
                "tags": [],
                "refs": [],
                "meta": {"role": rec.get("role"), "note": rec.get("note"),
                         "ts_epoch": rec.get("ts") or time.time()},
                "prev_hash": self._l0_prev_hash,
            }
            body["hash"] = conv_core.record_hash(body)
            try:
                with open(self.l0_events_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(body, ensure_ascii=False) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                self._l0_prev_hash = body["hash"]
                _written.append(body["id"])
                _ctr("l0_event_mirror_ok")
            except Exception as e:
                _ctr("l0_event_mirror_error")
                self._l0_prev_hash = None
                log_msg(f"[分层记忆] ⚠ L0_events 镜像失败（legacy 不受影响）：{e}")
                break
        return _written

    @staticmethod
    def _atomic_json_write(path, obj):
        """原子落盘：写 tmp 并 fsync 后 os.replace 替换，替换前把上一版留为 .bak。
        写入中断只影响 tmp，目标文件要么是旧版要么是新版，不存在中间状态。"""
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
        """解析 tidy 的模型输出：先剥离 ```json 围栏，再从每个 '{' 位置 raw_decode，
        取第一个能完整解析的 dict。输出前后有说明文字或含多个对象时，只取第一个合法对象。"""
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

    def _save_l2(self) -> bool:
        # 降级守卫：加载时损坏且无 .bak 的文件拒绝覆盖写，防止用 [] 加当趟新条目覆盖旧库
        if _is_degraded(self.l2_path):
            _ctr("memory_degraded_blocked")
            log_msg("[分层记忆] ⛔ L2 处于降级守卫（启动时损坏未恢复），本次不落盘；原文在 L0/sessions，等人工处理")
            return False
        try:
            self._atomic_json_write(self.l2_path, self.l2_long_term)
            _integrity_seal_record("L2_long_term.json")   # 落盘后写入哈希链
        except Exception as e:
            _ctr("memory_save_error")
            log_msg(f"[分层记忆] ⛔ L2 落盘失败，本次不折叠 L1、不删消息：{e}")
            return False
        return True

    def correct_topic(self, entry_id, topic):
        """按使用方指定纠正机器标注的 topic，只修改 topic 字段。
        写入走 _save_l2 的原子写与封链路径。"""
        ok, msg, old_topic, _new = correct_topic_entry(self.l2_long_term, entry_id, topic)
        _ctr("topic_corrected" if ok else "topic_correct_failed")
        if ok:
            if not self._save_l2():
                # 保存未落盘：回退内存中的改动，避免调用方误判为已保存
                for e in self.l2_long_term or []:
                    if isinstance(e, dict) and str(e.get("id") or "") == str(entry_id):
                        e["topic"] = old_topic
                        break
                return "X 保存失败，话题纠正未落盘（重启后会回滚）：" + msg
            log_msg("[话题纠正] %s" % msg)
        return ("OK " if ok else "X ") + msg

    def verdict_feel(self, entry_id, verdict):
        """裁定 feel_ai 草稿：认领后转正为 feel，「不认」永不转正。
        写入走 _save_l2 的原子写与封链路径。"""
        before = None
        for e in self.l2_long_term or []:
            if isinstance(e, dict) and str(e.get("id") or "") == str(entry_id):
                before = dict(e)
                break
        ok, msg, st = verdict_feel_entry(self.l2_long_term, entry_id, verdict)
        if ok:
            _ctr("feel_confirmed" if st == "confirmed" else "feel_rejected")
            if not self._save_l2():
                if before is not None:
                    for e in self.l2_long_term or []:
                        if isinstance(e, dict) and str(e.get("id") or "") == str(entry_id):
                            e.clear()
                            e.update(before)
                            break
                return "X 保存失败，感受验收未落盘（重启后会回滚）：" + msg
            log_msg("[感受验收] %s" % msg)
        else:
            _ctr("feel_verdict_failed")
        return ("OK " if ok else "X ") + msg

    def _save_l3(self) -> bool:
        if _is_degraded(self.l3_path):
            _ctr("memory_degraded_blocked")
            log_msg("[分层记忆] ⛔ L3 处于降级守卫，本次不落盘")
            return False
        try:
            self._atomic_json_write(self.l3_path, self.l3_core)
            _integrity_seal_record("L3_core.json")   # L3 入链：核心设定同样需要哈希链记录
        except Exception as e:
            _ctr("memory_save_error")
            log_msg(f"[分层记忆] ⛔ L3 落盘失败：{e}")
            return False
        return True
        # 不使用 CoreSlot 双写镜像；L3_core.json 是唯一数据源。

    # ---------- tidy 事务（可恢复 + 失败回滚） ----------
    # 目标：L2 保存失败后，L3 磁盘不保留新值、L1 折叠消息不提前移除、重试行为一致。
    # tidy_tx.json 记录事务状态（tx_id/阶段）；tidy_tx_l2_before.json / tidy_tx_l3_before.json
    # 是提交前的旧状态备份。全部成功时由 _tidy_tx_finish 删除这三个文件；
    # 中途崩溃时由启动时的 _tidy_tx_recover 统一撤销回旧值（chunk 仍在 L1，下轮重新整理，
    # 宁可重复也不丢记忆）。

    def _tidy_tx_paths(self):
        return (os.path.join(self.dir, "tidy_tx.json"),
                os.path.join(self.dir, "tidy_tx_l2_before.json"),
                os.path.join(self.dir, "tidy_tx_l3_before.json"))

    def _tidy_tx_begin(self):
        """进入提交阶段：备份 L2/L3 旧状态并写入事务元数据；已有未完成事务时沿用（幂等）。"""
        tx_path, l2_bak, l3_bak = self._tidy_tx_paths()
        if os.path.exists(tx_path):
            return   # 上次同进程残留：保留更老的备份（恢复逻辑只在 __init__ 跑）
        try:
            self._atomic_json_write(l2_bak, self.l2_long_term)
            self._atomic_json_write(l3_bak, self.l3_core)
            self._atomic_json_write(tx_path, {
                "tx_id": uuid.uuid4().hex[:12],
                "stage": "started",
                "ts": time.time(),
                "pid": os.getpid(),
            })
        except OSError as e:
            log_msg(f"[分层记忆] ⚠ tidy 事务备份写失败（继续无事务保护）：{e}")

    def _tidy_tx_stage(self, stage: str):
        tx_path, _, _ = self._tidy_tx_paths()
        if not os.path.exists(tx_path):
            return
        try:
            with open(tx_path, "r", encoding="utf-8") as f:
                tx = json.load(f)
            if isinstance(tx, dict):
                tx["stage"] = stage
                tx["updated"] = time.time()
                self._atomic_json_write(tx_path, tx)
        except (OSError, ValueError):
            pass   # 阶段推进是 best-effort，事务恢复以文件存在性为准

    def _tidy_tx_finish(self):
        """事务成功后删除事务的三个文件（含各自的 .bak）。"""
        for p in self._tidy_tx_paths():
            for q in (p, p + ".bak"):
                try:
                    if os.path.exists(q):
                        os.remove(q)
                except OSError:
                    pass

    def _tidy_tx_rollback_l3(self) -> bool:
        """L2 保存失败时用事务备份原子回写 L3（含哈希链写入），使 L3 不保留新值。"""
        _, _, l3_bak = self._tidy_tx_paths()
        if not os.path.exists(l3_bak):
            return False
        try:
            with open(l3_bak, "r", encoding="utf-8") as f:
                l3_old = json.load(f)
            self._atomic_json_write(self.l3_path, l3_old)
            _integrity_seal_record("L3_core.json")
            return True
        except Exception as e:
            _ctr("tidy_tx_rollback_failed")
            log_msg(f"[分层记忆] ⛔ L3 回滚失败，磁盘可能残留新值，等人工处理：{e}")
            return False

    def _tidy_tx_recover(self):
        """启动自检：发现未完成的 tidy 事务则撤销，把 L2/L3 恢复到事务前状态，返回撤销说明或 None。
        不改动 L1：已折叠消息若尚未删除，下一轮会重新整理（允许重复，不丢记忆）。"""
        tx_path, l2_bak, l3_bak = self._tidy_tx_paths()
        if not os.path.exists(tx_path):
            return None
        try:
            with open(tx_path, "r", encoding="utf-8") as f:
                tx = json.load(f)
            if not isinstance(tx, dict):
                tx = {"stage": "unknown"}
        except (OSError, ValueError):
            tx = {"stage": "unreadable"}
        restored = []
        for bak, target in ((l2_bak, self.l2_path), (l3_bak, self.l3_path)):
            if not os.path.exists(bak):
                continue
            try:
                with open(bak, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self._atomic_json_write(target, data)
                restored.append(os.path.basename(target))
            except Exception:
                pass
        if "L2_long_term.json" in [os.path.basename(p) for p in restored]:
            self.l2_long_term = self._load_json(self.l2_path, [])
        if "L3_core.json" in [os.path.basename(p) for p in restored]:
            self.l3_core = self._load_json(self.l3_path, copy.deepcopy(L3_CORE_DEFAULT))   # 深拷贝：dict() 浅拷贝会共享 facts 列表，tidy 追加会污染后续实例的缺省核心
        self._tidy_tx_finish()
        log_msg(f"[分层记忆] ⚠ 发现未完成的 tidy 批次事务（stage={tx.get('stage')}），已撤销回滚：{restored or '无备份可回写'}")
        _ctr("tidy_tx_recovered")
        return {"tx": tx, "restored": restored}

    def _save_activity_trace(self):
        try:
            self._atomic_json_write(self.at_path, self.activity_trace)
            _integrity_seal_record("activity_trace.json")   # 活动线索入链
        except Exception as e:
            log_msg(f"[分层记忆] 活动线索保存失败: {e}")

    # ---------- L1（qa_memory）辅助 ----------
    @staticmethod
    def _qa() -> list:
        return get_qa_memory()  # 每次现取全局引用（经 state hook 绑定到 coc 的活动对象），兼容 load_state 的重绑定

    @staticmethod
    def est_tokens() -> int:
        """估算 L1 的 token 占用（中文约 1.5 token/字，按全部消息内容长度计算）。"""
        return int(sum(len(m.get("content", "")) for m in get_qa_memory()) * 1.5)

    # ---------- 核心写入 ----------
    async def record_pair(self, user_msg: str, assistant_msg: str):
        """记录一轮对话：L0 流水账（线程池写入）与 L1 工作记忆（qa_memory）。
        超过 token 阈值时调度后台整理，不阻塞当前回复。
        分层记忆关闭时只写 L1，不写 L0，也不触发整理。"""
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
            # legacy 落账后写入带 ID 的镜像（锁内同批同序；失败不影响上面的 legacy 行）
            _l0_ids_added = await asyncio.to_thread(self._append_l0_events, [
                {"role": "user", "content": user_msg, "ts": ts},
                {"role": "assistant", "content": assistant_msg, "ts": _pair_ts2},
            ])
            # qa_memory 也带 ts 和 L0 事件 id：整理时按它切「当日概要」的日期分组，并给 tidy 产物留证据锚
            _user_ev = _l0_ids_added[0] if len(_l0_ids_added) > 0 else ""
            _asst_ev = _l0_ids_added[1] if len(_l0_ids_added) > 1 else ""
            self._qa().append({"role": "user", "content": user_msg, "ts": ts, "event_id": _user_ev})
            self._qa().append({"role": "assistant", "content": assistant_msg, "ts": time.time(), "event_id": _asst_ev})
            # 上一轮召回命中且本轮回答确实用到（关键词重叠 ≥1）时 ref_used+1。
            # ref_count（被想起）与 ref_used（被使用）分开记录：前者是排序信号，后者才是留存信号
            # （实测 ref 约 37870 而 confirm 66，「被想起」与「真有用」相差两个数量级）。当前零行为变化：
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
        """L1 超过触发线且当前没有整理任务在跑时，启动后台整理任务（不阻塞当前回复）。
        失败退避与 tidy_loop 同规则：streak ≥ TIDY_FAIL_MAX 时不再启动；
        streak > 0 时按指数退避，未到下次尝试时间不启动，避免反复发起注定失败的整理。
        任一路径成功一次即清零 streak。"""
        tuning.refresh(globals())
        if not TIERED_MEMORY_ENABLED:
            return
        if self._tidy_running:
            return
        if self.est_tokens() <= MEM_TOKEN_TRIGGER:
            return
        if self._tidy_fail_streak >= TIDY_FAIL_MAX:
            return   # 停试退避（与周期路径同规）：不再发起注定失败的调用；结构化告警会提示，机械安全阀回退
        if self._tidy_fail_streak > 0:
            backoff = MEM_TIDY_INTERVAL * (2 ** min(self._tidy_fail_streak, 4))
            if time.time() - self._tidy_last_fail_ts < backoff:
                return
        try:
            asyncio.get_running_loop().create_task(self.tidy_until_target(reason))
        except RuntimeError:
            pass  # 事件循环未启动时忽略，由 tidy_loop 周期任务处理

    def _schedule_safety_valve(self):
        """在 LLM 整理停摆导致 token 超过硬上限时，调度纯代码折叠作为保底手段。"""
        tuning.refresh(globals())
        if not TIERED_MEMORY_ENABLED:
            return
        if self.est_tokens() <= MEM_HARD_CAP:
            return
        try:
            asyncio.get_running_loop().create_task(self.mechanical_safety_valve())
        except RuntimeError:
            pass

    async def mechanical_safety_valve(self):
        """LLM 不可用（断网或整理连续失败）时的最后手段：
        1) 先把原文整段写入 sessions.jsonl，保留 verbatim 原始文本；
        2) 再把 qa_memory 截到最近 MEM_KEEP_RECENT 条。
        纯代码执行，不依赖模型调用。"""
        tuning.refresh(globals())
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

    # ---------- 整理（保留日期、判断与想法，再决定整理内容） ----------
    def _take_fold_snapshot(self):
        """取最旧一块消息的快照；不立即移除，整理成功后才移除，失败则原样保留。"""
        tuning.refresh(globals())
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
        """把当前活动线索渲染为提示词段落，使模型在现有状态上更新，而非仅凭更早的对话重建。
        输出包在 <sys_inject> 标记内，表明是系统注入的即时状态而非对话；
        配合 MEM_TIDY_PROMPT 第 13 条，不进入四类产物。"""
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
        """执行一轮整理：取快照 → 模型摘要（requests 在线程池）→ 写 L2 → 移除已折叠消息。"""
        tuning.refresh(globals())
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
        # 近邻条目（裁决目标）：现有 L2 中关键词与折叠文本重叠的 active 条目，带 ID 附给 prompt。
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
            _ctr("inj_neigh_dropped", len(_neigh_scored) - 12)   # 截断需可观测
            _neigh_scored = _neigh_scored[:12]

        # 证据窗：近 3 天 L2 中与该条 keywords 机械重叠（至少 1 个实词关键词）的 active 条目。
        # 「现在已经」只能引用这里的证据；查无证据时不做任何修改（沉默不是变化的证据）。
        # 引用格式须带日期与原话片段。约定与保护类条目不走此窗口（很少被重提，改走复查日期周期）。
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

        # 笔记近邻：使用方笔记（agent_notes.md 索引）中关键词与折叠文本重叠的条目，取 top6 附给 prompt。
        # UPDATE/DELETE 落档后需要能对笔记中的旧说法写更正批注，因此目标必须先给出（闭世界）。
        # 行号不进上下文：宿主侧维护 nb 编号到行号的注册表，模型只引用 nb 编号。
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
            _ctr("nb_neigh_dropped", len(_nb_scored) - 6)               # 截断需可观测
            _nb_scored = _nb_scored[:6]
        if _nb_scored:
            _nb_lines = []
            for _i, (_h, _e) in enumerate(_nb_scored, 1):
                _hnd = f"nb{_i}"
                # 注册表带条目 ID：批注落盘优先按 ID 寻址（notes.annotate_note
                # 内部锚点重解析当前行号）；旧索引遗留条目回退行号寻址。行号仍用于显示。
                _nb_registry[_hnd] = (_e.get("id"), int(_e.get("line") or 0))
                _nb_lines.append(sanitize_inject(
                    f"{_hnd} | {_e.get('ts','')} | part={_e.get('part','note')} | "
                    f"{str(_e.get('summary',''))[:40]} | 关键词: {','.join((_e.get('keywords') or [])[:5])}"))
            notebook_str = "\n".join(_nb_lines)
        else:
            notebook_str = "（无{{NOTEBOOK_NAME}}近邻）"

        # 注入只发生在拼 prompt 这一步（threads/trace 两个系统段），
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
            self._tidy_fail_streak += 1          # 连续失败计数（≥TIDY_FAIL_MAX 时停止重试并退避）
            self._tidy_last_fail_ts = time.time()
            _ctr("tidy_fail")
            return False
        # token 成本计量：tidy 每趟记录 LLM token 花费，按日聚合进每日统计
        try:
            _usage = resp.get("usage") or {}
            if _usage.get("total_tokens"):
                _ctr("tidy_tokens", int(_usage["total_tokens"]))
        except Exception:
            pass
        raw = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        raw = raw.strip()
        # 解析模型输出：原先的贪婪正则 r"\{.*\}" 遇两个对象或尾随散文即整趟作废；
        # 现在先剥 ```json 围栏，再从每个 '{' 位置 raw_decode 取第一个合法 dict。
        data = None
        try:
            data = self._parse_tidy_json(raw)
        except Exception:
            data = None
        if not isinstance(data, dict):
            # 解析失败时落盘原始输出供事后对照（只追加不覆盖，便于区分格式漂移与模型输出异常）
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
        date_day = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")   # 仅作条目 date 字段（整理执行日期）
        # 相对时间替换的基准为折叠块自身的日期；仅单日块替换，跨日或缺 ts 不替换
        _rel_base = self._fold_chunk_base(chunk)
        # 退化监控（仅记录）：tidy 输出原文的 rep/conc/mattr50——若整理时复读，L2 会写进重复条目（永久追加）
        try:
            log_msg(degeneration.summarize(degeneration.observe(raw, kind="tidy_raw")))
        except Exception:
            pass
        # NONE 门控：显式无产出不等于解析失败，防止把 NONE 误判为失败而触发重试风暴
        explicit_none = bool(data.get("NONE"))
        if explicit_none:
            _ctr("tidy_none")
        items = data.get("长期记忆") or []
        if not isinstance(items, list):
            items = []
        # 产出钳制：产出数量同样是可调参数。超出部分直接舍弃并计数——
        # 注：UPDATE/DELETE 裁决算子落地后，裁决类产出不计入本配额。
        if len(items) > MEM_TIDY_MAX_ITEMS:
            _ctr("skip_over_quota", len(items) - MEM_TIDY_MAX_ITEMS)
            items = items[:MEM_TIDY_MAX_ITEMS]
        # 原文整段落档（verbatim 层）：derived 锚 = 落档时间戳，重审/回查靠它回原文
        archived_at = await asyncio.to_thread(_append_sessions_jsonl, chunk)
        # 时间锚：对话时间区间 [ts_min, ts_max] 由代码计算（模型不参与，避免编造锚点）；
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
            # 话题目录：tidy 写入时标注目录、绑、感受草稿——
            # 词表外与缺省一律留空（未归档对使用方可见，不造新词）；感受按使用方判据，机器草稿不注入。
            dir_topic, bind, feel_ai = normalize_tidy_topic_bind_feel(it, _rel_base, self._sanitize_relative_time)
            try:
                salience = min(1.0, max(0.0, float(it.get("重要性", 0.5))))
            except (TypeError, ValueError):
                salience = 0.5   # 重要性二分：缺省为一般事实（0.5 会随时间归档并走重审，不再默认免衰减）
            context_s = self._sanitize_relative_time(str(it.get("情境") or "").strip(), _rel_base)
            judgment = self._sanitize_relative_time(str(data.get("判断") or "").strip(), _rel_base) if i == 0 else ""
            thoughts = self._sanitize_relative_time(str(data.get("想法") or "").strip(), _rel_base) if i == 0 else ""
            # 敏感词拦截（写入出口）：L2 是派生层，密钥形态串不允许落档；命中则整条跳过并计数。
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
                     "context": context_s,                    # 编码情境：用于召回线索匹配
                     "protected": bool(it.get("保护")),        # 保护标志：不参与衰减（衰减阶段跳过）
                     "topic": dir_topic,                       # 话题目录：使用方定义的词表，词表外留空即未归档
                     "bind": bind,                             # 绑定标记（衰减判据：是否绑定具体动作或人，不看次数）
                     "feel_ai": feel_ai,                       # 感受草稿：待使用方逐条确认转正；不参与召回注入
                     "_evidence_quote": str(it.get("证据") or "").strip(),
                     "derived": {"archived_at": archived_at, "count": len(chunk), **(_chunk_anchor or {})}}
            if i == 0:  # 首条携带本轮AI留下的判断与自主想法
                entry["judgment"] = judgment
                entry["thoughts"] = thoughts
                entry["salience"] = max(salience, 0.8)   # 带判断的条目至少认知级
            new_entries.append(entry)
        # 「试过不行」显式类别：认知型权重 0.8，上限 3 条，用于避免重复踩坑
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
            # 模型认为没有值得长期记住的内容时，把判断/想法记作整理痕迹，消息仍从 L1 折叠出
            # （NONE 门控下同样走这里：痕迹条只记录判断，不算凑数长期记忆）
            new_entries.append({
                "date": date_day, "type": "tidy_note",
                "content": f"[整理判断] {self._sanitize_relative_time(str(data.get('判断') or '本段无需长期记忆').strip(), _rel_base)}",
                "keywords": ["整理"],
                "thoughts": self._sanitize_relative_time(str(data.get("想法") or "").strip(), _rel_base),
                "thread_id": "", "links": [], "salience": 0.1,   # 过程性痕迹，正常衰减
                "derived": {"archived_at": archived_at, "count": len(chunk), **(_chunk_anchor or {})},
            })
        # 记忆准入：tidy 产物默认不能直接变为 active，统一经过来源与证据判定；
        # 证据必须是本批 chunk 里真实用户消息的精确子串，且能指到带 id 的 L0 事件。
        _adm_mode = _admission_candidate_mode()
        _chunk_events = []
        for _m in chunk:
            if isinstance(_m, dict):
                _chunk_events.append({
                    "id": str(_m.get("event_id") or ""),
                    "role": _m.get("role") or "",
                    "type": "message",
                    "text": _m.get("content") or "",
                })
        for _entry in new_entries:
            _quote = str(_entry.pop("_evidence_quote", "") or "").strip()
            _refs = []
            if _quote and _chunk_events:
                _nq = memory_admission._norm_text(_quote)
                for _ce in _chunk_events:
                    if (_ce.get("role") == "user" and _ce.get("id")
                            and _nq and _nq in memory_admission._norm_text(_ce.get("text"))):
                        _refs.append(_ce["id"])
            _ev = memory_admission.validate_evidence(_refs, _quote, _chunk_events)
            _origin = (memory_admission.ORIGIN_TIDY_USER_STATEMENT if _quote
                       else memory_admission.ORIGIN_AGENT_INFERENCE)
            _admit = memory_admission.decide_admission(
                origin=_origin, author_role=memory_admission.AUTHOR_TIDY,
                evidence_refs=_refs, evidence_text=_quote, evidence=_ev,
                secret_hit=0, conflict_unresolved=False, explicit_user_request=False,
                candidate_mode=_adm_mode,
                active_status=ENTRY_STATUS_ACTIVE,
                candidate_status=ADMISSION_CANDIDATE_STATUS,
                rejected_status="rejected")
            _entry.update(_admit)
            if _quote and isinstance(_entry.get("derived"), dict):
                _entry["derived"]["evidence_text"] = _quote[:400]
            _ctr("admission_status_" + str(_admit.get("status") or "unknown"))
            _ctr("admission_reason_" + str(_admit.get("admission_reason") or "unknown"))
        async with self._lock:
            # 落盘失败必须可见且可回滚：先留 L2/L3 快照，任何一步写盘失败
            # 就恢复内存态、不删 L1 消息、返回 False，等下一轮重试（宁可重复整理也不丢记忆）。
            _l2_before = copy.deepcopy(self.l2_long_term)
            _l3_before = copy.deepcopy(self.l3_core)
            # 事务登记：第一次磁盘写入前登记事务并备份旧状态
            self._tidy_tx_begin()
            # L3 核心新增（只增不删，重复内容跳过）。代码层强制 ≤2 条（原先只写在 prompt 里）
            # facts 已迁移为 dict：新增按 dict 写入（id/date/source/topic/
            # claim_type/content/superseded/expires）；「推断：」前缀对应 claim_type=推断，
            # 注入与翻读始终带「机器推断」标注，不冒充使用方原话）；去重按 content 文本级（跨形态）。
            adds = data.get("核心新增") or []
            if isinstance(adds, list):
                changed = False
                l3_added = 0
                _today_l3 = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
                _now_l3 = now_bj_str()
                _exist = {_l3_fact_text(f) for f in self.l3_core.setdefault("facts", [])}
                for a in adds[:2]:
                    _a_evidence = ""
                    if isinstance(a, dict):
                        _a_evidence = str(a.get("证据") or a.get("evidence") or "").strip()
                        a = str(a.get("内容") or a.get("content") or "").strip()
                    else:
                        a = str(a).strip()
                    _is_infer = a.startswith("推断：") or a.startswith("推断:")
                    _content = a[3:].strip() if _is_infer else a
                    if not _content or _content in _exist:
                        continue
                    _s2n, _s2m = secret_find(_content + " " + _a_evidence)
                    if _s2m:
                        _ctr("secret_blocked")
                        _ctr("skip_secret")
                        log_msg(f"[敏感词] L3核心新增含密钥形态（{_s2n}），跳过：{_content[:40]!r}")
                        continue
                    # 记忆准入：L3 只接受有用户原话证据确认的稳定事实；
                    # 模型推断不能作为常驻事实；严格模式下禁止新增任何模型派生的 L3 facts。
                    if _is_infer:
                        _ctr("l3_inferred_blocked")
                        log_msg(f"[记忆准入] L3 拒绝模型推断事实：{_content[:40]!r}")
                        continue
                    if _adm_mode:
                        _ctr("l3_strict_blocked")
                        continue
                    _a_refs = []
                    if _a_evidence and _chunk_events:
                        _naq = memory_admission._norm_text(_a_evidence)
                        for _ce in _chunk_events:
                            if (_ce.get("role") == "user" and _ce.get("id")
                                    and _naq and _naq in memory_admission._norm_text(_ce.get("text"))):
                                _a_refs.append(_ce["id"])
                    _a_ev = memory_admission.validate_evidence(_a_refs, _a_evidence, _chunk_events)
                    if not _a_ev.get("ok"):
                        _ctr("l3_unverified_blocked")
                        log_msg(f"[记忆准入] L3 缺少可核对的用户原话证据，拒绝写入：{_content[:40]!r}（{_a_ev.get('reason')}）")
                        continue
                    # L3 guard：facts 满 N 后拒绝一切使 L3 变大的写入，
                    # 显式拒绝（计数+日志）不静默截断；缩容路径（verify 裁决）不在本增长点，天然放行。
                    # L3_SINK_ENABLED=True 时取消条数上限检查，改由注入侧的常驻预算控制
                    # （预算满才移出常驻展示，并用目录行明示，数据仍只追加、不删除）；False 时保持上述条数上限。
                    if (not L3_SINK_ENABLED) and len(self.l3_core["facts"]) >= L3_FACTS_MAX:
                        _ctr("l3_guard_rejected")
                        log_msg(f"[L3守卫] facts 已满 {len(self.l3_core['facts'])}/{L3_FACTS_MAX}，"
                                f"拒绝新增（新事实走 verify 裁决换血，不硬挤）：{_content[:40]!r}")
                        continue
                    self.l3_core["facts"].append({
                        "id": "f_" + uuid.uuid4().hex[:12],
                        "date": _today_l3, "source": "tidy",
                        "topic": l3_topic_of(_content), "bind": "",
                        "claim_type": "概括",
                        "content": _content, "superseded": False, "expires": "",
                        "origin": memory_admission.ORIGIN_TIDY_USER_STATEMENT,
                        "author_role": memory_admission.AUTHOR_TIDY,
                        "evidence_refs": list(_a_refs),
                        "evidence_quality": memory_admission.EVIDENCE_EXACT_USER_QUOTE,
                        "evidence_text": _a_evidence[:400],
                        "admission_decision": memory_admission.DECISION_AUTO_ACTIVE,
                        "admission_reason": memory_admission.REASON_VERIFIED_USER_STATEMENT,
                        "admission_policy_version": memory_admission.POLICY_VERSION,
                        "created_at": _now_l3})
                    _exist.add(_content)
                    changed = True
                    l3_added += 1
                if len(adds) > 2:
                    _ctr("skip_over_quota", len(adds) - 2)
                if changed:
                    self._tidy_tx_stage("l3_saving")
                    _ok3 = await asyncio.to_thread(self._save_l3)
                    if not _ok3:
                        # L3 未写入磁盘：撤销内存态并清除事务（无部分提交）
                        self.l3_core = _l3_before
                        self._tidy_tx_finish()
                        _ctr("tidy_abort_save")
                        log_msg("[分层记忆] L3 落盘失败，本批已整体放弃（未部分提交）")
                        return False
                    self._tidy_tx_stage("l3_saved")
                _ctr("l3_written", l3_added)
                if ((not L3_SINK_ENABLED) and len(self.l3_core.get("facts", [])) >= L3_FACTS_WARN
                        and not getattr(self, "_l3_warn_fired", False)):
                    self._l3_warn_fired = True
                    _ctr("l3_guard_warn")
                    log_msg(f"[L3守卫] ⚠ facts 达 {len(self.l3_core.get('facts', []))}/{L3_FACTS_MAX}"
                            f"（90% 预警线），接近容量上限——该安排 verify 缩容了")
            # 已折叠消息的移除放在 L2 落盘成功之后，避免出现「L1 已删、L2 未写入」。
            # ---------- 五算子裁决落档（UPDATE/DELETE/KEEP_BOTH/ADD/NOOP） ----------
            # 设计约束：不改写、不删除——旧条目只标记 status=superseded 并写入 supersedes_by/invalid_at 指针，原文永不物理修改。
            verdict_entries = []
            verdicts = data.get("裁决") if isinstance(data.get("裁决"), list) else []
            _id2entry = {str(e.get("id")): e for e in self.l2_long_term if e.get("id")}
            _next_id = 0
            for _e in self.l2_long_term:
                _m = re.fullmatch(r"e(\d+)", str(_e.get("id") or ""))
                if _m:
                    _next_id = max(_next_id, int(_m.group(1)))
            _invalid_now = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M")
            _nb_tasks = []   # 笔记批注任务：(nb 编号, 批注文本)，仅在落档成功后收集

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
                    _ctr("verdict_no_target")   # 不接受不存在的 ID
                    continue
                if op in ("NOOP", ""):
                    _ctr("verdict_noop")
                    continue
                if op in ("UPDATE", "KEEP_BOTH") and not newc:
                    _ctr("verdict_noop")
                    continue
                # 反义防并（prompt 第 15 条的代码回退）：否定词/数字/日期不一致时强制改判 KEEP_BOTH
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
                    tgt["supersedes_by"] = _nid           # 更正指针：曾被记为 X → 已更正为 Y
                    tgt["invalid_at"] = _invalid_now      # 双时间轴：记录失效时刻
                    tgt["superseded_reason"] = reason
                    # 使用方写的过渡说明（不覆盖旧值，只挂过渡句；旧条被召回时注入层优先显示它）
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
                    # 笔记批注收集（被反义防并改判为 KEEP_BOTH 的不会到此——旧条未作废则不出批注）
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
                    tgt["conflict_pair"] = _nid           # 双向登记：注入层据此标注两条相互矛盾的条目
                    tgt["ever_conflicted"] = True         # error-gated：冲突未裁决即视为出过错，双方进入优先复审池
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
                    # ADD 表示补充新记录、保留旧条：计入条数配额（仅 UPDATE/DELETE/KEEP_BOTH 冲突裁决豁免）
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
            # 笔记批注落盘：闭世界（nb 编号只认本轮注册表，编造的拒绝）+ 按行号降序应用
            # （annotate_note 插入会平移后续行号，先高后低互不影响）。annotate_note 内部自带
            # 200 字钳制/密钥扫描/索引平移；批注由使用方书写（机器只处理位置，不代写内容）。
            for _hnd, _txt in _nb_tasks:
                if _hnd and _hnd not in _nb_registry:
                    _ctr("nb_anno_bad_handle")        # 编造的 nb 编号不在闭世界内，拒绝
                    log_msg(f"[{{NOTEBOOK_NAME}}批注·整理] 编造nb编号被拒：{_hnd!r}")
                elif not _txt:
                    _ctr("nb_anno_missing")           # 提供了目标但未提供内容
            _nb_ok = []
            for _hnd, _txt in _nb_tasks:
                if _hnd in _nb_registry and _txt:
                    _eid, _ln = _nb_registry[_hnd]
                    _nb_ok.append(((_eid, int(_ln or 0)), _txt))
            # 降序按行号：annotate_note 插入平移后续行号，先高后低互不影响；
            # 带 ID 的条目由 annotate_note 内部重解析行号，排序仍用注册时的行号值（同批一致）。
            for (_eid, _ln), _txt in sorted(_nb_ok, key=lambda x: -x[0][1]):
                try:
                    # 有条目 ID 时按 ID 寻址（新索引统一补发后必然存在）；遗留无 ID 时走行号路径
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
            # 新条目统一补 id 与来源批次（revoke_source 依赖它按批作废）
            for _ne in new_entries + verdict_entries:
                if not _ne.get("id"):
                    _ne["id"] = _new_eid()
                _ne.setdefault("source_event_id", str(archived_at))
            # L2追加 + 重建话题内关联 links + 落盘（原始消息已在L0流水账，无需重复写）
            self.l2_long_term.extend(new_entries + verdict_entries)
            # links 重建是 O(n²) 纯 CPU 计算，放到线程池执行，避免阻塞事件循环
            await asyncio.to_thread(self._rebuild_links)
            self._tidy_tx_stage("l2_saving")
            _ok2 = await asyncio.to_thread(self._save_l2)
            if not _ok2:
                # L2 保存失败时：L3 磁盘回滚到事务前值，内存副本一并退回，
                # L1 折叠消息不动（删除在 L2 成功之后），整批无部分提交，重试行为一致。
                _l3_disk_rolled = self._tidy_tx_rollback_l3()
                self.l2_long_term = _l2_before
                self.l3_core = _l3_before
                self._tidy_tx_finish()
                _ctr("tidy_abort_save")
                _ctr("tidy_tx_l3_rolled_back")
                log_msg("[分层记忆] ⛔ L2 落盘失败，批次已回滚：%s，L1 未折叠，等下一轮重试"
                        % ("L3 已回写到旧值" if _l3_disk_rolled else "本批未写 L3"))
                return False
            # L2 确认落盘后才删除已折叠的 L1 消息（仅当头部仍是快照中的原对象）。
            qa = self._qa()
            if len(qa) >= len(chunk) and all(qa[i] is chunk[i] for i in range(len(chunk))):
                get_qa_memory()[:] = qa[len(chunk):]
            # L1.5 活动线索：当前进行中的话题/事项（含关键原话），折叠后仍持续可见，不参与衰减
            act = data.get("活动线索") or {}
            if isinstance(act, dict):
                old_at = self.activity_trace or {}

                def _no_secret(x, tag):
                    """脱敏守卫：活动线索会逐字注入每轮 prompt，密钥形态的字符串不得写入。"""
                    _sn, _sm = secret_find(x)
                    if _sm:
                        _ctr("secret_blocked")
                        _ctr("skip_secret")
                        log_msg(f"[敏感词] 活动线索{tag}含密钥形态（{_sn}），丢弃：{str(x)[:40]!r}")
                        return ""
                    return x

                at_summary = _no_secret(self._sanitize_relative_time(str(act.get("摘要") or "").strip(), _rel_base), "摘要")
                # 关键原话永不替换：prompt 第 9 条要求逐字照抄，
                # 代码侧若把其中的「昨天」改掉，等于机器改写「原话」，自相矛盾
                at_quotes = [y for q in (act.get("关键原话") or []) if str(q).strip()
                             for y in [_no_secret(str(q).strip(), "原话")] if y][:3]
                at_open = [y for t in (act.get("未完成") or []) if str(t).strip()
                           for y in [_no_secret(self._sanitize_relative_time(str(t).strip(), _rel_base), "未完成")] if y][:5]
                closed = {self._sanitize_relative_time(str(x).strip(), _rel_base)
                          for x in (act.get("已结束") or []) if str(x).strip()}
                # 现有线索中未被明确标记结束的项一律保留（保留旧项优于丢失信息）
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
            # 当日概要写入滚动槽位（近因时间轴，取代独立的 rolling 摘要器）
            daily = data.get("当日概要") if isinstance(data.get("当日概要"), list) else []
            roll_lines = []
            per_day_cnt = {}   # 代码层强制每天最多三行（原先只写在 prompt 第 12 条里）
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
        # 守恒断言：三项一致性检查（只检查不修复；不平项写日志并计数，不中断 tidy 流程）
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
        # 成功一趟即重置连续失败计数；同时记录写路径计数、当日计数快照与 prompt 版本
        self._tidy_fail_streak = 0
        _ctr("l2_written", len(new_entries) + len(verdict_entries))
        log_msg(f"[分层记忆] 整理完成（{reason}｜prompt={PROMPT_VERSION}）：折叠{len(chunk)}条→"
                f"L2新增{len(new_entries)}+裁决{len(verdict_entries)}条（NONE={explicit_none}）、"
                f"日行{len(roll_lines)}行，L1剩余{len(self._qa())}条（约{self.est_tokens()}token），"
                f"L3核心{len(self.l3_core.get('facts', []))}条")
        log_msg(f"[对账·今日] {_daily_snapshot()}")
        # 整批全部落盘成功（L3/L2 已确认，L1 已折叠）后删除事务的三个文件
        self._tidy_tx_finish()
        return True

    async def tidy_until_target(self, reason: str, max_rounds: int = None):
        """连续整理直到 token 低于目标值或达到轮数上限，最后执行 verify→decay。"""
        tuning.refresh(globals())
        if max_rounds is None:
            max_rounds = MEM_TIDY_MAX_ROUNDS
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
            # 月记：跨月首次整理成功时把上月日行汇总成月记（低频、幂等、失败静默）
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
        """为旧条目补齐缺失的 status/ref_count 等字段默认值；原地修改条目。"""
        if "status" not in entry:
            # 记忆准入：旧格式缺 status 补为 active；新格式缺 status 视为未知，按 fail-closed 置为待核
            entry["status"] = (ENTRY_STATUS_ACTIVE if _is_legacy_admission_entry(entry)
                               else ADMISSION_CANDIDATE_STATUS)
        entry.setdefault("ref_count", 0)
        entry.setdefault("confirm_count", 0)
        entry.setdefault("decay_score", 1.0)
        entry.setdefault("thread_id", "")
        entry.setdefault("links", [])
        entry.setdefault("conflict_streak", 0)   # 连续被验冲突次数：连续 2 次才静默（防单次误判）
        entry.setdefault("rescued_count", 0)     # 从待核队列恢复的次数（每次恢复都需留痕）
        entry.setdefault("rescue_log", [])       # 每次寻回：{date, reason}
        # ---------- 治理字段（统一补齐） ----------
        entry.setdefault("id", "")               # 条目唯一 ID（e<N>）：存量由迁移脚本补齐，新条目构造时生成
        entry.setdefault("source_event_id", "")  # 来源可溯：tidy 事务 ID 或「用户指令」，revoke_source 依赖它按批作废
        entry.setdefault("invalid_at", "")       # 双时间轴：被更正或作废的时刻
        entry.setdefault("supersedes_by", "")    # 更正指针：被哪条新 ID 更正（只追加，旧值永不物理改写）
        entry.setdefault("sought_count", 0)      # 双账分离：使用方或工具主动回查的次数，与 ref_count（每轮被想起）分开记
        entry.setdefault("context", "")          # 编码情境：何时/对谁/为何，一句话级，提升召回线索匹配
        entry.setdefault("expires", "")          # 约定或守则的复查日期，到期自动降级为待核而非默认续期
        entry.setdefault("protected", False)     # 保护标志：不参与衰减（保护清单、使用方点名、tidy 判定）
        entry.setdefault("conflict_pair", "")    # KEEP_BOTH 的对方条目 ID：注入层据此标注两条相互矛盾
        # ---------- error-gated：出过错标记与送审冷却 ----------
        entry.setdefault("ever_conflicted", False)  # 曾有冲突信号（verify 判 conflict 或 tidy 判 KEEP_BOTH）：只置位不清除，作为永久历史
        entry.setdefault("last_verify_date", "")    # 最近一次被 verify 裁决的日期：error-gated 送审冷却用

    @staticmethod
    def _classify_type(entry: dict) -> str:
        """按粗粒度类型分类条目：判断/约定类权重高，日常流水类权重低。"""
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
        """返回衰减公式中的类型权重，避免重要但长期未被引用的条目被遗忘。"""
        return {
            "contract": 1.30,   # 约定/承诺权重高：零引用零确认也能维持 1-2 个月
            "judgment": 1.40,   # 判断/想法权重最高
            "daily":    0.85,   # 日常流水
            "tidy_note":0.60,
            "clear_marker": 0.1,
        }.get(typ, 0.90)

    def _entry_salience(self, entry) -> float:
        """返回条目重要性：显式标注优先；存量无标注的条目按类型词表取值
        （contract/judgment→0.8，其余→0.2）。"""
        try:
            v = float(entry.get("salience"))
            if 0.0 <= v <= 1.0:
                return v
        except (TypeError, ValueError):
            pass
        return 0.8 if self._classify_type(entry) in ("contract", "judgment") else 0.2

    def _derived_original(self, entry) -> str:
        """取条目来源段的原始对话（由 derived 锚指向 sessions.jsonl）。无锚返回空串。"""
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
        """相关度打分：关键词命中 + 字符二元组重叠 + 时间近因 + 引用次数。
        不依赖关键词精确子串命中，换说法也能召回相关记忆。"""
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

    # 词表只保留「日精度」词，即替换后能给出正确日期的那几个。
    # 模糊词（最近/现在/刚才/今年/上周/这个月…）换出来的都是假精确，永不替换；
    # 它们仍被 MEM_TIDY_PROMPT 第 5 条禁止，代码侧不再代为替换。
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
        """返回折叠块的相对时间基准：块内消息 ts 同属一天时返回该日，跨日或任一消息缺 ts 时返回 None。
        基准取消息自身日期而非整理时刻；返回 None 时调用方不做基准替换。"""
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
        """把相对时间词替换为绝对日期 YYYY-MM-DD。
        date_day 为折叠块的基准日：单日块传该日，跨日块传 None（原样返回，宁可保留模糊表述）。
        词表仅含日精度词；模糊词与「关键原话」类逐字字段不进入本函数。"""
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
        """在同话题内按内容相似度重建双向 links，每条最多保留 LINK_MAX 个最强关联。
        L2 为追加制、下标稳定，只在同一 thread_id 内连边。
        每条目的 bigram 与关键词集合只计算一次，避免 O(n²) 对之间重复求集合。
        打分、阈值与取 top-LINK_MAX 的语义不变；调用点已移至 to_thread（tidy_once），不阻塞事件循环。"""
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
                    if score >= 3:   # 共享 1 个关键词，或内容有 3 个以上 bigram 重合
                        best.setdefault(ia, []).append((score, ib))
                        best.setdefault(ib, []).append((score, ia))
            for idx, cands in best.items():
                cands.sort(key=lambda x: (-x[0], x[1]))   # 分降序、同分按对方下标稳定序
                self.l2_long_term[idx]["links"] = [c[1] for c in cands[:LINK_MAX]]

    # ---------- 守恒断言 ----------
    def assert_consistency(self):
        """三项一致性检查：存在不平返回 [问题描述]，全部通过返回 []。
        只检查不修复、不抛异常（内部异常折进问题清单），由调用方（tidy 收尾/巡检）记录日志与计数。
        检查一：L2 每条都有已知 status（条数等于各 status 之和）。
        检查二：L0 镜像行数进程内只增且不超过真相源。镜像滞后属常态——镜像只收事件与补录，
                真相源 ledger 更长，因此只做方向性守恒，不断言相等。
        检查三：笔记索引中的行号都能定位到正文。"""
        problems = []
        try:   # 检查一：L2 status 守恒
            l2 = self.l2_long_term or []
            _known = {ENTRY_STATUS_ACTIVE, ENTRY_STATUS_PENDING_VERIFY, ENTRY_STATUS_SUPERSEDED,
                      ENTRY_STATUS_COLD}   # 冷层纳入已知状态集，避免检查误报
            bad = sum(1 for e in l2 if not (isinstance(e, dict) and e.get("status") in _known))
            if bad:
                problems.append(f"L2 守恒不平：{bad}/{len(l2)} 条 status 缺失或不在已知集合")
        except Exception as e:
            problems.append(f"L2 守恒检查异常：{e}")
        try:   # 检查二：L0 镜像只增，且不超过数据源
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
        try:   # 检查三：笔记索引条目全部指向存在的正文
            from runtime import notes as _notes_mod   # 延迟导入避免循环依赖（与 integrity 一致）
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
        """统计非空行数（用于守恒断言）；文件不存在或不可读返回 0。"""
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
        """把 build_recall_context 中在 GIL 保护下累加的 ref_count 落盘；tidy 结尾调用一次。"""
        for e in self.l2_long_term:
            AsyncTieredMemory._ensure_entry_fields(e)
        self._save_l2()

    # ---------- verify_pass（单 API 批量验证：冲突 / 被覆盖） ----------
    async def verify_pass(self) -> int:
        """重审循环：优先处理待核条目，对照原文判断，不盲判。
        - active 条目：判定冲突或覆盖 → 降为待核（conflict_streak+1）
        - 待核条目：重审「是否仍然成立」→ 成立则恢复 active 并计一次确认；连续 2 次冲突才静默
        有 derived 锚的条目会把来源段原文传入 prompt。只写 status/salience，不删除行。"""
        tuning.refresh(globals())
        def _parse_date(ds):
            try:
                return datetime.datetime.strptime(str(ds)[:10], "%Y-%m-%d").replace(tzinfo=BJ_TZ)
            except Exception:
                return None

        now_bj = datetime.datetime.now(BJ_TZ)
        async with self._lock:
            batch = []   # [(l2索引, entry, 是否待核)]
            _batch_ids = set()   # 配套去重集合（出过错条目年龄普遍偏大，不去重会被年龄层重复送审）
            # 待核优先：待核队列中的条目优先于例行审核
            for idx, e in enumerate(self.l2_long_term):
                self._ensure_entry_fields(e)
                if e["status"] == ENTRY_STATUS_PENDING_VERIFY:
                    batch.append((idx, e, True))
                    _batch_ids.add(id(e))
                    if len(batch) >= VERIFY_BATCH_SIZE:
                        break
            # error-gated：出过错条目绝对优先——
            # 曾有冲突信号（ever_conflicted：verify 判过 conflict / tidy KEEP_BOTH 冲突登记）
            # 且冷却期满（距上次被裁决 ≥ VERIFY_ERRORGATED_COOLDOWN_DAYS）的 active 条目，
            # 先于再巩固/归档抽样/年龄轮询送审；健康条目仍低频轮询（按年龄检查回退），预算不变。
            # 「守卫拦截关联条目」暂未接入（chatloop 拦截点无法定位到条目）。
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
                    continue   # 冷却期内跳过：上轮刚裁决过，配额优先给其他可疑条目
                batch.append((idx, e, False))
                _eg_ids.add(id(e))
                _batch_ids.add(id(e))
            _recon_ids, _sunk_ids = set(), set()
            # 再巩固：主动回查满 N 次的条目自动送审（只看 sought_count）
            for idx, e in enumerate(self.l2_long_term):
                if len(batch) >= VERIFY_BATCH_SIZE:
                    break
                self._ensure_entry_fields(e)
                if (id(e) not in _batch_ids and e["status"] == ENTRY_STATUS_ACTIVE
                        and int(e.get("sought_count") or 0) >= RECONSOLIDATE_HITS):
                    batch.append((idx, e, False))
                    _recon_ids.add(id(e))
                    _batch_ids.add(id(e))
            # 归档抽样：salience 低且 60 天未被翻看，抽 3 条送重审（为恢复通道提供输入）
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
            # expires 到期降级（纯代码）：带复查日期的约定到期即转待核，不默认续期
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

        # 取 L1 尾部近 100 条（最近的对话事实）传入 verify prompt
        recent_l1 = []
        async with self._lock:
            for m in get_qa_memory()[-100:]:
                recent_l1.append(f"{m.get('role')}: {m.get('content', '')[:120]}")

        items_parts = []
        _handle2idx = {}   # 提示词只发批内句柄 [0][1]…，宿主侧映射回真实下标，批外或负数下标无法进入库内
        for _h, (i, e, wp) in enumerate(batch):
            # 送审类别可见：待核 / 出过错复审 / 再巩固（回查满额）/ 归档抽查 / 使用中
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
        # token 成本计量：verify 每趟的 token 花费同样计入每日统计
        try:
            _usage = resp.get("usage") or {}
            if _usage.get("total_tokens"):
                _ctr("verify_tokens", int(_usage["total_tokens"]))
        except Exception:
            pass
        raw = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        raw = raw.strip()

        updates = {}
        _handle_miss = 0   # 句柄未命中数（批外、负数、非法下标一律丢弃，不落库）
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
            # 闭世界：idx 一律按批内句柄解读，经注册表换为真实下标，
            # 模型报出的批外下标、负数或非法值一概丢弃并计数，不直接当作库内下标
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
                    e["last_verify_date"] = today   # error-gated：被裁决即刷新送审冷却起点
                    if id(e) in _recon_ids:
                        e["sought_count"] = 0   # 已送 verify 核实的条目，回查计数清零（不清零会导致每趟重复送审）
                    v = u["verdict"]
                    if v == "ok":
                        if e["status"] == ENTRY_STATUS_PENDING_VERIFY:
                            e["status"] = ENTRY_STATUS_ACTIVE
                            e["conflict_streak"] = 0
                            e["confirm_count"] += 1      # 恢复即确认
                            e["rescued_count"] += 1      # 恢复次数需对使用方可见
                            e.setdefault("rescue_log", []).append(
                                {"date": today, "reason": u["reason"] or "重审确认仍成立"})
                            # 第二次恢复说明衰减判定反复误判，自动提级为认知型，避免再次降级
                            if e["rescued_count"] >= 2 and self._entry_salience(e) < 0.6:
                                e["salience"] = 0.6
                            rescued += 1
                        # 提级：日常流水中的高价值条目（仅在判 ok 时生效）
                        if u["salience"] is not None and u["salience"] > self._entry_salience(e):
                            e["salience"] = u["salience"]
                    elif v == "conflict":
                        e["ever_conflicted"] = True   # error-gated：出过错标记（只置位不清除，作为永久历史）
                        e["conflict_streak"] = int(e.get("conflict_streak", 0)) + 1
                        if e["conflict_streak"] >= 2:
                            e["status"] = ENTRY_STATUS_SUPERSEDED   # 连续 2 次才静默，防单次误判
                            silenced += 1
                        else:
                            e["status"] = ENTRY_STATUS_PENDING_VERIFY
                            demoted += 1
                        e.setdefault("verify_reason", []).append({"date": today, "reason": u["reason"]})
                    elif v == "superseded":
                        e["ever_conflicted"] = True   # error-gated：同上（superseded 已静默，标记留档）
                        e["status"] = ENTRY_STATUS_SUPERSEDED
                        silenced += 1
                        e.setdefault("verify_reason", []).append({"date": today, "reason": u["reason"]})
                await asyncio.to_thread(self._save_l2)

        log_msg(f"[分层记忆] verify_pass: 送审{len(batch)}条（待核{sum(1 for _,_,wp in batch if wp)}"
                f" 出过错{sum(1 for _,e,_ in batch if id(e) in _eg_ids)}）"
                f" → 恢复{rescued} 静默{silenced} 降待核{demoted}"
                + (f" 句柄未命中{_handle_miss}" if _handle_miss else ""))
        _ctr("verify_rescued", rescued)   # verify 三路产出计数（恢复）
        _ctr("verify_silenced", silenced)  # verify 三路产出计数（静默）
        _ctr("verify_demoted", demoted)   # verify 三路产出计数（降为待核）
        _ctr("verify_handle_miss", _handle_miss)   # 批外下标拦截量（观测模型输出异常的频度）
        _ctr("verify_errorgated", sum(1 for _, e, _ in batch if id(e) in _eg_ids))  # 出过错条目送审量
        return len(updates)

    # ---------- apply_decay（三因子加权 + 类型权重，低于阈值→待核） ----------
    async def apply_decay(self):
        """对所有 active 条目计算衰减分：时间衰减（三因子加权底）× 类型权重。
        低于 DECAY_THRESHOLD 的条目置为 pending_verify（进入待核队列，不删除行）。
        认知型条目（重要性 ≥0.6）跳过时间衰减，只接受 verify 的冲突/覆盖判定。
        已是 pending_verify / superseded 的条目跳过，由 verify 重审循环处理。"""
        tuning.refresh(globals())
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
                # 保护标志：保护条目跳过衰减，也不参与归档。
                # 「别」类条目不全量保护：习惯提醒类（如「别把新称呼叫成口头禅」）照常衰减；
                # 需要保护的是安全线（如「不认识的号问用户的事一律不答」）与一旦违反会造成伤害的告诫。
                # 新条目由 tidy 阶段标记「保护」（prompt 2c）；存量点名项由 batch2_mark_protected.py 一次性标记。
                if e.get("protected"):
                    continue
                # 留存分试算：只写入字段，不参与任何判决——
                # 后续将以此替换 salience 免衰减门做存亡判决（salience 只管排序）。
                # 对所有 active 且非 protected 条目都计算（含 salience≥0.6 的条目）。
                # 权重为初版，需按观测分布校准。
                try:
                    _d2 = _parse_date(e.get("date", ""))
                    _days2 = max(0.0, (now_bj - _d2).total_seconds() / 86400.0) if _d2 else 0.0
                    _tf2 = max(0.1, 1.0 / (1.0 + _days2 / 30.0))               # 下限 0.1（旧值 0.25 会使该项被固定住）
                    _used2 = min(0.5, (e.get("ref_used", 0) or 0) * 0.1)       # 真被使用：每次 +0.1，上限 0.5
                    _touch2 = min(0.3, (e.get("ref_count", 0) or 0) * 0.01)    # 仅被想起：权重较低（旧公式为每次 0.05，上限 0.5）
                    _cc2 = min(0.5, (e.get("confirm_count", 0) or 0) * 0.1)
                    _src2 = 0.5 if str(e.get("type") or "") == "tidy" else 0.8  # 来源粗分（后续由 source_trust 正式实现）
                    e["retention"] = round(min(1.0, 0.45 * _tf2 + 0.25 * _used2 + 0.10 * _touch2
                                               + 0.10 * _cc2 + 0.10 * _src2), 4)
                    _ctr("retention_calc")
                except Exception:
                    pass
                # 认知型（重要性 ≥0.6）免时间衰减：重要性来自内容性质，不来自互动频率。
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

                # 免归档加成只认 ref_used（真被使用）：
                # 每次 +0.1，上限 0.5（与 _used2 试算权重一致）。ref_count（仅被想起）已退出衰减公式——
                # 想起但未使用不再延缓归档，照常衰减；它只保留 _entry_relevance 的排序用途。
                _used3 = e.get("ref_used", 0) or 0
                ref_factor = min(0.5, _used3 * 0.1)

                # confirm_factor：每次确认 +0.1，上限 0.5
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

            # 冷层扫描——四条判据同时满足才标记：
            # 非 protected 且 ref_used==0 且 confirm_count==0 且 age≥L2_COLD_MIN_AGE_DAYS。
            # 只追加：仅把 status 置为 cold 并写入 cold_at 日期，不移动不删除；
            # 恢复通道为召回命中或翻取归档条目（翻回 active 并计数）。冷条目从此不进
            # 召回候选、送审与 active 统计；告警与计数只进 bot.log 与结构化告警。
            _cold_today = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
            _cold_marked = 0
            for e in self.l2_long_term:
                if (isinstance(e, dict) and e.get("status", ENTRY_STATUS_ACTIVE) == ENTRY_STATUS_ACTIVE
                        and not e.get("protected") and not int(e.get("ref_used") or 0)
                        and not int(e.get("confirm_count") or 0)):
                    _age = str(e.get("date") or "")[:10]
                    if not _age:
                        continue   # 无日期无法判断龄期，宁可漏判也不误判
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

            # retention/decay_score 每趟重算，没降级也落盘——
            # 观测序列不再断档（原「只在降级时写」会丢掉本趟的重算结果）
            await asyncio.to_thread(self._save_l2)
            # 留存分分布摘要（观测数据，用于校准阈值与权重；不影响判决）
            try:
                _rets = sorted(float(e.get("retention") or 0) for e in self.l2_long_term
                               if e.get("status") == ENTRY_STATUS_ACTIVE and e.get("retention") is not None)
                if _rets:
                    # 十分位：仅看两个分位数无法观察低尾分布
                    def _rq(q):
                        return _rets[min(len(_rets) - 1, int(q * len(_rets)))]
                    _low = sum(1 for r in _rets if r < 0.15)
                    log_msg(f"[留存分R1] n={len(_rets)} "
                            f"={_rq(.01):.3f} ={_rq(.05):.3f} ={_rq(.10):.3f} "
                            f"={_rq(.25):.3f} ={_rq(.50):.3f} ={_rq(.75):.3f} "
                            f"={_rq(.90):.3f} ={_rq(.99):.3f} "
                            f"<0.15占比={_low / len(_rets):.1%}（试算，不参与判决）")
            except Exception:
                pass
        log_msg(f"[分层记忆] apply_decay: active条目衰减分已更新 → {changed}条降级为pending_verify")
        _ctr("decay_demoted", changed)   # 衰减降级计数（衰减管道的输入流量，结构化告警第 ② 项依据）

    async def tidy_loop(self):
        """进程级后台任务：周期性自主整理。
        连续失败时退避：streak>0 时下次尝试间隔按 900s×2^n 拉长，达 TIDY_FAIL_MAX 停止尝试；
        安全阀与健康检查照常运行。"""
        if not TIERED_MEMORY_ENABLED:
            return
        while True:
            tuning.refresh(globals())
            await asyncio.sleep(MEM_TIDY_INTERVAL)
            try:
                if self._tidy_fail_streak >= TIDY_FAIL_MAX:
                    pass   # 停试退避：不再发起 tidy 调用；原文保留在 qa_memory，机械安全阀回退，结构化告警会提示
                elif self._tidy_fail_streak > 0:
                    backoff = MEM_TIDY_INTERVAL * (2 ** min(self._tidy_fail_streak, 4))
                    if time.time() - self._tidy_last_fail_ts >= backoff and self.est_tokens() > MEM_TOKEN_TRIGGER:
                        await self.tidy_until_target("周期整理")
                elif self.est_tokens() > MEM_TOKEN_TRIGGER:
                    await self.tidy_until_target("周期整理")
                await self.mechanical_safety_valve()   # tidy 失败或停摆时的机械回退（内部自行判断硬上限）
                _memory_health_check()                 # 结构化告警：免衰减占比、pending 为 0、tidy 停摆三类
            except Exception as e:
                log_msg(f"[分层记忆] 周期整理异常: {e}")

    # ---------- 清空记录（!clear 调用：不改动 L0/L2 存量，只追加记录） ----------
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
    # 清洗策略：sanitize_inject 只作用于条目内容（由模型或使用方产出的不可信文本），
    # 不作用于本函数自己拼装的段头/结构换行——前者防伪造指令行，后者是代码写的可信文本。
    # ---------- 召回判定头（默认关闭） ----------
    def _n3g_person_inventory(self):
        """返回人名清单：认人类条目 keywords 中长度 ≥2 的词，最多 200 个。只读，不写盘。"""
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
        """返回 (是否触发, 规则名)。纯只读判定，计数在调用点完成。"""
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
        tuning.refresh(globals())
        parts = []
        # L3核心锚点（全量注入，很小）
        l3 = self.l3_core
        l3_lines = [f"- 身份：{sanitize_inject(l3.get('identity', ''))}",
                    f"- 语气：{sanitize_inject(l3.get('tone', ''))}"]
        l3_lines += [f"- 规则：{sanitize_inject(r)}" for r in l3.get("rules", [])]
        # 常驻预算接入：开关关闭时全量注入（False 分支与原实现一致）；
        # 开启时按 L3_RESIDENT_BUDGET_CHARS 裁出常驻子集（预算满才移出，过期条目优先移出），
        # 被移出的条目汇总成一行目录（只放分类条数，不放摘要句，并附翻读指引）。
        # 条目正文经 _l3_fact_text 读取；推断条目行尾始终带「（机器推断，非原话）」。
        _l3_facts_visible = [f for f in l3.get("facts", []) if _l3_fact_visible(f)]
        if L3_SINK_ENABLED:
            _l3_resident, _l3_sunk = l3_sink_split(_l3_facts_visible, L3_RESIDENT_BUDGET_CHARS)
            l3_lines += [f"- 事实：{sanitize_inject(_l3_fact_text(f))}"
                         + ("（机器推断，非原话）" if _l3_is_inferred(f) else "")
                         for f in _l3_resident]
            if _l3_sunk:
                l3_lines.append(l3_sunk_catalog_line(_l3_sunk))
            parts.append("【核心认知】（你最底层的自我设定，由你整理记忆时自主沉淀，只增不删；"
                         "更早的事实超出常驻预算时不逐条展示，折在末行目录里，可翻回）\n" + "\n".join(l3_lines))
        else:
            l3_lines += [f"- 事实：{sanitize_inject(_l3_fact_text(f))}" for f in _l3_facts_visible]
            if l3_lines:
                parts.append("【核心认知】（你最底层的自我设定，由你整理记忆时自主沉淀，只增不删）\n" + "\n".join(l3_lines))
        # L2长期记忆召回：只选 active 条目；软匹配+重排序，不再只靠关键词精确命中
        selected = []
        # 召回判定头（默认关闭）：开启时未触发则整块跳过 L2 召回（含 recent_judgments 强制注入），
        # 并清空 _last_recall_hits/_last_recall_ids，避免陈旧快照被 record_pair 重复判定；关闭时行为不变。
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
                    # cold 条目参与候选打分：相关即入选，入选即恢复（下方计数）。
                    # 「不常驻」由零命中时的淘汰保证，而非从源头排除。
                    active.append(e)
            if active:
                scored = sorted(
                    ((self._entry_relevance(e, user_query), e) for e in active),
                    key=lambda x: x[0], reverse=True,
                )
                selected = [e for _, e in scored[:top_k]]
                # 公平名额（默认关闭）：久未召回的 active 条目占用名额入选，替换 top_k 尾部低分条目。
                # 只改动初始 top_k 名单，1 跳扩展与 recent_judgments 逻辑不变。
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
                # 冷层恢复通道：cold 条目参与打分（在上方收集处一并纳入），
                # 被任一通道（top_k、公平名额、judgment）选中即翻回 active 并计数。
                # 移出的条目必须能被翻回。cold_at 保留为历史字段。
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
                # 注入侧丢弃计数：top_k 与 1 跳扩展之外被丢弃的条数需可见
                _dropped = len(active) - len({id(e) for e in selected})
                if _dropped > 0:
                    _ctr("inj_l2_dropped", _dropped)
            # ref_count 增量：GIL-safe int 自增（Python int += 在 CPython 下 GIL 保护）
            for e in selected:
                try:
                    e["ref_count"] = e.get("ref_count", 0) + 1
                except Exception:
                    pass
            # 保存本轮命中快照（id 与实词关键词），供 record_pair 使用——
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
            # 更正标注索引：id→条目，以及被某条更正的旧条目清单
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
                    # 编码情境展示：情境是将来按线索回忆的入口，召回时一并给出。
                    # 机器写入的类目型 context（更正裁决/冲突/试过不行）不重复展示。
                    _ctx = str(e.get("context") or "")
                    if (_ctx and not _ctx.startswith("（更正裁决")
                            and not _ctx.startswith("（与 ")
                            and not _ctx.startswith("（试过不行")):
                        line += f"\n  （当时情境：{sanitize_inject(_ctx)}）"
                    # 确认过的感受进召回行。feel 字段只在
                    # verdict_feel 判「认」时写入（使用方原话，不带机器标记）；
                    # feel_ai 草稿保持惰性，永不注入。
                    _feel = str(e.get("feel") or "").strip()
                    if _feel:
                        line += f"\n  （感受：{sanitize_inject(_feel)}）"
                        _ctr("inj_feel_confirmed")
                    # 更正标注一行：此条更正过的旧记录，防止把旧说法又捡回来
                    for _old in _superseded_by.get(str(e.get("id") or ""), []):
                        _trans = str(_old.get("transition") or "")
                        if _trans:
                            # 使用方写的过渡说明（带日期与原话片段）优先于机器标注——
                            # 不覆盖旧值，读时可看出该条经过更正
                            line += f"\n  （过渡批注：{sanitize_inject(_trans)}）"
                        else:
                            _reason = str(_old.get("superseded_reason") or "")
                            line += (f"\n  （曾被记为「{sanitize_inject(str(_old.get('content', ''))[:40])}」"
                                     f"→ 已更正为本条，旧说法作废别再当真"
                                     + (f"；当时为什么错：{sanitize_inject(_reason)}" if _reason else "") + "）")
                        _tomb_cnt += 1
                    # KEEP_BOTH 冲突配对标注：不能并排展示得像两条都成立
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
                _ctr("inj_tombstone", _tomb_cnt)   # 更正标注注入计数
            # 边界控制：机器写入块必须一句话留痕（极简标签，不逐条标注——标签本身也是注入）
            parts.append("【长期记忆·分层库】（机器在你睡眠时替你整理，非你手写；与{{NOTEBOOK_NAME}}矛盾时以{{NOTEBOOK_NAME}}为准；同话题条目已聚合）\n" + "\n".join(lines))
        # L1.5 近期活动线索（滚动层，每次整理刷新，不参与衰减，避免折叠后上下文断裂）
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


tiered_memory = AsyncTieredMemory(AGENT_MEMORY_DIR)  # 导入期副作用：单例设计（工具间存在循环依赖），初始化会创建记忆目录并读盘，幂等

# ---------- 结构化告警 ----------
# 三条告警（tidy_loop 每 900s 跑一次，进日志不弹窗）：
# ① 免衰减条目占比 >70%——衰减管道实质停摆（实测约 95%，上线即应触发）；
# ② pending_verify 持续为 0——衰减管道没有输入（连续 8 次检查 ≈2 小时仍为 0 才告警）；
# ③ tidy 连续失败停摆——写路径归零。
# 同一天的同类告警只发一轮，避免刷屏；计数连续归零 48h 视为异常。
_MEM_HEALTH = {"last_alert_day": "", "pending_zero_streak": 0}


def _memory_health_check():
    tuning.refresh(globals())
    try:
        tm = tiered_memory
        l2 = tm.l2_long_term or []
        active = [e for e in l2 if e.get("status", ENTRY_STATUS_ACTIVE) == ENTRY_STATUS_ACTIVE]
        pending_cnt = sum(1 for e in l2 if e.get("status") == ENTRY_STATUS_PENDING_VERIFY)
        cold_cnt = sum(1 for e in l2 if e.get("status") == ENTRY_STATUS_COLD)
        today = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")
        alerts = []
        # L2 软上限分两档：只告警，不删除不修改。
        # 计数器不进同日去重（每次检查都数），日志文案进同日去重（不刷屏）。
        if len(l2) > L2_SOFT_MAX:
            _ctr("l2_soft_max_exceeded")
            alerts.append(f"L2 总条数 {len(l2)} 超软上限 {L2_SOFT_MAX}"
                          f"（active {len(active)} / cold {cold_cnt}）——只提醒不删，等部署者定夺瘦身口径")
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
        try:   # 守恒断言：不平项并入结构化告警（沿用同日去重）
            _cprobs = tm.assert_consistency()
            if _cprobs:
                alerts.extend(f"守恒断言不平：{_p}" for _p in _cprobs)
                _ctr("consistency_broken", len(_cprobs))
        except Exception as _ce:
            log_msg(f"[结构化告警告警] 守恒断言异常: {_ce}")
        if alerts and _MEM_HEALTH["last_alert_day"] != today:
            _MEM_HEALTH["last_alert_day"] = today
            for a in alerts:
                log_msg(f"[结构化告警告警] {a}")
    except Exception as e:
        log_msg(f"[结构化告警告警] 健康检查异常: {e}")

# ---------- 定期记忆总结（旧对话压缩成长期摘要，降低 token 消耗） ----------
QA_SUMMARY_PROMPT = """你是 {{AGENT_NAME}}。下面是你与用户（主要是你的部署者「{{OWNER_NAME}}」及其他用户）的过往对话记录。

请把它压缩成一段长期记忆摘要，供你以后参考。要求：
1. 只保留真正值得长期记住的关键信息：部署者身份与关系、重要约定与承诺、情感线索、做过的事、未完成的事、用户偏好。
2. 忽略寒暄、重复内容、一次性闲聊。
3. 用第三人称陈述句，简洁，按主题分段（每段一行，以「·」开头）。
4. 以第一人称「我」的视角记录我与部署者的关系与情感。
5. 每行以日期前缀开头，格式「· YYYY-MM-DD 时段｜正文」，时段从「凌晨/上午/中午/下午/晚上/深夜」中选；日期取该段内容对应对话的发生日期（看对话记录的行首时间标注或正文【时间：】前缀），取不到的写「· 日期不详｜正文」。
6. 已有摘要里每行的日期前缀必须原样保留，不得改动或丢弃；确需合并多条时，前缀取所合并条目中较晚的日期。
7. 全文不超过 800 字。

【当前时间】{now}

已有摘要（如非空，请与新内容合并后重写）：
{old}

对话记录：
{hist}
"""

# rolling 模式的压缩提示词：只产出新日行，不对摘要再做摘要。
# 已有近期概要传给模型只为避免重复/支持当天行合并重写，不要求复述。
QA_ROLLING_SUMMARY_PROMPT = """你是 {{AGENT_NAME}}。下面是即将从你的工作记忆中移除的对话记录（较旧部分）。

请把它压缩成「每日概要行」，供你以后参考。要求：
1. 只保留真正值得长期记住的：部署者身份与关系、重要约定与承诺、情感线索、做过的事、未完成的事、用户偏好。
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


# ---------- 摘要内容独立存放（仅改变存储位置，压缩/注入/清空机制不变） ----------
# 摘要正文不再写进 bot_state.json，单独存为 qa_summary.txt；
# 启动时若独立文件不存在，会从旧存档的 qa_summary 字段一次性迁移过来。
QA_SUMMARY_FILE = os.path.join(AGENT_MEMORY_DIR, "qa_summary.txt")


def load_qa_summary_file() -> str:
    """从独立摘要文件读取摘要正文；文件不存在或为空返回空串。"""
    try:
        if os.path.exists(QA_SUMMARY_FILE):
            with open(QA_SUMMARY_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
    except Exception as e:
        print(f"[摘要文件] 读取失败: {e}", flush=True)
    return ""


def save_qa_summary_file():
    """把当前摘要正文写入独立摘要文件（原子替换）；失败不影响主流程。"""
    try:
        tmp = QA_SUMMARY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(get_qa_summary())
        os.replace(tmp, QA_SUMMARY_FILE)
    except Exception as e:
        print(f"[摘要文件] 写入失败: {e}", flush=True)

# ---------- 人格锚：主前言与守则（preface / legacy 双模式） ----------
# 使用方根据自身笔记归纳的第一人称自述（人格层唯一常驻载体）与操作纪律守则（原固定选入规则合并版）。
#   · preface 模式：前言与守则每轮注入；笔记/重要事件的固定选入条目退出每轮注入
#     （pinned 标志保留、召回排序不变；回退 legacy 即恢复注入，无需数据迁移）。
#   · legacy 模式：回退到旧的固定选入注入。
#   · 更新方式：只允许整篇重写（rewrite_preface / rewrite_rules 工具），旧版自动留档；
#     代码不做任何自动改写。前言与笔记内容矛盾时，以笔记为准。
PERSONA_ANCHOR_MODE = "preface"   # "preface"=注入前言 + 人设锚 + 守则；"legacy"=回退到旧的固定选入注入
PREFACE_FILE = os.path.join(AGENT_MEMORY_DIR, "agent_preface.txt")
RULES_FILE = os.path.join(AGENT_MEMORY_DIR, "agent_rules.txt")
PROFILE_FILE = os.path.join(AGENT_MEMORY_DIR, "agent_profile.txt")   # 人设锚：外貌/形态等固定设定（事实层）
PREFACE_ARCHIVE_DIR = os.path.join(AGENT_MEMORY_DIR, "preface_archive")
RULES_ARCHIVE_DIR = os.path.join(AGENT_MEMORY_DIR, "rules_archive")
PROFILE_ARCHIVE_DIR = os.path.join(AGENT_MEMORY_DIR, "profile_archive")
PREFACE_MAX_CHARS = 600          # 前言上限（方案值 500 字，留 100 字缓冲）
RULES_MAX_LINES = 20             # 守则条数上限（一行一条）
RULES_MAX_CHARS = 1500           # 守则总字数上限
PROFILE_MAX_CHARS = 4000         # 人设锚上限（由 1500 上调至 4000：存量已达 1500 上限，现文件约 3065 字）
_persona_anchor_cache = {"key": None, "text": ""}


def _load_persona_anchor() -> str:
    """读取主前言、人设锚与守则的拼接文本；按 mtime 缓存，文件重写后无需重启即生效。缺文件返回空串。"""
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
    """整篇重写人格锚文件（前言/守则共用）：旧版留档后原子写；注入缓存按 mtime 自动失效。"""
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
    """整篇重写主前言（人格锚）。只允许整篇重写，不允许碎片追加。"""
    return _rewrite_anchor_file(PREFACE_FILE, PREFACE_ARCHIVE_DIR, new_text,
                                PREFACE_MAX_CHARS, 0, "前言")


def rewrite_profile(new_text: str) -> str:
    """整篇重写人设锚（外貌/形态/称呼/认图标准等固定设定）。只允许整篇重写，不允许碎片追加。"""
    return _rewrite_anchor_file(PROFILE_FILE, PROFILE_ARCHIVE_DIR, new_text,
                                PROFILE_MAX_CHARS, 0, "人设锚")


def rewrite_rules(new_text: str) -> str:
    """整篇重写守则（操作纪律与约定）。只允许整篇重写，不允许碎片追加。"""
    return _rewrite_anchor_file(RULES_FILE, RULES_ARCHIVE_DIR, new_text,
                                RULES_MAX_CHARS, RULES_MAX_LINES, "守则")


ANCHOR_KINDS = ("preface", "profile", "rules")   # 三类锚的机器名（工具提案与裁决使用）


def validate_anchor(kind: str, text: str) -> tuple:
    """校验一篇锚文本的长度与行数上限（不写盘、不落档），返回 (ok, error)。
    preface ≤ PREFACE_MAX_CHARS 字；profile ≤ PROFILE_MAX_CHARS 字；
    rules ≤ RULES_MAX_CHARS 字且 ≤ RULES_MAX_LINES 行。
    上下文版提案裁决（tool_prompts.decide_anchor_proposal）与 rewrite_* 共用同一套上限。"""
    kind = str(kind or "").strip().lower()
    if kind not in ANCHOR_KINDS:
        return False, "未知锚类型：%s（只支持 %s）" % (kind, "/".join(ANCHOR_KINDS))
    new_text = (text or "").strip()
    if not new_text:
        return False, "锚内容为空，未写入"
    if kind == "preface":
        if len(new_text) > PREFACE_MAX_CHARS:
            return False, "前言 %d 字超过 %d 字上限" % (len(new_text), PREFACE_MAX_CHARS)
    elif kind == "profile":
        if len(new_text) > PROFILE_MAX_CHARS:
            return False, "人设锚 %d 字超过 %d 字上限" % (len(new_text), PROFILE_MAX_CHARS)
    else:
        if len(new_text) > RULES_MAX_CHARS:
            return False, "守则 %d 字超过 %d 字上限" % (len(new_text), RULES_MAX_CHARS)
        n_lines = len([l for l in new_text.splitlines() if l.strip()])
        if n_lines > RULES_MAX_LINES:
            return False, "守则共 %d 行超过 %d 行上限" % (n_lines, RULES_MAX_LINES)
    return True, ""

def recall_memory(query: str) -> str:
    """会话目录召回：按关键词检索更早的对话日行（滚动槽位目录全量 + 迁移进来的旧摘要行）。
    最近 7 天已每轮自动注入，此处检索更早的内容；原始对话留档在 agent_memory/sessions.jsonl。"""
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
    # 命中强度分档：整句子串匹配为强命中；单字查询为弱档（仅字面命中，不作确证）
    _label = _hit_label("strong" if len(query) >= 2 else "weak")
    text = f"【{_label} {len(hits)} 条 · 对话概要】\n" + "\n".join(shown)
    if len(hits) > len(shown):
        text += f"\n（还有 {len(hits) - len(shown)} 条更早的命中未列出）"
    return text


def recall_sunk(query: str, mode: str = "关键词", limit: int = 8) -> str:
    """检索已归档、不再主动注入的记忆并返回给使用方（mode 为检索方式，limit 为条数上限）。"""
    mode = (mode or "").strip()
    query = (query or "").strip()
    limit = _clamp_int(limit, 1, 15, 8)
    l2 = tiered_memory.l2_long_term or []
    now_day = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")

    def _sunk(e) -> bool:
        # 归档判定：salience<0.6（0.4/0.5 的流水随时间归档）或已进待核队列；superseded 不算（那是作废）
        return (float(e.get("salience") or 0) < 0.6
                or e.get("status") == ENTRY_STATUS_PENDING_VERIFY)

    if mode.startswith("时间") or mode.lower() == "time":
        # 时间翻法：按时间区间回查该时段内容（两种翻法都必须支持）
        m = re.match(r"(\d{4}-\d{2})(-\d{2})?", query)
        if not m:
            return ("⚠️时间翻法要给年月：'YYYY-MM' 或 'YYYY-MM-DD'，"
                    "例如 recall_sunk(query='2026-09', mode='时间')。")
        month, day = m.group(1), (m.group(2) or "")
        cands = []
        for e in l2:
            tiered_memory._ensure_entry_fields(e)
            if e.get("status") not in (ENTRY_STATUS_ACTIVE, ENTRY_STATUS_COLD):
                # 冷层条目也可在此翻取：主动翻出即恢复（下方统一计数）
                continue
            if str(e.get("date") or "").startswith(month + day) and _sunk(e):
                cands.append(e)
        cands.sort(key=lambda e: str(e.get("date") or ""))
    else:
        # 关键词翻法（默认）：按词检索条目
        if len(query) < 2:
            return "⚠️给个至少 2 字的词，例如 recall_sunk(query='琥珀', mode='关键词')。"
        scored = []
        for e in l2:
            tiered_memory._ensure_entry_fields(e)
            if e.get("status") not in (ENTRY_STATUS_ACTIVE, ENTRY_STATUS_COLD):
                continue   # 冷层可翻（superseded 照旧排除）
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
        _ctr("inj_sunk_dropped", len(cands) - limit)   # 截断需可观测
        cands = cands[:limit]
    lines = [f"【沉底记忆 · 按{('时间' if (mode.startswith('时间') or mode.lower()=='time') else '关键词')}翻取】"
             f"query={query[:30]}（{len(cands)} 条；这些条已淡出每轮主动注入，原文如下，按日期可再翻）"]
    for e in cands:
        # 翻到冷条目即恢复（cold→active 并计数；cold_at 保留为历史）
        if e.get("status") == ENTRY_STATUS_COLD:
            e["status"] = ENTRY_STATUS_ACTIVE
            _ctr("cold_revived")
            log_msg(f"[冷层] 沉底翻取复活条目 {e.get('id')}（cold→active，已记账）")
        # 双账分离：主动翻出时 sought_count++（ref_count 记录每轮被想起，两者分开统计）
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
            # 再巩固：反复被翻出不意味着应当提权，其中的需求是准确性——
            # 累计满 N 次自动送 verify 对照原文核实；事实本体不动，verify 通过后才提升 salience。
            _ctr("reconsolidate_queued")
            log_msg(f"[再巩固] 条目 {e.get('id')} 主动回查满 {RECONSOLIDATE_HITS} 次，下次 verify_pass 送审")
    return "\n".join(lines)


RECONSOLIDATE_HITS = 3   # 同一条被主动回查满 3 次即自动送 verify 再巩固（「越用越准」不加分）



def revoke_source(batch: str = "", by: str = "用户", note: str = "", confirmed: bool = False) -> str:
    """来源撤销：把条目标记为失效并留痕。
    1) 触发权归部署者：模型调用（confirmed=False）只记录提议不执行，真正作废须经部署者命令通道，
       避免模型自行删除记忆。
    2) 每次撤销写入一行状态。
    3) 撤销清单必须可查（read_revoke_log）。
    只置 status=superseded 与指针，原文不物理改动；每次留痕到 revoke_log.jsonl（type=pending/done）。"""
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
        return "⚠️库里目前没有任何带来源批次的条目（批次机制  起生效）。"
    _now = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M")
    candidates = [e for e in l2
                  if str(e.get("source_event_id") or "") == batch
                  and e.get("status") != ENTRY_STATUS_SUPERSEDED]
    if not confirmed:
        # LLM 调用只记提议、不执行。候选数入账（type=pending），状态行与 read_revoke_log 可见。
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
        return f"作废标记完成 {hit} 条，但落盘失败（{e}）——重试一次 !销账 不会重复扣，请报告部署者。"
    # 记录：type=done，含作废批次、发起方、时间、条数与备注
    try:
        with open(REVOKE_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": _now, "type": "done", "batch": batch, "by": by, "entries": hit,
                                "note": (note or "")[:100]}, ensure_ascii=False) + "\n")
    except Exception as e:
        log_msg(f"[来源撤销-留痕失败] {e}")
    _ctr("revoke_entries", hit)
    log_msg(f"[来源撤销] 批次 {batch} 作废 {hit} 条（by={by}，confirmed=部署者命令）")
    return (f"已把批次 {batch} 的 {hit} 条全部作废（标记 superseded，原文保留不删）。"
            f"留痕：{_now} by={by}。这些条不再注入；下次整理前请确认没有把话记岔。")


def read_revoke_log() -> str:
    """返回撤销清单：type=pending 为待部署者确认的提议，type=done 为已生效。"""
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
    """把 qa_memory 中较旧的部分交给模型压缩并从记忆链移除；返回是否执行了压缩。
    rolling 模式：压缩结果作为「每日概要行」upsert 进滚动槽位；压缩前原文整段追加写入
    sessions.jsonl；更早的概要经 recall_memory 召回。legacy 模式保持原有行为。
    force_all=True 时压缩全部记忆。
    注意：压缩只针对对话记忆，不读取、不清空、不重排 agent_notes.md（模型私人笔记）。"""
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
        # 行首拼上消息时间（北京时间），供压缩时提取日期；无 ts 时由正文自带的【时间：】前缀代替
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
            # 只取「·」开头的日行；模型未按格式输出时退化为收全部非空行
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
    """记忆超过阈值时自动压缩旧记忆；失败不影响正常回复。
    rolling 日行默认由 tidy 顺带产出，此路径仅作回退（QA_LEGACY_ROLLING_ENABLED=True 恢复旧行为）。"""
    if not QA_LEGACY_ROLLING_ENABLED:
        return
    if len(get_qa_memory()) > QA_SUMMARY_TRIGGER:
        summarize_qa_memory()


def clear_qa_summary():
    """清空长期记忆摘要，供 !clear 指令调用。
    rolling 模式下滚动槽位、原文留档与冻结的旧摘要都属于长期记忆本体；!clear 只清对话记录
    （qa_memory 由调用方处理），这三个文件不改动。"""
    if QA_SUMMARY_MODE == "rolling":
        log_msg("[!clear] rolling 模式：qa_rolling.txt / sessions.jsonl / 冻结的 qa_summary.txt 均保留")
        return
    set_qa_summary_value("")
    save_qa_summary_file()
