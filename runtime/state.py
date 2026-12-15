# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.state —— coc 与拆出模块共享的全局可变状态统一出口（S7 建立，2026-11-21）。

背景（coc-split-plan.md 原则2）：全局可变状态是最大耦合源。拆出模块不直接
import coc 的模块级全局——from-import 是值拷贝，coc 侧重绑定后两边会分叉
（先例：load_state 对 pending_sends 的整昵称绑定）——统一经本模块的
getter/setter 访问，保证「同一对象引用」语义。

当前承载（S7）：
- napcat_ws / main_loop：协议端连接与主事件循环引用
  （coc 的 handler / ws_server 写入，onebot 补发队列与 coc 各处读取）
- pending_sends：待补发消息队列（load_state 会整昵称绑定，必须走 set_pending_sends）
- save_state 挂钩：onebot 补发队列需要触发落盘，但 save_state 依赖 pc/qa_memory
  等 S9/S11 才迁的状态、暂留 coc；启动时经 set_save_state_hook 注入。
- qa_summary 读取挂钩（S9）：diary 的 _load_qa_rolling 做 M4 旧 blob 迁移判定要读 coc 的
  qa_summary 现值（load_state 会整昵称绑定，from-import 会分叉）；coc main 在 load_state
  之后经 set_qa_summary_hook(lambda: qa_summary) 注入，diary 经 get_qa_summary() 现取。

后续批次（S8-S11）的 qa_memory / pc dict 等共享可变对象迁入时沿用本模式。
"""

_ws = None            # NapCat WebSocket 连接（handler 连接时置入，断开置 None）
_loop = None          # 主事件循环引用（ws_server 启动时置入）
_pending_sends = []   # 待补发消息队列（持久化到 bot_state.json）
_save_state_fn = None # coc save_state 的挂钩（启动时注册）


def get_ws():
    """当前协议端连接（None=离线）"""
    return _ws


def set_ws(ws) -> None:
    global _ws
    _ws = ws


def get_loop():
    """主事件循环引用（None=未启动）"""
    return _loop


def set_loop(loop) -> None:
    global _loop
    _loop = loop


def get_pending_sends() -> list:
    """待补发消息队列（返回同一列表对象，append/remove 原地生效）"""
    return _pending_sends


def set_pending_sends(lst) -> None:
    """整体替换队列（仅 load_state 重绑定时使用，语义等同原 `pending_sends = ...`）"""
    global _pending_sends
    _pending_sends = lst


def set_save_state_hook(fn) -> None:
    """注册落盘回调（coc 启动时调 set_save_state_hook(save_state)）"""
    global _save_state_fn
    _save_state_fn = fn


def request_save_state() -> None:
    """触发状态落盘。走启动时注册的 save_state 挂钩；未注册时跳过
    （正常时序下 hook 在 main 里先于任何补发动作注册，此分支仅为防御）"""
    if _save_state_fn is not None:
        _save_state_fn()


_qa_summary_fn = None   # coc 的 qa_summary getter（load_state 会重绑定，必须现取）
_qa_summary_setter = None  # coc 的 qa_summary 写入回调（S12：summarize/clear_qa_summary 搬入 tiered 后回写用）


def set_qa_summary_hook(fn) -> None:
    """注册 qa_summary 读取回调（coc main 在 load_state 后调 set_qa_summary_hook(lambda: qa_summary)）"""
    global _qa_summary_fn
    _qa_summary_fn = fn


def get_qa_summary() -> str:
    """旧摘要 blob 正文（M4 迁移判定用）。未注册时返回空串（防御）。"""
    if _qa_summary_fn is not None:
        return _qa_summary_fn() or ""
    return ""


def set_qa_summary_setter(fn) -> None:
    """注册 qa_summary 写入回调（S12 建立，与 getter 对称；coc main 注册普通 def，内部 global 重绑定）"""
    global _qa_summary_setter
    _qa_summary_setter = fn


def set_qa_summary_value(v: str) -> None:
    """写入 qa_summary 现值（tiered 的 summarize/clear_qa_summary 用，语义等同原 `qa_summary = ...`）。
    未注册时静默跳过（正常时序下 main 先注册再有任何 tidy 动作，此分支仅为防御）。"""
    if _qa_summary_setter is not None:
        _qa_summary_setter(v)


_qa_memory_fn = None    # coc 的 qa_memory getter（load_state 会重绑定，必须现取，S12）


def set_qa_memory_hook(fn) -> None:
    """注册 qa_memory 读取回调（coc main 在 load_state 后调 set_qa_memory_hook(lambda: qa_memory)）"""
    global _qa_memory_fn
    _qa_memory_fn = fn


def get_qa_memory() -> list:
    """统一记忆库列表本体（返回同一 list 对象，slice 赋值/clear 原地生效，语义等同直接引用）。
    未注册时返回空 list（防御：不炸但数据不落 bot_state，正常时序不会走到）。"""
    if _qa_memory_fn is not None:
        return _qa_memory_fn()
    return []


_bot_mode_fn = None     # coc 的 bot_mode getter（!mode 指令重绑定，S13）


def set_bot_mode_hook(fn) -> None:
    """注册 bot_mode 读取回调（coc main 启动时调 set_bot_mode_hook(lambda: bot_mode)）"""
    global _bot_mode_fn
    _bot_mode_fn = fn


def get_bot_mode() -> str:
    """当前运行模式（"rp"/"qa"，!实时切换）。未注册时返回 "qa"（默认本体态）。"""
    if _bot_mode_fn is not None:
        return _bot_mode_fn()
    return "qa"


# ===== S15：coc 状态写入侧 hook（2026-11-22）=====
# handle_message 拆入 router 后，跨模块 global 失效；写入经此回写 coc 真身。
# 注册：coc main（与 set_bot_mode_hook 等注册点相邻）。读取侧 router 不读这 3 名（只写）。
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
