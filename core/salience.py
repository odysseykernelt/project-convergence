# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""salience 常量规则。见 spec/04-salience.md

M0 明确不引入打分模型：常量规则可解释、可复现、可调整。
"""

# 认知型标签：出现即视为高价值
COGNITIVE_TAGS = {"判断", "教训", "约定", "纠正"}

# 回流门槛
REFLOW_MUST = 0.6      # >= 必须回流到人格实例
REFLOW_MAY = 0.4       # 0.4~0.6 由宿主决定（缺省不回流）

# L1 取舍阈值
L1_KEEP_ALWAYS = 0.8   # 无条件保留
L1_FILL_FLOOR = 0.4    # 预算填充下限


def compute_salience(kind: str, tags=None, explicit=None) -> float:
    """按 spec §2.1 的优先级返回 0.0~1.0。

    覆盖顺序：
      主动标记 1.0 > 教训/纠正 0.8 > note 常量 > 被引用 0.5 > 默认 0.2 > 过程性 0.1
    """
    if explicit is not None:
        return _clamp(float(explicit))

    tags = set(tags or ())

    # 认知型或纠正类：0.8
    if tags & COGNITIVE_TAGS:
        return 0.8

    if kind == "note":
        return 0.6

    if kind == "message":
        return 0.2

    # tool_result / event / state_change 等过程性内容
    return 0.1


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, v))


def should_reflow(salience: float) -> bool:
    """任务实例的事件能否回流到人格实例。"""
    return salience >= REFLOW_MUST


def l1_keep_always(salience: float) -> bool:
    return salience >= L1_KEEP_ALWAYS


def l1_fill_eligible(salience: float) -> bool:
    return salience >= L1_FILL_FLOOR
