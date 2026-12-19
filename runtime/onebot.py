# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""OneBot11 API 的请求-响应机制、发送重试、补发队列与 NapCat 自愈。
call_api 通过 echo 关联请求与响应（pending_api 仅本模块私有，由 resolve_api_response 供 handler 唤醒等待中的 future）；超过 200 字按标点分段，失败进入补发队列由 pending_send_loop 重发。
状态访问统一经 runtime.state（get_ws / get_pending_sends / request_save_state）；send_reply_with_tts、handler / ws_server 仍留在 coc_pc_napcat.py。"""
import asyncio
import json
import random
import re
import time
import os
import subprocess

from runtime.logging_sec import log_msg
from runtime.config import BOT_QQ, NAPCAT_DIR
from runtime.persona import render_obj
from runtime.state import get_ws, get_pending_sends, request_save_state


# ---------- OneBot API 请求-响应机制 ----------
# 部分 API（如 get_forward_msg）需要返回值，通过 echo 关联请求与响应
pending_api = {}
_api_echo_seq = 0

async def call_api(ws, action: str, params: dict, timeout: float = 15.0):
    """发送需要返回值的 OneBot API 请求并等待响应；超时或异常返回 None。"""
    global _api_echo_seq
    _api_echo_seq += 1
    echo = f"api_{_api_echo_seq}"
    fut = asyncio.get_running_loop().create_future()
    pending_api[echo] = fut
    try:
        await ws.send(json.dumps({"action": action, "params": params, "echo": echo}))
        return await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        print(f"[API超时] {action} echo={echo}", flush=True)
        return None
    except Exception as e:
        print(f"[API异常] {action}: {e}", flush=True)
        return None
    finally:
        pending_api.pop(echo, None)


def resolve_api_response(event) -> bool:
    """handler 收到带 echo 的事件时唤醒等待中的 call_api future。

    返回 True 表示该事件已被消费（属于某个未完成的 API 请求）。
    """
    echo = event.get("echo")
    if echo and echo in pending_api:
        fut = pending_api.get(echo)
        if fut and not fut.done():
            fut.set_result(event)
        return True
    return False


def _forward_items_from_card(card):
    """从 QQ 卡片 JSON 中提取 (id, 预览文本) 列表；入参不是 dict 时返回空列表。"""
    items = []
    if not isinstance(card, dict):
        return items
    meta = card.get("meta", {}) or {}
    detail = meta.get("detail", {}) or {}
    preview = ""
    news = detail.get("news") or meta.get("news") or []
    if isinstance(news, list):
        preview = "\n".join(str(n.get("text", "")) for n in news if isinstance(n, dict))
    if not preview:
        preview = detail.get("summary") or meta.get("summary") or card.get("prompt", "")
    for src in (detail, meta):
        if not isinstance(src, dict):
            continue
        for key in ("resid", "id", "fileId"):
            if src.get(key):
                items.append((str(src[key]), preview))
    return items


def extract_forward_ids(event):
    """提取聊天记录（合并转发）候选。

    返回 [{'id': 转发ID, 'preview': 卡片预览, 'content': 消息段自带节点列表或 None}, ...]，
    同一 id 只保留一条并合并非空字段。NapCat 收 forward 段时 data.content 常自带完整
    节点，优先使用它，可避开 get_forward_msg 对部分记录返回空的问题。
    """
    from urllib.parse import unquote
    items = []

    def add(fid, preview="", content=None):
        if content is not None and not isinstance(content, list):
            content = None
        if fid or content:
            items.append({"id": str(fid) if fid else "", "preview": preview or "", "content": content})

    msg = event.get("message", [])
    if isinstance(msg, list):
        for seg in msg:
            t = seg.get("type")
            d = seg.get("data", {}) or {}
            if t in ("forward", "node"):
                fid = d.get("id") or d.get("resid")
                content = d.get("content")
                clen = len(content) if isinstance(content, list) else 0
                log_msg(f"[forward段] type={t} keys={list(d.keys())} 自带content={clen}")
                add(fid, "", content)
            elif t == "json":
                # NapCat 可能以 json 段下发聊天记录卡片
                raw_json = d.get("data") or d.get("json") or ""
                try:
                    card = json.loads(unquote(raw_json)) if isinstance(raw_json, str) else raw_json
                    for cid, cprev in _forward_items_from_card(card):
                        add(cid, cprev)
                except Exception:
                    pass
    raw = event.get("raw_message", "")
    # CQ码形式的合并转发
    for m in re.finditer(r"\[CQ:forward,id=([^,\]]+)", raw):
        add(m.group(1))
    # CQ码形式的 json 卡片
    for m in re.finditer(r"\[CQ:json,data=([^\]]+)\]", raw):
        try:
            card = json.loads(unquote(m.group(1)))
            for cid, cprev in _forward_items_from_card(card):
                add(cid, cprev)
        except Exception:
            pass
    # 去重（按 id 合并，保留非空预览/content）
    out = []
    by_id = {}
    for it in items:
        if it["id"] and it["id"] in by_id:
            ex = by_id[it["id"]]
            if it["preview"] and not ex["preview"]:
                ex["preview"] = it["preview"]
            if it["content"] and not ex["content"]:
                ex["content"] = it["content"]
            continue
        if it["id"]:
            by_id[it["id"]] = it
        out.append(it)
    return out


# ---------- 发送失败补发队列（内核卡顿时延迟重发，避免消息丢失） ----------
# pending_sends 队列本体迁 runtime/state.py（load_state 会整昵称绑定，from-import 会分叉）
PENDING_SEND_MAX_TRIES = 4                      # 单条补发上限
PENDING_SEND_BACKOFF = [30, 90, 180]            # 每次失败后的等待秒数（递增）
PENDING_SEND_LOOP_INTERVAL = 15                 # 补发轮询间隔

# ---------- NapCat 自愈（连续内核卡顿类发送失败时重启 QQ/NapCat） ----------
_send_fail_streak = 0                           # 连续“内核卡顿类”发送失败计数
_last_napcat_restart = 0                        # 上次重启 NapCat 的时间戳
NAPCAT_RESTART_THRESHOLD = 3                    # 连续失败达到该值触发重启
NAPCAT_RESTART_COOLDOWN = 900                   # 重启冷却（秒），避免反复重启
NAPCAT_ACCOUNT = str(BOT_QQ) if BOT_QQ else ""  # 机器人 QQ 号（launcher.bat 参数；取 config.BOT_QQ = .env 的 AGENT_BOT_QQ）


def _enqueue_pending_send(action: str, params: dict, desc: str = ""):
    """把发送失败的请求写入持久化补发队列（上限 100 条），由 pending_send_loop 重发。"""
    try:
        pending_sends = get_pending_sends()
        pending_sends.append({
            "action": action,
            "params": params,
            "desc": (desc or str(params.get("message", "")) or action)[:120],
            "tries": 0,
            "next_ts": int(time.time()) + PENDING_SEND_BACKOFF[0],
        })
        if len(pending_sends) > 100:            # 只保留最近 100 条，防止无限膨胀
            del pending_sends[:-100]
        request_save_state()
    except Exception as e:
        log_msg(f"[补发队列] 入队失败: {e}")


def _is_kernel_stall(reason: str) -> bool:
    """判断失败是否属于 NapCat 内核卡顿：只认 sendMsg 超时与 retcode=1200。

    连接、DNS、代理、连接重置等 HTTP/网络类失败不计为内核卡顿。
    """
    r = (reason or "").lower()
    if not r:
        return False
    net_markers = ("connection", "network", "http", "eof", "socket", "dns", "proxy",
                   "timed out", "unreachable", "reset", "refused", "broken pipe")
    if any(m in r for m in net_markers):
        return False
    return ("timeout" in r) or ("1200" in r)


def _ws_alive(ws) -> bool:
    """判断协议端连接是否可用：None、已关闭或状态非 OPEN 一律视为不可用。"""
    if ws is None:
        return False
    try:
        if getattr(ws, "closed", False):
            return False
        state = getattr(ws, "state", None)
        if state is not None and str(getattr(state, "name", state)) != "OPEN":
            return False
    except Exception:
        pass
    return True


async def _restart_napcat():
    """重启 QQ 与 NapCat 进程；处于冷却期时跳过，避免反复重启。"""
    global _last_napcat_restart, _send_fail_streak
    now = int(time.time())
    if now - _last_napcat_restart < NAPCAT_RESTART_COOLDOWN:
        log_msg("[NapCat自愈] 处于冷却期，跳过重启")
        return
    _last_napcat_restart = now
    _send_fail_streak = 0
    log_msg("[NapCat自愈] 连续发送失败，判定内核卡顿，重启 QQ/NapCat（可能弹出UAC，请确认）")
    try:
        subprocess.run(["taskkill", "/F", "/IM", "QQ.exe"], capture_output=True)
        subprocess.run(["taskkill", "/F", "/IM", "NapCatWinBootMain.exe"], capture_output=True)
        await asyncio.sleep(4)
        bat = os.path.join(NAPCAT_DIR, "launcher.bat")
        subprocess.Popen(["cmd", "/c", bat, NAPCAT_ACCOUNT], cwd=NAPCAT_DIR,
                         creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
        log_msg("[NapCat自愈] 已重新拉起 NapCat")
    except Exception as e:
        log_msg(f"[NapCat自愈] 重启失败: {e}")


async def pending_send_loop():
    """进程级后台任务：按间隔轮询补发队列，连接可用时重发失败消息，超过最大次数则放弃。"""
    while True:
        await asyncio.sleep(PENDING_SEND_LOOP_INTERVAL)
        pending_sends = get_pending_sends()
        if not pending_sends:
            continue
        ws = get_ws()
        if not _ws_alive(ws):
            continue
        now = int(time.time())
        changed = False
        for item in list(pending_sends):
            if item.get("next_ts", 0) > now:
                continue
            ok, reason = await _send_with_retry(
                ws, item.get("action", ""), item.get("params", {}),
                attempts=1, enqueue_on_fail=False)
            if ok:
                if item in pending_sends:
                    pending_sends.remove(item)
                log_msg(f"[补发成功] {item.get('desc', '')[:50]}")
            else:
                item["tries"] = int(item.get("tries", 0)) + 1
                if item["tries"] >= PENDING_SEND_MAX_TRIES:
                    if item in pending_sends:
                        pending_sends.remove(item)
                    log_msg(f"[补发放弃] 重试{item['tries']}次仍失败({reason})：{item.get('desc', '')[:50]}")
                else:
                    idx = min(item["tries"], len(PENDING_SEND_BACKOFF) - 1)
                    item["next_ts"] = now + PENDING_SEND_BACKOFF[idx]
                    log_msg(f"[补发待重试] 第{item['tries']}次失败({reason})，{PENDING_SEND_BACKOFF[idx]}秒后再试：{item.get('desc', '')[:50]}")
            changed = True
        if changed:
            request_save_state()


async def _send_checked(ws, action: str, params: dict, timeout: float = 12.0):
    """发送 OneBot API 并校验返回，返回 (是否成功, 失败原因, 是否超时)。

    超时时消息可能已经送达，调用方据此决定是否重试。失败达到阈值且判定为内核卡顿时
    触发重启。params 中的占位符在发送前渲染，入队用的是调用方给的原始 params。
    """
    global _send_fail_streak
    params = render_obj(params)   # 人格占位符在出口填值；入补发队列的仍是调用方给的原始 params
    resp = await call_api(ws, action, params, timeout=timeout)
    if resp is None:
        ok, reason, is_timeout = False, "timeout", True
    else:
        try:
            rc = int(resp.get("retcode", -1))
        except Exception:
            rc = -1
        if rc == 0:
            ok, reason, is_timeout = True, "", False
        else:
            ok, reason, is_timeout = False, f"retcode={rc} {resp.get('message', '')}".strip(), False
    # 内核卡顿计数：仅「连接仍活着」且失败确属 sendMsg 超时/1200 时才计
    # （WS 已断开或纯网络/HTTP 失败不代表 NapCat 内核卡死，不能据此重启）
    if ok:
        _send_fail_streak = 0
    elif _ws_alive(ws) and _is_kernel_stall(reason):
        _send_fail_streak += 1
        if _send_fail_streak >= NAPCAT_RESTART_THRESHOLD:
            try:
                asyncio.create_task(_restart_napcat())
            except Exception:
                pass
    return ok, reason, is_timeout


async def _send_with_retry(ws, action: str, params: dict, timeout: float = 12.0,
                           attempts: int = 3, gap: float = 2.0,
                           enqueue_on_fail: bool = True, desc: str = ""):
    """失败或超时后立即重试，共 attempts 次；最终失败时按 enqueue_on_fail 入补发队列。

    返回 (是否成功, 失败原因)。
    """
    reason = ""
    for i in range(attempts):
        ok, reason, is_timeout = await _send_checked(ws, action, params, timeout=timeout)
        if ok:
            return True, ""
        tag = "（超时）" if is_timeout else ""
        log_msg(f"[发送失败] {action} 第{i+1}/{attempts}次{tag}：{reason}")
        if i < attempts - 1:
            await asyncio.sleep(gap)
    if enqueue_on_fail:
        _enqueue_pending_send(action, params, desc)
        log_msg(f"[已入补发队列] {action}：{(desc or str(params.get('message', '')))[:50]}")
    return False, reason


async def send_group_msg(ws, group_id: int, text: str, raw: bool = False):
    """发送群消息；raw=True 时整条发送，否则超过 200 字按标点分段逐条发送。"""
    if raw:
        segments = [text]
    else:
        # 超过200字时按句号/问号/感叹号/换行自然分段，不限制条数
        if len(text) <= 200:
            segments = [text]
        else:
            import re
            parts = re.split(r'(?<=[。！？\n])', text)
            segments = []
            cur = ""
            for p in parts:
                if len(cur) + len(p) > 200 and cur:
                    segments.append(cur)
                    cur = p
                else:
                    cur += p
            if cur:
                segments.append(cur)
    for seg in segments:
        msg = {
            "action": "send_group_msg",
            "params": {
                "group_id": group_id,
                "message": seg
            }
        }
        await _send_with_retry(ws, "send_group_msg", msg["params"])
        if len(segments) > 1:
            await asyncio.sleep(random.uniform(0.8, 2.0))


async def send_private_msg(ws, user_id: int, text: str, raw: bool = False):
    """发送私聊消息；raw=True 时整条发送，否则超过 200 字按标点分段逐条发送。"""
    if raw:
        segments = [text]
    else:
        # 超过200字时按句号/问号/感叹号/换行自然分段，不限制条数
        if len(text) <= 200:
            segments = [text]
        else:
            import re
            parts = re.split(r'(?<=[。！？\n])', text)
            segments = []
            cur = ""
            for p in parts:
                if len(cur) + len(p) > 200 and cur:
                    segments.append(cur)
                    cur = p
                else:
                    cur += p
            if cur:
                segments.append(cur)
    for seg in segments:
        msg = {
            "action": "send_private_msg",
            "params": {
                "user_id": user_id,
                "message": seg
            }
        }
        await _send_with_retry(ws, "send_private_msg", msg["params"])
        if len(segments) > 1:
            await asyncio.sleep(random.uniform(0.8, 2.0))
