# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.offline —— 离线消息恢复的去重与机器人判别（S6a 批，自 coc_pc_napcat.py 机械搬移）。

- mark_msg_processed：message_id 去重（processed_msg_ids 有界集合，内存态、不落盘）
- _is_bot_msg / _bot_last_msg_time：历史消息里机器人自己发言的判别与最后发言时刻

留守 coc_pc_napcat.py 的相关函数（及原因）：
- touch_msg_time：写 last_msg_time/last_msg_save_ts（int 标量，coc 的
  save_state/load_state 直接读写同一命名空间，from-import 会拿到陈旧绑定）；
- recover_offline_messages：调 handle_message（OneBot 处理管线）+ call_api +
  save_state，且推进 last_msg_time 游标。

coc_pc_napcat.py 经
`from runtime.offline import mark_msg_processed, _is_bot_msg, _bot_last_msg_time`
回接。纯机械搬移，逻辑零改动（拆分批红线）。
"""
from .config import BOT_QQ          # BOT_QQ

# processed_msg_ids: 最近已处理的 message_id 集合，防止重复回放（内存，有界）
processed_msg_ids = set()
PROCESSED_MSG_IDS_MAX = 2000


def mark_msg_processed(message_id) -> bool:
    """记录 message_id 已处理，返回 False 表示已处理过（应跳过）"""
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
    """判断历史消息是否为机器人自己发出的"""
    snd = m.get("sender") or {}
    uid = snd.get("user_id", m.get("user_id"))
    return str(uid) == str(BOT_QQ)


def _bot_last_msg_time(msgs: list) -> int:
    """返回消息列表中机器人自己最后一条发言的时间戳（0=没有）"""
    t = 0
    for m in msgs:
        if not isinstance(m, dict):
            continue
        if _is_bot_msg(m):
            mt = m.get("time", 0)
            if isinstance(mt, (int, float)) and mt > t:
                t = int(mt)
    return t
