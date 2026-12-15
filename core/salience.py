# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""salience 常量规则。见 spec/04-salience.md

M0 明确不引入打分模型：常量规则可解释、可复现、可调整。
权重表可在实例配置里覆盖（spec/04 §6：必须记录在配置里，不得散在逻辑分支里）。
"""

# 认知型标签。注意作用域：教训/纠正 对任何 kind 生效（spec/04 §2.1 第 7 行）；
# 判断/约定 只对 kind=note 生效（§2.1 第 2 行）。
COGNITIVE_TAGS_ANY_KIND = {"教训", "纠正"}
COGNITIVE_TAGS_NOTE_ONLY = {"判断", "约定"}

# 缺省权重表（spec/04 §2.1 赋值表）。实例配置可整体或部分覆盖。
SALIENCE_WEIGHTS = {
    "cognitive": 0.8,     # 认知型 / 失败-纠正类
    "note": 0.6,          # kind=note 常规
    "referenced": 0.5,    # kind=message 且被后续记录 refs 引用
    "chat": 0.2,          # kind=message 普通对话（缺省）
    "process": 0.1,       # tool_result / event / state_change 等过程性
}
EXPLICIT_MARK = 1.0     # 主动标记为重要：最高优先，不可被规则覆盖

# 回流门槛
REFLOW_MUST = 0.6      # >= 必须回流到人格实例
REFLOW_MAY = 0.4       # 0.4~0.6 由宿主决定（缺省不回流）

# L1 取舍阈值
L1_KEEP_ALWAYS = 0.8   # 无条件保留
L1_FILL_FLOOR = 0.4    # 预算填充下限


def compute_salience(kind: str, tags=None, explicit=None,
                     referenced: bool = False, weights: dict = None) -> float:
    """按 spec/04 §2.1 的优先级返回 0.0~1.0。

    覆盖顺序（命中即停）：
      主动标记 (1.0) > 纠正/教训 (0.8) > note 常量 > 被引用 (0.5) > 默认 (0.2) > 过程性 (0.1)

    - referenced=True 表示这条 message 被后续记录 refs 引用（§2.1 第 4 行）
    - weights 覆盖缺省权重表（实例配置口径）；只影响 0.8/0.6/0.5/0.2/0.1 五档，
      主动标记恒为 1.0
    - explicit 是宿主已定值直通（含 0~1 任意值，钳到 [0,1]）；「主动标记重要」
      按约定传 explicit=1.0
    """
    if explicit is not None:
        return _clamp(float(explicit))

    w = dict(SALIENCE_WEIGHTS)
    if weights:
        w.update({k: float(v) for k, v in weights.items() if k in w})

    tags = set(tags or ())

    # 失败/冲突/纠正类：任何 kind 都 0.8（§2.1 第 7 行）
    if tags & COGNITIVE_TAGS_ANY_KIND:
        return w["cognitive"]

    if kind == "note":
        if tags & COGNITIVE_TAGS_NOTE_ONLY:
            return w["cognitive"]   # 认知型 note（§2.1 第 2 行）
        return w["note"]

    if kind == "message":
        if referenced:
            return w["referenced"]
        return w["chat"]

    # tool_result / event / state_change 等过程性内容
    return w["process"]


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, v))


def should_reflow(salience: float) -> bool:
    """任务实例的事件能否回流到人格实例（门槛判定）。"""
    return salience >= REFLOW_MUST


def reflow_required(record: dict) -> bool:
    """按 salience 判断这条任务实例记录是否**必须**回流。"""
    return should_reflow(float(record.get("salience") or 0.0))


def reflow_to_persona(record: dict, persona_log) -> dict:
    """把一条任务实例记录回流写入人格 L0（spec/04 §3：≥REFLOW_MUST 必须回流）。

    - actor = 原 actor；refs 带来源 ID（来源身份跨实例保留）
    - kind 用 note（人格侧的回流记录本质是「值得记住的事」）
    - 来源实例与原 kind 记进 meta，不丢溯源
    调用方先用 reflow_required / should_reflow 过门槛；本函数不做门槛判断。
    """
    return persona_log.append(
        "note",
        record.get("content") or "",
        actor=record.get("actor") or "system",
        refs=[record.get("id")] if record.get("id") else None,
        meta={"reflow_from_instance": record.get("instance"),
              "reflow_from_kind": record.get("kind"),
              "reflow_salience": record.get("salience")},
    )


def reflow_if_required(record: dict, persona_log):
    """门槛 + 回落一步做完：必须回流则写入并返回新记录，否则返回 None。"""
    if reflow_required(record):
        return reflow_to_persona(record, persona_log)
    return None


def l1_keep_always(salience: float) -> bool:
    return salience >= L1_KEEP_ALWAYS


def l1_fill_eligible(salience: float) -> bool:
    return salience >= L1_FILL_FLOOR
