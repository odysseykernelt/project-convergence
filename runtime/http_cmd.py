# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""HTTP 命令服务的辅助层：手动备份与回滚、访问 token、访问日志与限流。
manual_local_backup / backup_list_text / manual_rollback 只在显式调用时执行，与每日定时任务共用脚本；_load_or_create_http_token 管理 8081 的 token（fail-closed）。
CmdHandler / start_http_server 留在 coc_pc_napcat.py（依赖运行期 OneBot 通道与可变 _HTTP_TOKEN）；模块级把 __file__ 指回项目根，使脚本与日志落点不变。"""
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

from .config import BJ_TZ
from .paths import PROJECT_ROOT
from .webfetch import now_bj_str

__file__ = os.path.join(PROJECT_ROOT, "coc_pc_napcat.py")   # 路径锚定：见模块 docstring

# ---------- 手动本地备份与回滚（仅显式调用时触发） ----------
def manual_local_backup() -> tuple:
    """立刻执行一次本地加密备份，返回 (是否成功, 说明)。与每日定时任务使用同一套脚本。"""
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
    """回滚到指定时间戳的备份，返回 (是否成功, 说明)。

    仅在部署者显式调用时执行，任何自动流程都不会调用。回滚进程会暂停本进程、
    覆盖文件、校验后重启主程序。timestamp 格式为 YYYYMMDD_HHMMSS。
    """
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
_HTTP_TOKEN_ONCE = os.path.join(_HTTP_TOKEN_DIR, "http_token.once")   # 曾生成过 token 的标记文件
from runtime.config import DATA_ROOT  # 数据根目录（访问日志属于运行数据）
HTTP_ACCESS_LOG = os.path.join(DATA_ROOT, "agent_http.log")
_HTTP_LOG_LOCK = threading.Lock()
_HTTP_RATE_LOCK = threading.Lock()
_HTTP_RATE = {}                      # ip -> deque[请求时间戳]


def _load_or_create_http_token() -> tuple:
    """返回 (token, err)；err 非空表示按 fail-closed 拒绝启动 8081。

    首次启动自动生成 token 并留下标记文件；此后 token 缺失、为空或不可读一律拒绝启动，
    删除 token 视为异常。token 只放在请求 header 中，不放进 URL，避免进入日志、
    Referer 与浏览器历史。
    """
    try:
        if os.path.exists(_HTTP_TOKEN_FILE):
            with open(_HTTP_TOKEN_FILE, encoding="utf-8") as f:
                tok = f.read().strip()
            if tok:
                if not os.path.exists(_HTTP_TOKEN_ONCE):   # 手动放置 token 时补写标记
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
            os.chmod(_HTTP_TOKEN_FILE, 0o600)   # Windows 上可能失败，失败时忽略
        except OSError:
            pass
        with open(_HTTP_TOKEN_ONCE, "w", encoding="utf-8") as f:
            f.write(now_bj_str())
        return tok, ""
    except OSError as e:
        return "", f"token 读取/写入失败: {e}"


def _http_log(ip: str, method: str, path: str, code: int, reason: str = ""):
    """append-only 写入一条访问日志。所有响应路径都经 _reply 走到这里，每个请求恰好一条。"""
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
    """按 IP 限流：5 次/秒、60 次/分钟，超限返回 True。ThreadingHTTPServer 多线程，计数加锁。"""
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
        if len(_HTTP_RATE) > 1024:   # 限制表大小：清理 10 分钟内无请求的 IP
            for k in [k for k, v in _HTTP_RATE.items() if not v or now - v[-1] > 600.0]:
                _HTTP_RATE.pop(k, None)
        return False
