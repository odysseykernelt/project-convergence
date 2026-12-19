# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""离线消息恢复所需的去重与机器人发言判别。
mark_msg_processed 用内存态有界集合 processed_msg_ids 去重；_is_bot_msg / _bot_last_msg_time 判定历史消息中机器人自身的发言及其最后发言时刻。
touch_msg_time 与 recover_offline_messages 仍留在 coc_pc_napcat.py，它们读写 last_msg_time 等运行期标量并驱动 OneBot 处理管线。"""
from .config import BOT_QQ

# processed_msg_ids: 最近已处理的 message_id 集合，防止重复回放（内存，有界）
processed_msg_ids = set()
PROCESSED_MSG_IDS_MAX = 2000


def mark_msg_processed(message_id) -> bool:
    """记录 message_id 已处理；返回 False 表示此前已处理过，调用方应跳过。"""
    if message_id is None:
        return True
    mid = str(message_id)
    if mid in processed_msg_ids:
        return False
    processed_msg_ids.add(mid)
    # 控制集合大小，避免无限增长
    if len(processed_msg_ids) > PROCESSED_MSG_IDS_MAX:
        # 移除最早加入的一半
        to_remove = list(processed_msg_ids)[:PROCESSED_MSG_IDS_MAX // 2]
        for x in to_remove:
            processed_msg_ids.discard(x)
    return True


def _is_bot_msg(m: dict) -> bool:
    """判断历史消息是否由机器人自己发出（按发送者 ID 与 BOT_QQ 比对）。"""
    snd = m.get("sender") or {}
    uid = snd.get("user_id", m.get("user_id"))
    return str(uid) == str(BOT_QQ)


def _bot_last_msg_time(msgs: list) -> int:
    """返回消息列表中机器人自己最后一条发言的时间戳；没有则返回 0。"""
    t = 0
    for m in msgs:
        if not isinstance(m, dict):
            continue
        if _is_bot_msg(m):
            mt = m.get("time", 0)
            if isinstance(mt, (int, float)) and mt > t:
                t = int(mt)
    return t
