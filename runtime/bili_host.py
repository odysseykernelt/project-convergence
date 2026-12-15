# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.bili_host —— B站功能（bili 包）宿主注入桥（S13 前置拆分，2026-11-22）。

从 coc_pc_napcat.py 机械搬出，逻辑零改动（拆分批禁改行为）。
bili_plan/00-MASTER.md §2.1：bili 包禁止 import 主文件，宿主能力经 bili.inject(host)
注入后包内走 bili.HOST。本模块只做能力桥接（authorized 改动点见 bili_plan/03 §3）：
  - 会话上下文（_bili_session / _bili_note_session）：发分镜图 / 核实用户发言定位
  - 发图桥（_bili_send_image / _bili_send_images）：经 OneBot 群聊/私聊发图
  - LLM 桥（_bili_llm）：bili 侧独立小任务走主模型
  - 工具层（_bili_dynamic_tools / _bili_tool_execute / _is_bili_url / 写操作三重门全家）
  - bili.inject(host=...)：模块导入时注入（原来 coc 顶部区段执行时注入，时机略提前，
    bili.HOST 为引用容器、使用时才取值，无行为差异）

对外 4 符号被 tools.py（analyze_video 分流）/ ops.py（bili 域装载）/ chatloop.py（S14）引用：
  _bili_dynamic_tools / _bili_tool_execute / _bili_note_session / _is_bili_url
"""
import asyncio
import os
import re
import sys

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 项目根（bili 包所在地）
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)   # 保证任何启动方式下都能 import 根目录的 bili 包

from runtime.config import DEVELOPER_QQ, MODEL
from runtime.logging_sec import log_msg
from runtime.llm import llm_post
from runtime.onebot import call_api, _send_with_retry
from runtime.state import get_ws, get_loop

import bili
from bili import browse as _bili_browse, config as _bili_config
from bili import credential as _bili_credential, guard as _bili_guard
from bili import bili_api as _bili_api, net as _bili_net
from bili import surf as _bili_surf, watch as _bili_watch


# =====================【B站功能（bili 包）宿主注入】=====================
# bili_plan/00-MASTER.md §2.1：bili 包禁止 import 本文件，宿主能力经 bili.inject(host)
# 注入后包内走 bili.HOST。本块只做能力桥接（authorized 改动点见 bili_plan/03 §3）：
# 不触碰人格注入区、记忆读写函数与消息主循环。
import bili
from bili import browse as _bili_browse, config as _bili_config
from bili import credential as _bili_credential, guard as _bili_guard
from bili import bili_api as _bili_api, net as _bili_net
from bili import surf as _bili_surf, watch as _bili_watch

_bili_session: dict = {"kind": "", "id": 0}   # 当前会话（分发区刷新；发分镜图/核实用户发言定位用）


def _bili_note_session(messages) -> None:
    """从最近一条用户消息里认出当前会话（群号/私聊QQ）。认不出就置空（发图/核实自动降级）。"""
    _bili_session["kind"], _bili_session["id"] = "", 0
    for m in reversed(messages or []):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            text = c
        elif isinstance(c, list):
            text = "".join(str((p or {}).get("text", "")) for p in c if isinstance(p, dict))
        else:
            continue
        g = re.search(r"【来源：群聊 (\d+)】", text)
        if g:
            _bili_session["kind"], _bili_session["id"] = "group", int(g.group(1))
            return
        if "【来源：私聊】" in text:
            q = re.search(r"（QQ[:：]\s*(\d+)）", text)
            if q:
                _bili_session["kind"], _bili_session["id"] = "private", int(q.group(1))
            return


async def _bili_send_image(path) -> bool:
    """发本地图片到当前会话（NapCat CQ 码）。返回是否成功。"""
    ws = get_ws()
    if not ws:
        return False
    uri = "file:///" + os.path.abspath(str(path)).replace("\\", "/").lstrip("/")
    if _bili_session["kind"] == "group" and _bili_session["id"]:
        await _send_with_retry(ws, "send_group_msg",
                               {"group_id": _bili_session["id"], "message": f"[CQ:image,file={uri}]"})
        return True
    if _bili_session["kind"] == "private" and _bili_session["id"]:
        await _send_with_retry(ws, "send_private_msg",
                               {"user_id": _bili_session["id"], "message": f"[CQ:image,file={uri}]"})
        return True
    return False


def _bili_send_images(paths) -> None:
    """把分镜图逐张发到当前会话（工具分发在子线程里跑，回投主事件循环执行）。"""
    loop = get_loop()
    if not loop or not paths:
        return
    for p in paths:
        try:
            asyncio.run_coroutine_threadsafe(_bili_send_image(p), loop).result(timeout=30)
        except Exception as e:
            log_msg(f"[bili] 分镜图发送失败：{e}")


def _bili_recent_chat() -> list:
    """读当前会话最近消息（OneBot 事件列表），给草稿确认核实用户发言用。"""
    ws = get_ws()
    loop = get_loop()
    if not ws or not loop:
        return []
    action = {"group": "get_group_msg_history",
              "private": "get_friend_msg_history"}.get(_bili_session["kind"])
    pid = _bili_session["id"]
    if not action or not pid:
        return []
    key = "group_id" if action == "get_group_msg_history" else "user_id"
    try:
        resp = asyncio.run_coroutine_threadsafe(
            call_api(ws, action, {key: pid, "count": 30}), loop).result(timeout=10)
        return ((resp or {}).get("data") or {}).get("messages") or []
    except Exception as e:
        log_msg(f"[bili] recent_chat 读取失败：{e}")
        return []


def _bili_llm(messages, temperature: float = 0.3) -> str:
    """主模型对话（统一模型入口，自带备用链）。返回纯文本。"""
    payload = {"model": MODEL, "messages": list(messages or []), "temperature": float(temperature)}
    data = llm_post(payload, 90)
    ch = ((data or {}).get("choices") or [{}])[0].get("message") or {}
    return str(ch.get("content") or "")


def _is_bili_url(url) -> bool:
    """B站链接识别：b23.tv 短链 / BV 号 / bilibili.com（供 analyze_video 入口分流）。"""
    return bool(re.search(r"b23\.tv|bilibili\.com|(^|\W)BV[0-9A-Za-z]{10}", str(url or ""), re.I))


def _bili_err_text(e: BaseException, verb: str) -> str:
    """MASTER §6 错误三分类 → 统一话术（分发层专用，不抛栈给模型）。"""
    if isinstance(e, _bili_net.InputError):
        return f"没法{verb}：{e}"
    if isinstance(e, _bili_net.BiliError):
        _bili_guard.note_bili_error(e)
        return f"B站那边没成功：{_bili_net.err_text(e)}。过一会儿再试，别反复重试。"
    if isinstance(e, _bili_net.NetError):
        return (f"没法{verb}：{_bili_net.err_text(e)}\n"
                f"这是这台电脑的网络问题，不是B站拒绝了；别反复重试，把这句原样告诉用户。")
    return f"没法{verb}：{e}"


def _bili_dynamic_tools() -> tuple:
    """bili 域动态进域的工具：写操作配置非 off 才注册（每次组装工具列表时实时判断）；
    任一写操作启用时一并带上 bili_confirm（草稿处置路径必须可用）。"""
    try:
        w = (_bili_config.get_config().get("write") or {})
        enabled = tuple(f"bili_{k}" for k in ("like", "fav", "comment", "follow")
                        if str(w.get(k, "off")).strip().lower() in ("ask", "auto"))
        return (enabled + ("bili_confirm",)) if enabled else ()
    except Exception:
        return ()


_BILI_VERB = {"like": "点赞", "fav": "收藏", "comment": "发评论", "follow": "关注"}


def _bili_resolve_client():
    cfg = _bili_config.get_config()
    cred = _bili_credential.load() if cfg.get("useLogin", True) else None
    if not cred:
        raise _bili_net.InputError("还没登录B站：让用户在配置面板用小号扫码登录后再试")
    return _bili_api.BiliClient(cookies=cred.get("cookies") or {})


def _bili_write_payload(kind: str, args: dict) -> dict:
    """把工具参数解析成具体写操作（解析只读接口，参数错在扣额度前就拦下）。"""
    args = args or {}
    if kind in ("like", "fav", "comment"):
        raw = str(args.get("url") or args.get("bvid") or "").strip()
        if not raw:
            raise _bili_net.InputError("没给视频链接或 BV 号")
        v = (_bili_watch.resolve_video(_bili_resolve_client(), _bili_watch.parse_input(raw))["v"] or {})
        bvid, aid = str(v.get("bvid") or ""), int(v.get("aid") or 0)
        if not bvid or not aid:
            raise _bili_net.BiliError("没找到这个视频（可能已删除）", -404)
        out = {"bvid": bvid, "aid": aid, "title": _bili_watch.clip_str(v.get("title", ""), 40)}
        if kind in ("like", "fav"):
            out["action"] = str(args.get("action") or "").strip().lower()
        else:
            text = str(args.get("text") or "").strip()
            if not text:
                raise _bili_net.InputError("评论内容是空的，不发")
            out["text"] = text
            rp = str(args.get("rpid") or "").lstrip("#").strip()
            if rp and not rp.isdigit():
                raise _bili_net.InputError("rpid 要填评论前面 # 后的那串数字")
            out["rpid"] = rp
        return out
    if kind == "follow":
        up = str(args.get("up") or "").strip()
        if not up:
            raise _bili_net.InputError("没说要关注谁（给 UID、UP主昵称或 TA 的视频链接）")
        action = str(args.get("action") or "").strip().lower()
        action = "unfollow" if action in ("unfollow", "remove", "取关", "取消") else "follow"
        if up.isdigit():
            return {"mid": int(up), "up_name": f"UID {up}", "action": action}
        client = _bili_resolve_client()
        if re.search(r"BV[0-9A-Za-z]{10}", up) or "bilibili" in up.lower() or "b23." in up.lower():
            v = (_bili_watch.resolve_video(client, _bili_watch.parse_input(up))["v"] or {})
            mid = int(((v.get("owner") or {}).get("mid")) or 0)
            if not mid:
                raise _bili_net.BiliError("没从这个视频里找到UP主", -404)
            return {"mid": mid, "up_name": (v.get("owner") or {}).get("name", ""), "action": action}
        u = client.find_user(up)
        if not u:
            raise _bili_net.InputError(f"没找到叫「{up}」的UP主")
        return {"mid": int(u["mid"]), "up_name": u.get("name", ""), "action": action}
    raise _bili_net.InputError(f"不认识的写操作类型：{kind}")


def _bili_draft_desc(kind: str, p: dict) -> str:
    if kind == "like":
        return f"给「{p.get('title', '')}」{'取消点赞' if p.get('action') == 'remove' else '点赞'}"
    if kind == "fav":
        return (f"把「{p.get('title', '')}」"
                f"{'移出默认收藏夹' if p.get('action') == 'remove' else '收进默认收藏夹'}")
    if kind == "comment":
        where = f"回复评论 #{p['rpid']}" if p.get("rpid") else "发到评论区"
        return f"在「{p.get('title', '')}」{where}：「{_bili_watch.clip_str(p.get('text', ''), 60)}」"
    if kind == "follow":
        return f"{'取消关注' if p.get('action') == 'unfollow' else '关注'} UP主 {p.get('up_name') or p.get('mid')}"
    return str(p)


def _bili_write_now(kind: str, payload: dict) -> str:
    """真正执行一个写操作（开关/风控/额度/草稿核实都已在调用前过完）。"""
    client = _bili_resolve_client()
    verb = _BILI_VERB.get(kind, kind)
    try:
        if kind == "like":
            on = payload.get("action") != "remove"
            client.act_like(payload["bvid"], like=on)
            return f"已{'取消点赞' if not on else '点赞'}「{payload.get('title', '')}」（https://www.bilibili.com/video/{payload['bvid']}）。"
        if kind == "fav":
            on = payload.get("action") != "remove"
            client.act_fav(payload["bvid"], add=on)
            return f"已把「{payload.get('title', '')}」{'移出' if not on else '收进'}默认收藏夹。"
        if kind == "comment":
            ok, clean = _bili_guard.check_outgoing(str(payload.get("text", "")), "comment")
            if not ok:
                return f"没法{verb}：{clean}"
            client.act_comment(int(payload["aid"]), clean, root=payload.get("rpid") or 0)
            where = f"回复评论 #{payload['rpid']}" if payload.get("rpid") else "评论区"
            return f"已把评论发到「{payload.get('title', '')}」的{where}：「{clean[:40]}」。"
        if kind == "follow":
            on = payload.get("action") != "unfollow"
            try:
                client.act_follow(payload["mid"], follow=on)
            except _bili_net.BiliError as e:
                if int(getattr(e, "code", 0) or 0) != 22014:  # 已关注过，当成功
                    raise
            return f"已{'取消关注' if not on else '关注'} UP主 {payload.get('up_name') or payload.get('mid')}。"
    except Exception as e:
        return _bili_err_text(e, verb)
    return f"没法{verb}：不认识的写操作类型"


def _bili_write_tool(kind: str, args: dict) -> str:
    """写操作三重门（R7）：风控 → 每日额度 → ask 模式起草稿（auto 直接执行）。"""
    verb = _BILI_VERB.get(kind, kind)
    try:
        payload = _bili_write_payload(kind, args)
    except Exception as e:
        return _bili_err_text(e, verb)
    if _bili_guard.risk_paused():
        return f"没法{verb}：写操作被风控暂停中（{_bili_guard.risk_reason()}），过段时间再试，别绕过暂停。"
    if not _bili_guard.quota_consume(kind):
        return (f"没法{verb}：今天这类操作的额度用完了（每天 {_bili_guard.daily_quota()} 次），"
                f"明天再试，别绕过额度。")
    mode = str((_bili_config.get_config().get("write") or {}).get(kind, "off")).strip().lower()
    if mode == "ask":
        did = _bili_guard.draft_create(kind, payload)
        return (f"「{verb}」已起草，草稿号 #{did}：{_bili_draft_desc(kind, payload)}\n"
                f"要用户在群里说了才算：用户同意后（比如回「{did}号 发吧」），"
                f"再调 bili_confirm(draft_id={did}, decision=\"send\") 核实放行；用户不同意就 decision=\"drop\" 丢弃。")
    return _bili_write_now(kind, payload)


def _bili_confirm_tool(args: dict) -> str:
    """bili_confirm：放行/丢弃草稿。send 时 guard 会先核实用户在草稿之后真的同意过。"""
    try:
        did = int(args.get("draft_id") or 0)
    except (TypeError, ValueError):
        return "没法确认：draft_id 要填起草时返回的草稿号数字"
    decision = str(args.get("decision") or "").strip().lower()
    if decision not in ("send", "drop"):
        return "没法确认：decision 只能是 send（放行）或 drop（丢弃）"
    r = _bili_guard.draft_confirm(did, decision)
    if not r.get("ok"):
        return f"草稿 #{did} 没放行：{r.get('msg')}"
    if r.get("action") == "dropped":
        return str(r.get("msg") or f"草稿 #{did} 已丢弃")
    d = r.get("draft") or {}
    kind = str(d.get("kind") or "")
    if kind not in _BILI_VERB:
        return f"草稿 #{did} 的类型不认识（{kind}），没法执行"
    return _bili_write_now(kind, d.get("payload") or {})


def _bili_tool_execute(func_name: str, args: dict) -> str:
    """bili_* 工具统一分发：只读工具直调 bili 包；写操作走三重门；错误统一转 §6 话术。"""
    verb = {"bili_look": "看", "bili_look_zoom": "放大看", "bili_find": "搜",
            "bili_feed": "刷列表", "bili_comments": "看评论", "bili_surf": "逛",
            "bili_like": "点赞", "bili_fav": "收藏", "bili_comment": "发评论",
            "bili_follow": "关注", "bili_confirm": "确认"}.get(func_name, "操作")
    try:
        if _bili_config.get_config().get("enabled", True) is not True:
            return "B站功能当前是关闭状态（enabled=false），先别用B站工具。"
        args = args or {}
        if func_name == "bili_look":
            kw = {}
            if args.get("from") is not None:
                kw["from"] = args["from"]
            if args.get("to") is not None:
                kw["to"] = args["to"]
            res = _bili_watch.look(str(args.get("url") or ""), detail=str(args.get("detail") or "med"), **kw)
            _bili_send_images(res.get("image_paths"))
            return str(res.get("text") or "")
        if func_name == "bili_look_zoom":
            kw = {}
            if args.get("from") is not None:
                kw["from"] = args["from"]
            if args.get("to") is not None:
                kw["to"] = args["to"]
            res = _bili_watch.zoom(str(args.get("url") or ""), cells=int(args.get("cells") or 6), **kw)
            _bili_send_images(res.get("image_paths"))
            return str(res.get("text") or "")
        if func_name == "bili_find":
            return _bili_browse.find(args.get("query"), args.get("order") or "relevance",
                                     args.get("duration") or "any", args.get("limit") or 6)
        if func_name == "bili_feed":
            return _bili_browse.feed(args.get("source") or "recommend", args.get("up"), args.get("limit") or 8)
        if func_name == "bili_comments":
            return _bili_browse.comments(args.get("url"), args.get("rpid"),
                                         args.get("sort") or "hot", args.get("limit") or 10)
        if func_name == "bili_surf":
            return _bili_surf.surf(args.get("direction") or "", args.get("picks"),
                                   args.get("mode") or "quick")
        if func_name in ("bili_like", "bili_fav", "bili_comment", "bili_follow"):
            return _bili_write_tool(func_name.split("_", 1)[1], args)
        if func_name == "bili_confirm":
            return _bili_confirm_tool(args)
        return f"没法操作：没认识的B站工具 {func_name}"
    except Exception as e:
        return _bili_err_text(e, verb)


bili.inject(host={  # 导入期副作用（#5 登记）：宿主注入桥（S13 设计），bili 包 import 时即取宿主引用
    "log": log_msg,
    "send_image": _bili_send_image,
    "visual_describe": None,          # 缺省：bili.visual 自行走 VL 链路（与主文件 VL_* 默认一致）
    "llm": _bili_llm,
    "recent_chat": _bili_recent_chat,
    "master_id": DEVELOPER_QQ if DEVELOPER_QQ else "",
})
