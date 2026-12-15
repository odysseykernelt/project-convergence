# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.dice —— COC7 骰子检定纯函数（S11 拆分自 coc_pc_napcat.py，2026-11-21）。

逻辑零改动，仅物理搬移。零依赖（仅标准库 random）。

S11 为半拆：跑团其余部分（pc 档案 / skill 限制 / 疯狂暗示 / pending_roll /
register_check_result）留守 coc_pc_napcat.py——pc 130 处引用中 103 处在留守区、
状态群被 load_state 整昵称绑定，机械搬运需 100+ 处正文改动，且该区属
S12（tiered 迁移）/S14（工具循环）的重写范围，届时一并处理。
"""
import random


def roll_d100():
    """投掷一个 d100"""
    return random.randint(1, 100)


def judge_roll(roll_value, skill_value, difficulty="普通"):
    """COC7 检定结果判定
    难度: 普通/困难/极难
    成功阈值: 普通=技能值, 困难=技能值/2, 极难=技能值/5
    大成功: 1-5
    大失败: 96-100 (技能<50时) 或 100 (技能≥50时)，简化为96-100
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
    """格式化骰子结果"""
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
