# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""主程序与各子模块共享的全局可变状态的统一出口。
子模块不直接 import 主程序的模块级全局：from-import 是值拷贝，重新绑定后两边会分叉（load_state 会整体重绑定 pending_sends 等对象），故统一经本模块的 getter / setter 访问。
承载 napcat_ws / main_loop 引用、pending_sends 补发队列、save_state 落盘挂钩，以及 qa_summary / qa_memory / bot_mode 的读写挂钩（变量仍在主程序侧，由主程序在 load_state 之后注入）。"""

_ws = None            # NapCat WebSocket 连接（handler 连接时置入，断开置 None）
_loop = None          # 主事件循环引用（ws_server 启动时置入）
_pending_sends = []   # 待补发消息队列（持久化到 bot_state.json）
_save_state_fn = None # coc save_state 的挂钩（启动时注册）


def get_ws():
    """返回当前协议端连接；None 表示离线。"""
    return _ws


def set_ws(ws) -> None:
    global _ws
    _ws = ws


def get_loop():
    """返回主事件循环引用；None 表示未启动。"""
    return _loop


def set_loop(loop) -> None:
    global _loop
    _loop = loop


def get_pending_sends() -> list:
    """返回待补发消息队列本体；append / remove 原地生效。"""
    return _pending_sends


def set_pending_sends(lst) -> None:
    """整体替换队列；仅 load_state 重绑定时使用，语义等同原 `pending_sends = ...`。"""
    global _pending_sends
    _pending_sends = lst


def set_save_state_hook(fn) -> None:
    """注册落盘回调；coc 启动时调 set_save_state_hook(save_state)。"""
    global _save_state_fn
    _save_state_fn = fn


def request_save_state() -> None:
    """触发状态落盘，走启动时注册的 save_state 挂钩。

    未注册时直接跳过：正常时序下 main 会先注册再触发任何补发动作，此分支仅作防御。
    """
    if _save_state_fn is not None:
        _save_state_fn()


_qa_summary_fn = None   # coc 的 qa_summary getter（load_state 会重绑定，必须现取）
_qa_summary_setter = None  # coc 的 qa_summary 写入回调（tiered 的 summarize/clear_qa_summary 回写用）


def set_qa_summary_hook(fn) -> None:
    """注册 qa_summary 读取回调；coc main 在 load_state 之后注入 lambda: qa_summary。"""
    global _qa_summary_fn
    _qa_summary_fn = fn


def get_qa_summary() -> str:
    """返回旧摘要 blob 正文，供迁移判定使用；未注册回调时返回空串。"""
    if _qa_summary_fn is not None:
        return _qa_summary_fn() or ""
    return ""


def set_qa_summary_setter(fn) -> None:
    """注册 qa_summary 写入回调，与读取回调对称；coc main 注册的函数内部做 global 重绑定。"""
    global _qa_summary_setter
    _qa_summary_setter = fn


def set_qa_summary_value(v: str) -> None:
    """写入 qa_summary 现值，供 tiered 的 summarize / clear_qa_summary 使用，语义等同原 `qa_summary = ...`。
    未注册时静默跳过：正常时序下 main 先注册再执行 tidy，此分支仅作防御。"""
    if _qa_summary_setter is not None:
        _qa_summary_setter(v)


_qa_memory_fn = None    # coc 的 qa_memory getter（load_state 会重绑定，必须现取）


def set_qa_memory_hook(fn) -> None:
    """注册 qa_memory 读取回调；coc main 在 load_state 之后注入 lambda: qa_memory。"""
    global _qa_memory_fn
    _qa_memory_fn = fn


def get_qa_memory() -> list:
    """返回统一记忆库列表本体；slice 赋值与 clear 原地生效，语义等同直接引用。

    未注册回调时返回空列表：调用不会报错，但数据不会写入 bot_state，正常时序不会走到这里。
    """
    if _qa_memory_fn is not None:
        return _qa_memory_fn()
    return []


_bot_mode_fn = None     # coc 的 bot_mode getter（!mode 指令会重绑定）


def set_bot_mode_hook(fn) -> None:
    """注册 bot_mode 读取回调；coc main 启动时注入 lambda: bot_mode。"""
    global _bot_mode_fn
    _bot_mode_fn = fn


def get_bot_mode() -> str:
    """返回当前运行模式（"rp" / "qa"，由 !mode 指令切换）；未注册回调时返回 "qa"。"""
    if _bot_mode_fn is not None:
        return _bot_mode_fn()
    return "qa"


# ---------- coc 状态写入侧 hook ----------
# handle_message 位于 router，跨模块 global 不可用；写入经此回调写回 coc 侧的变量。
# 注册点在 coc main，与 set_bot_mode_hook 等相邻；router 只写不读这 3 项。
_bot_mode_setter = None
_pending_roll_setter = None
_other_pc_passed_check_setter = None


def set_bot_mode_setter(fn) -> None:
    global _bot_mode_setter
    _bot_mode_setter = fn


def set_bot_mode(v) -> None:
    if _bot_mode_setter is None:
        raise RuntimeError('bot_mode setter 未注册（coc main 缺 set_bot_mode_setter 注册）')
    _bot_mode_setter(v)


def set_pending_roll_setter(fn) -> None:
    global _pending_roll_setter
    _pending_roll_setter = fn


def set_pending_roll(v) -> None:
    if _pending_roll_setter is None:
        raise RuntimeError('pending_roll setter 未注册（coc main 缺 set_pending_roll_setter 注册）')
    _pending_roll_setter(v)


def set_other_pc_passed_check_setter(fn) -> None:
    global _other_pc_passed_check_setter
    _other_pc_passed_check_setter = fn


def set_other_pc_passed_check(v) -> None:
    if _other_pc_passed_check_setter is None:
        raise RuntimeError('other_pc_passed_check setter 未注册（coc main 缺注册）')
    _other_pc_passed_check_setter(v)
