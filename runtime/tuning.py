# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""约束层滑杆的运行时消费面。
约束账 <DATA_ROOT>/constraints.jsonl（ConstraintLayer / ConstraintPort）是策略值的唯一合法来源；本模块只读它，把最后一次 slider 事件折算成运行时参数值。
各 key 的默认值、取值范围与界面文案登记在 KNOBS，前端桥读同一份 KNOBS；tuning.refresh(globals()) 把当前策略值写回同名全局变量，账本缺失或值非法时回退默认值。"""
import math
import os
import threading

from runtime.config import DATA_ROOT, MEMORY_CANDIDATE_MODE
from runtime.paths import PROJECT_ROOT  # noqa: F401  （保留：与其它 runtime 模块同一路径基准）

CONSTRAINTS_PATH = os.path.join(DATA_ROOT, "constraints.jsonl")

# ---------------------------------------------------------------------------
# 约束参数登记表（默认值必须与 runtime/tiered.py 里的同名常量一致，tests/test_tuning.py 校验）
#   type: "int" | "float"
#   group: 面板分组；label/desc 用于界面显示
# ---------------------------------------------------------------------------
KNOBS = {
    "MEM_TOKEN_TRIGGER": {
        "default": 12000, "type": "int", "min": 2000, "max": 100000, "step": 500,
        "group": "tidy",
        "label": "聊到多长开始整理（字）",
        "desc": "对话攒到差不多这么长，就自动把前面的内容总结成要点。数字越小，整理越勤。",
    },
    "MEM_TOKEN_TARGET": {
        "default": 6000, "type": "int", "min": 1000, "max": 60000, "step": 500,
        "group": "tidy",
        "label": "整理后留多长（字）",
        "desc": "整理完让当前对话长度降到这个数以内，一般要比上面那个数小。",
    },
    "MEM_HARD_CAP": {
        "default": 20000, "type": "int", "min": 5000, "max": 200000, "step": 1000,
        "group": "tidy",
        "label": "对话最长能留多长（字）",
        "desc": "超过这个长度就直接删掉最早的内容，不再等总结。",
    },
    "MEM_KEEP_RECENT": {
        "default": 40, "type": "int", "min": 10, "max": 400, "step": 2,
        "group": "tidy",
        "label": "最近几条对话原样保留",
        "desc": "最近这几句不打折、不总结，原样留着。",
    },
    "MEM_FOLD_MAX_CHARS": {
        "default": 60000, "type": "int", "min": 5000, "max": 500000, "step": 5000,
        "group": "tidy",
        "label": "一次整理最多读多少字",
        "desc": "一次送去总结的内容最多读这么多字。",
    },
    "MEM_TIDY_INTERVAL": {
        "default": 900, "type": "int", "min": 60, "max": 86400, "step": 60,
        "group": "tidy",
        "label": "隔多久检查一次要不要整理（秒）",
        "desc": "后台每隔这么多秒看一遍需不需要整理。失败的话会隔更久再试。",
    },
    "MEM_TIDY_MAX_ROUNDS": {
        "default": 8, "type": "int", "min": 1, "max": 50, "step": 1,
        "group": "tidy",
        "label": "一次最多整理几轮",
        "desc": "一次整理最多连续做几轮，防止一直跑个不停。",
    },
    "MEM_TIDY_MAX_ITEMS": {
        "default": 8, "type": "int", "min": 1, "max": 64, "step": 1,
        "group": "tidy",
        "label": "一次最多记几条要点",
        "desc": "每轮整理最多新增几条长期记忆。",
    },
    "L3_RESIDENT_BUDGET_CHARS": {
        "default": 9000, "type": "int", "min": 1000, "max": 60000, "step": 500,
        "group": "recall",
        "label": "核心记忆最多放多少字",
        "desc": "放在最前面、每次都会读到的核心记忆总长度上限。",
    },
    "L3_FACTS_MAX": {
        "default": 220, "type": "int", "min": 10, "max": 5000, "step": 10,
        "group": "recall",
        "label": "核心事实最多几条",
        "desc": "核心记忆里平时常读的事实条数上限（旧模式用）。",
    },
    "L3_FACTS_WARN": {
        "default": 198, "type": "int", "min": 5, "max": 5000, "step": 5,
        "group": "recall",
        "label": "核心事实快满时提醒（条）",
        "desc": "核心事实到这么多条时提醒一次，只是提醒，不会删。",
    },
    "L2_SOFT_MAX": {
        "default": 6000, "type": "int", "min": 100, "max": 100000, "step": 100,
        "group": "recall",
        "label": "长期记忆最多几条",
        "desc": "长期记忆超过这个条数就提醒，不会自动删。",
    },
    "L2_SOFT_WARN": {
        "default": 5400, "type": "int", "min": 100, "max": 100000, "step": 100,
        "group": "recall",
        "label": "长期记忆提醒线（条）",
        "desc": "长期记忆到这么多条时开始提醒。",
    },
    "L2_COLD_MIN_AGE_DAYS": {
        "default": 60, "type": "int", "min": 7, "max": 3650, "step": 1,
        "group": "recall",
        "label": "多久没用到就收进冷层（天）",
        "desc": "超过这么多天没人用、也没被确认过的记忆，先收起来，还能翻到。",
    },
    "VERIFY_BATCH_SIZE": {
        "default": 30, "type": "int", "min": 1, "max": 500, "step": 1,
        "group": "decay",
        "label": "每次复习检查几条",
        "desc": "每次检查旧记忆时，一次最多看几条。",
    },
    "VERIFY_MAX_AGE_DAYS": {
        "default": 7, "type": "int", "min": 1, "max": 365, "step": 1,
        "group": "decay",
        "label": "多久没复习要检查（天）",
        "desc": "记忆超过这么多天没检查过，就拿出来复习一遍。",
    },
    "VERIFY_ERRORGATED_COOLDOWN_DAYS": {
        "default": 7, "type": "int", "min": 0, "max": 365, "step": 1,
        "group": "decay",
        "label": "出错的记忆隔几天再查（天）",
        "desc": "上次检查出过问题的记忆，隔这么多天再检查。",
    },
    "DECAY_THRESHOLD": {
        "default": 0.25, "type": "float", "min": 0.0, "max": 1.0, "step": 0.01,
        "group": "decay",
        "label": "忘到多少分就降级",
        "desc": "记忆分数低于这个数就先打上待确认，不删。",
    },
    "DECAY_FLOOR": {
        "default": 0.25, "type": "float", "min": 0.0, "max": 1.0, "step": 0.01,
        "group": "decay",
        "label": "时间扣分最少扣到多少",
        "desc": "放得再久，时间这一项也不会低于这个分数。",
    },
    "DECAY_TIME_W": {
        "default": 0.4, "type": "float", "min": 0.0, "max": 1.0, "step": 0.01,
        "group": "decay",
        "label": "时间占多少比重",
        "desc": "记忆变旧对分数的影响有多大。",
    },
    "DECAY_REF_W": {
        "default": 0.3, "type": "float", "min": 0.0, "max": 1.0, "step": 0.01,
        "group": "decay",
        "label": "被用到占多少比重",
        "desc": "记忆回答时真被用到的加分影响有多大。",
    },
    "DECAY_CONFIRM_W": {
        "default": 0.3, "type": "float", "min": 0.0, "max": 1.0, "step": 0.01,
        "group": "decay",
        "label": "被确认占多少比重",
        "desc": "记忆被确认正确的加分影响有多大。",
    },
    "MEMORY_CANDIDATE_MODE": {
        "default": int(MEMORY_CANDIDATE_MODE), "type": "int", "min": 0, "max": 1, "step": 1,
        "group": "recall",
        "label": "严格模式：模型整理出的记忆先当候选",
        "desc": "打开后，整理出的记忆即使引文核对通过也先放进候选，等你确认才进默认召回；"
                "关着时通过核对的可直接生效。默认关；环境变量或 .env 里的同名项只提供默认值，"
                "面板/约束账里的值优先。",
    },
}

GROUPS = [
    {"id": "tidy", "label": "把聊天变成记忆"},
    {"id": "recall", "label": "能记住多少、放在哪"},
    {"id": "decay", "label": "用久了会忘"},
]

_lock = threading.Lock()
_cache = {"stamp": None, "snap": {}}


def _snapshot():
    """读约束记录里的滑杆快照，按 (mtime_ns, size) 缓存；记录文件不存在或损坏时返回空表。"""
    path = CONSTRAINTS_PATH
    try:
        st = os.stat(path)
    except OSError:
        with _lock:
            _cache["stamp"] = None
            _cache["snap"] = {}
        return {}
    stamp = (st.st_mtime_ns, st.st_size)
    with _lock:
        if _cache["stamp"] == stamp:
            return dict(_cache["snap"])
        try:
            from core.constraints import ConstraintLayer
            snap = ConstraintLayer(path).policy_snapshot()
        except Exception:
            snap = {}
        _cache["stamp"] = stamp
        _cache["snap"] = snap
        return dict(snap)


def _coerce(meta, raw):
    """把记录里的值转换为该 key 的类型；类型不符、非有限数或越界时返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    if num < meta["min"] or num > meta["max"]:
        return None
    if meta["type"] == "int":
        if num != int(num):
            return None
        return int(num)
    return num


def get(key):
    """返回当前生效值：约束账中最后一次 slider 的值（合法时），否则为默认值。key 未登记时抛 KeyError。"""
    meta = KNOBS.get(key)
    if meta is None:
        raise KeyError(key)
    entry = _snapshot().get(key) or {}
    val = _coerce(meta, entry.get("value"))
    return meta["default"] if val is None else val


def get_int(key):
    return int(get(key))


def get_float(key):
    return float(get(key))


def refresh(namespace=None):
    """把全部 key 的当前生效值写回 namespace（通常是 tiered 模块的 globals()），并返回该字典。"""
    out = {key: get(key) for key in KNOBS}
    if namespace is not None:
        namespace.update(out)
    return out


def current():
    """返回全部 key 的当前生效值 {key: value}（含默认值），供诊断与桥接使用。"""
    return {key: get(key) for key in KNOBS}


def source(key):
    """返回该 key 生效值的来源，'ledger' 或 'default'，供诊断使用。"""
    meta = KNOBS.get(key)
    if meta is None:
        raise KeyError(key)
    entry = _snapshot().get(key) or {}
    val = _coerce(meta, entry.get("value"))
    return "ledger" if val is not None else "default"
