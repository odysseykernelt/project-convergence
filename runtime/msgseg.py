# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""消息段与聊天记录（合并转发）处理。
_forward_nodes / _format_forward_nodes 解析聊天记录节点，strip_forward_cq 清理聊天记录与 JSON 类 CQ 码。
resolve_forward_text 仍留在 coc_pc_napcat.py，它依赖 call_api 的主文件全局状态。"""
import datetime
import re

from .config import BJ_TZ


def _seg_to_text(seg):
    """把单个消息段转为可读文本。"""
    t = seg.get("type")
    d = seg.get("data", {})
    if t == "text":
        return d.get("text", "")
    if t == "at":
        return f"@{d.get('qq', '')}"
    if t == "image":
        return "[图片]"
    if t == "face":
        return "[表情]"
    if t == "record":
        return "[语音]"
    if t == "video":
        return "[视频]"
    if t == "file":
        return f"[文件:{d.get('name', '')}]"
    if t == "forward":
        return "[聊天记录]"
    return ""


def _parse_node_message(node):
    """解析聊天记录中一个节点的正文内容；字符串正文会剥掉 CQ 码。"""
    content = node.get("message") or node.get("content") or []
    if isinstance(content, list):
        return "".join(_seg_to_text(seg) for seg in content).strip()
    if isinstance(content, str):
        return re.sub(r"\[CQ:[^\]]*\]", "", content).strip()
    return ""


def format_msg_time(ts):
    """把秒级时间戳转为北京时间字符串；非法或非正数返回值返回空串。"""
    try:
        ts = int(ts)
        if ts <= 0:
            return ""
        return datetime.datetime.fromtimestamp(ts, BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _forward_nodes(resp):
    """从 get_forward_msg 响应中取出节点列表；状态异常时返回空列表。"""
    if not resp or resp.get("status") not in ("ok", None):
        return []
    data = resp.get("data") or {}
    nodes = data.get("messages") or data.get("message") or []
    if isinstance(nodes, dict):
        nodes = [nodes]
    return nodes if isinstance(nodes, list) else []


def _format_forward_nodes(nodes):
    """把聊天记录节点列表格式化为「[时间] 昵称：内容」形式的多行文本，返回行列表。"""
    lines = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        # 兼容两种节点结构：{user_id,nickname,time,message} 或 {type:"node",data:{...}}
        inner = node["data"] if (node.get("type") == "node" and isinstance(node.get("data"), dict)) else node
        sender = inner.get("sender") or node.get("sender") or {}
        name = (sender.get("card") or sender.get("nickname")
                or inner.get("nickname") or node.get("nickname")
                or str(inner.get("user_id", "")) or "?")
        ts = (inner.get("time") or node.get("time") or inner.get("timestamp")
              or node.get("timestamp") or sender.get("time") or 0)
        try:
            if int(ts) > 1_000_000_000_000:  # 毫秒转秒
                ts = int(ts) // 1000
        except Exception:
            pass
        tstr = format_msg_time(ts)
        prefix = f"[{tstr}] " if tstr else ""
        text = _parse_node_message(inner)
        if text:
            lines.append(f"{prefix}{name}：{text}")
    return lines


def strip_forward_cq(text: str) -> str:
    """去掉文本中的聊天记录与 JSON 类 CQ 码，只保留纯文字。"""
    text = re.sub(r"\[CQ:forward,[^\]]*\]", "", text)
    text = re.sub(r"\[CQ:json,[^\]]*\]", "", text)
    return text.strip()
