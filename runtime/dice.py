# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""COC7 骰子检定纯函数，只依赖标准库 random。

跑团的其余部分（pc 档案、技能限制、疯狂暗示、pending_roll、
register_check_result）仍留在 coc_pc_napcat.py。
"""
import random


def roll_d100():
    """投掷一个 d100，返回 1~100 的整数。"""
    return random.randint(1, 100)


def judge_roll(roll_value, skill_value, difficulty="普通"):
    """COC7 检定结果判定，返回中文结果名。

    difficulty：普通 / 困难 / 极难，成功阈值分别为技能值、技能值//2、技能值//5。
    大成功为 1-5；大失败统一按 96-100 处理（不区分技能值高低），且优先于阈值判定。
    """
    if difficulty == "困难":
        threshold = skill_value // 2
    elif difficulty == "极难":
        threshold = skill_value // 5
    else:
        threshold = skill_value

    # 大成功/大失败优先判定
    if roll_value <= 5:
        return "大成功"
    if roll_value >= 96:
        return "大失败"
    if roll_value <= threshold:
        if difficulty == "普通":
            return "普通成功"
        return f"{difficulty}成功"
    return "失败"


def format_roll_result(name, skill_name, roll_value, skill_value, difficulty, result):
    """把检定参数与结果排版成多行文本。"""
    emoji = {"大成功": "🎯", "普通成功": "✅", "困难成功": "🔵", "极难成功": "🟣",
             "失败": "❌", "大失败": "💀"}
    icon = emoji.get(result, "🎲")
    return (
        f"🎲 {name} 的 {skill_name}检定（{difficulty}）\n"
        f"━━━━━━━━━━━━━━\n"
        f"  D100 = {roll_value}\n"
        f"  技能值 = {skill_value}｜阈值 = {skill_value if difficulty=='普通' else (skill_value//2 if difficulty=='困难' else skill_value//5)}\n"
        f"  {icon} 结果：{result}\n"
        f"━━━━━━━━━━━━━━"
    )
