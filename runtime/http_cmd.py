# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.http_cmd —— HTTP 命令服务辅助层：手动备份/回滚、token、访问日志、限流
（S6b 批，自 coc_pc_napcat.py 机械搬移）。

- manual_local_backup / backup_list_text / manual_rollback：手动本地加密备份、
  备份包清单、手动回滚（独立接口，绝无自动触发；与每日定时任务同一套脚本）
- _load_or_create_http_token：8081 token fail-closed 管理（~/.agent/http_token）
- _http_log / _http_rate_limited：访问日志（agent_http.log，append-only）与按 IP 限流

留守 coc_pc_napcat.py 的相关部分（及原因）：
- CmdHandler / start_http_server / _HTTP_TOKEN：do_POST 走 napcat_ws/main_loop
  （coc 运行期全局，OneBot 通道）并调 generate_friend_greeting / run_idle_probe /
  run_dream（OneBot 发送链）；_HTTP_TOKEN 由留守的 start_http_server 运行期赋值、
  留守的 CmdHandler 读取，from-import 会拿到陈旧绑定。

路径锚定：函数体沿用原 coc 的 __file__ 相对路径（backup_store.py / restore_store.py /
agent_http.log 始终在项目根目录），故在模块级把 __file__ 覆盖指回项目根下的
coc_pc_napcat.py——落点与拆分前逐字节一致（值不变）。

coc_pc_napcat.py 经
`from runtime.http_cmd import (manual_local_backup, backup_list_text, manual_rollback,
_load_or_create_http_token, _http_log, _http_rate_limited, HTTP_ACCESS_LOG)`
回接。纯机械搬移，逻辑零改动（拆分批红线）。
"""
import collections
import datetime
import os
import re
import secrets
import subprocess
import sys
import threading
import time

import backup_store

from .config import BJ_TZ          # BJ_TZ
from .paths import PROJECT_ROOT
from .webfetch import now_bj_str

__file__ = os.path.join(PROJECT_ROOT, "coc_pc_napcat.py")   # 路径锚定：见模块 docstring

# ========= 手动本地备份 / 手动回滚（独立接口，绝无自动触发） =========
def manual_local_backup() -> tuple:
    """接口函数：手动立刻执行一次本地加密备份（与每日定时任务同一套脚本）"""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup_store.py")
    try:
        r = subprocess.run([sys.executable, script, "--now"],
                           cwd=os.path.dirname(os.path.abspath(__file__)),
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300)
        return r.returncode == 0, (r.stdout or r.stderr or "").strip()[-1500:]
    except Exception as e:
        return False, f"备份执行失败：{e}"


def backup_list_text() -> str:
    packs = backup_store.list_packs()
    if not packs:
        return "（暂无本地备份包）"
    lines = [f"本地备份包（{len(packs)} 个）："]
    for p in packs:
        lines.append(f"{p['timestamp']}  {p['size'] / 1024:.1f} KB  {p['mtime']}")
    return "\n".join(lines)


def manual_rollback(timestamp: str, delay: float = 3.0) -> tuple:
    """接口函数：手动回滚到指定时间戳的备份。
    仅在开发者显式调用时执行；系统任何自动流程都不会调用本函数。
    回滚进程会暂停本进程、覆盖文件、校验后重启主程序。"""
    if not re.match(r"^\d{8}_\d{6}$", str(timestamp or "")):
        return False, "时间戳格式应为 YYYYMMDD_HHMMSS（例如 20261025_040000）"
    if not os.path.exists(backup_store.pack_path(timestamp)):
        return False, f"找不到备份包：{backup_store.pack_name(timestamp)}"
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "restore_store.py")
    args = [sys.executable, script, "--restore", timestamp, "--confirm", "--delay", str(delay)]
    try:
        subprocess.Popen(args, cwd=os.path.dirname(os.path.abspath(__file__)),
                         creationflags=0x00000008 | 0x00000200 | 0x01000000,
                         close_fds=True)
    except OSError:
        subprocess.Popen(args, cwd=os.path.dirname(os.path.abspath(__file__)),
                         creationflags=0x00000008 | 0x00000200, close_fds=True)
    return True, f"已启动手动回滚：{timestamp}，约 {delay:.0f} 秒后暂停本进程并重启"


_HTTP_TOKEN_DIR = os.path.join(os.path.expanduser("~"), ".agent")
_HTTP_TOKEN_FILE = os.path.join(_HTTP_TOKEN_DIR, "http_token")
_HTTP_TOKEN_ONCE = os.path.join(_HTTP_TOKEN_DIR, "http_token.once")   # 「已生成过一次」标记
from runtime.config import DATA_ROOT  # 数据根目录（访问日志属于运行数据）
HTTP_ACCESS_LOG = os.path.join(DATA_ROOT, "agent_http.log")
_HTTP_LOG_LOCK = threading.Lock()
_HTTP_RATE_LOCK = threading.Lock()
_HTTP_RATE = {}                      # ip -> deque[请求时间戳]


def _load_or_create_http_token() -> tuple:
    """返回 (token, err)。err 非空 = fail-closed 拒绝启动 8081。
    折中语义（已拍板）：首次启动自动生成；之后 token 缺失/为空/不可读 → 拒绝启动，
    删除视为异常。token 只放 header 不放 URL，避免落进日志/Referer/浏览器历史。"""
    try:
        if os.path.exists(_HTTP_TOKEN_FILE):
            with open(_HTTP_TOKEN_FILE, encoding="utf-8") as f:
                tok = f.read().strip()
            if tok:
                if not os.path.exists(_HTTP_TOKEN_ONCE):   # 手动放置 token 的场景：补标记
                    with open(_HTTP_TOKEN_ONCE, "w", encoding="utf-8") as f:
                        f.write(now_bj_str())
                return tok, ""
        if os.path.exists(_HTTP_TOKEN_ONCE):
            return "", "token 文件缺失或为空（此前生成过，删除视为异常）"
        os.makedirs(_HTTP_TOKEN_DIR, exist_ok=True)
        tok = secrets.token_urlsafe(32)
        with open(_HTTP_TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(tok)
        try:
            os.chmod(_HTTP_TOKEN_FILE, 0o600)   # Windows 上尽力而为
        except OSError:
            pass
        with open(_HTTP_TOKEN_ONCE, "w", encoding="utf-8") as f:
            f.write(now_bj_str())
        return tok, ""
    except OSError as e:
        return "", f"token 读取/写入失败: {e}"


def _http_log(ip: str, method: str, path: str, code: int, reason: str = ""):
    """访问日志：append-only 落盘。所有响应路径都经 _reply 走到这里，每个请求恰好一条。"""
    ts = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    line = f"{ts}  {ip}  {method} {path}  ok={1 if code == 200 else 0}  code={code}"
    if reason:
        line += f"  reason={reason}"
    try:
        with _HTTP_LOG_LOCK:
            with open(HTTP_ACCESS_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        pass


def _http_rate_limited(ip: str) -> bool:
    """每 IP 5 次/秒、60 次/分钟，超限返回 True。ThreadingHTTPServer 多线程 → 加锁。"""
    now = time.time()
    with _HTTP_RATE_LOCK:
        dq = _HTTP_RATE.setdefault(ip, collections.deque())
        while dq and now - dq[0] > 60.0:
            dq.popleft()
        if len(dq) >= 60:
            return True
        if sum(1 for t in dq if now - t < 1.0) >= 5:
            return True
        dq.append(now)
        if len(_HTTP_RATE) > 1024:   # 防表膨胀：清掉 10 分钟没动静的 IP
            for k in [k for k, v in _HTTP_RATE.items() if not v or now - v[-1] > 600.0]:
                _HTTP_RATE.pop(k, None)
        return False
