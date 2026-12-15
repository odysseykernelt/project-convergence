# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""初始化数据目录：为代码读写的每个数据文件建好占位（目录 / md / txt / json / jsonl）。

用法：
    python init_data.py                  建到 ./data（已设置环境变量 AGENT_DATA_DIR 时建到那里）
    python init_data.py <目录>            建到指定目录

规则：只补缺，不覆盖、不改写任何已有文件，可重复运行。
建好之后启动时让 AGENT_DATA_DIR 指向该目录；不设则运行时仍用代码目录（等于把这里的占位物放到代码目录）。

JSON 占位的内容就是各加载器在“文件缺失”时使用的缺省结构；JSONL、运行日志和三份锚文件必须是
空文件（git 不跟踪空文件，所以由本脚本在部署时创建，而不是放进仓库）。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from runtime import persona  # noqa: E402  只为取人格缺省值（L3 核心认知的身份/口吻/守则）

DIRS = (
    "agent_memory",
    "agent_memory/anchor_evolution",
    "agent_memory/preface_archive",   # 自我前言的历次旧版
    "agent_memory/rules_archive",      # 守则的历次旧版
    "agent_memory/profile_archive",    # 人设锚的历次旧版
    "agent_space",
    "agent_space/arts",
    "agent_space/tmp",
    "logs",
    "tts_cache",
    "personas",
    "personas/default",                # 缺省人格：字段与中性缺省值写全，部署者或前端按需修改
)

JSON = {
    "personas/default/persona.json": persona.default_config(),
    "agent_memory/L2_long_term.json": [],
    "agent_memory/L3_core.json": {
        "identity": persona.PERSONA["agent_name"],
        "tone": persona.PERSONA["core_tone"],
        "rules": list(persona.PERSONA["core_rules"]),
        "facts": [],
    },
    "agent_memory/activity_trace.json": {"summary": "", "key_quotes": [], "open_items": [], "updated": 0.0},
    "agent_memory/changelog_seen.json": {"seen_version": ""},
    "agent_memory/integrity.json": {},
    "agent_memory/last_shutdown.json": {},
    "agent_memory/game_checkpoint_catalog.json": {},
    "agent_memory/anchor_evolution/state.json": {
        "files": {}, "last_reminder_ts": None, "last_viewed_ts": None,
    },
    "agent_notes.index.json": {"version": 2, "header_end_line": 0, "entries": []},
    "checkpoint_index.json": {},
    "bot_state.json": {},
    "agent_space/door.json": {"open": False, "since": 0.0, "by": "", "reason": "默认关闭"},
    "agent_space/heartbeat.json": {"date": "", "spoken": 0, "last_spoke_ts": 0.0, "capsule_day_spoken": ""},
    "agent_space/capsule_card.json": {},
    "agent_space/arts/index.json": [],
}

TEXT = {
    # 更新日志：由整理流程按版本追加（机器写的账本）
    "agent_memory/changelog.md": "# 更新日志\n",
    # 私人笔记：两个部分靠「## 第二部分」标记行分界，写入依赖这个结构，不能是空文件
    "agent_notes.md": "# 私人笔记\n\n## 第一部分\n\n## 第二部分\n",
}

EMPTY = (
    "agent_memory/L0_ledger.jsonl",
    "agent_memory/L0_events.jsonl",
    "agent_memory/sessions.jsonl",
    "agent_memory/revoke_log.jsonl",
    "agent_memory/game_ledger.jsonl",
    "agent_memory/qa_rolling.txt",
    "agent_space/window.jsonl",
    "agent_space/paper.jsonl",
    "search_history.jsonl",
    "source_ledger.jsonl",
    "game_memory.txt",
    "dream1.txt",
    # 三份锚文件每轮全文注入提示词，内容留给 Agent 自己重写，必须从空文件开始
    "agent_memory/agent_preface.txt",
    "agent_memory/agent_profile.txt",
    "agent_memory/agent_rules.txt",
)


def init(root: str) -> int:
    made = 0
    for d in DIRS:
        p = os.path.join(root, *d.split("/"))
        if not os.path.isdir(p):
            os.makedirs(p, exist_ok=True)
            made += 1
    items = [(k, json.dumps(v, ensure_ascii=False, indent=2) + "\n") for k, v in JSON.items()]
    items += [(k, v) for k, v in TEXT.items()]
    items += [(k, "") for k in EMPTY]
    for rel, content in items:
        p = os.path.join(root, *rel.split("/"))
        if os.path.exists(p):
            continue
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        made += 1
    return made


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else (
        (os.environ.get("AGENT_DATA_DIR") or "").strip() or os.path.join(HERE, "data"))
    target = os.path.abspath(target)
    n = init(target)
    print("数据目录：%s\n本次新建 %d 项（已存在的不动）" % (target, n))
