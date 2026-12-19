# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
外部接口调用记录（source_ledger.jsonl）。

每次外部接口调用写一行 JSON，只追加，不覆盖，不自动清理。
来源类型：vision（图片下载、本地 Ollama 视觉识别、云端视觉接口）、
game（文字游戏的模型调用与状态读写）。

单条记录字段：
  ts        北京时间字符串
  source    来源类型（vision / game）
  endpoint  接口路径（如 vision:ollama:/api/chat、game:action/advance）
  status    ok / fail
  http      HTTP 状态码（没有则 null）
  content   成功时的实际内容（截断）
  error     失败详情（截断）

用途：
  1. 失败时把明确的报错文本注入提示词，避免模型对空结果编造内容；
  2. 构建提示词时读取记录末尾的异常，作为上下文；
  3. stats_text() 统计各接口报错频次，已作为工具开放给模型查询。
"""

import os
import json
import threading
import datetime

try:
    from runtime.config import DATA_ROOT   # 经 runtime 使用时落在数据根目录
except ImportError:                        # 当独立脚本运行时落在脚本目录
    DATA_ROOT = os.path.dirname(os.path.abspath(__file__))
LEDGER_FILE = os.path.join(DATA_ROOT, "source_ledger.jsonl")

MAX_CONTENT = 600          # content 落盘截断
MAX_ERROR = 400            # error 落盘截断
_RECENT_LINES = 200        # 读取末尾异常时最多回看的行数
_STATS_LINES = 5000        # 统计时最多回看的行数

_lock = threading.Lock()


def _bj_now() -> str:
    """返回当前北京时间字符串，时间字段统一使用该格式。"""
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def record(source: str, endpoint: str, ok: bool, content: str = "",
           error: str = "", http_status=None) -> dict:
    """追加一条记录并返回该记录。写入失败时静默忽略，不向调用方抛异常。"""
    rec = {
        "ts": _bj_now(),
        "source": source,
        "endpoint": endpoint,
        "status": "ok" if ok else "fail",
        "http": http_status,
        "content": (content or "")[:MAX_CONTENT],
        "error": (error or "")[:MAX_ERROR],
    }
    try:
        with _lock:
            with open(LEDGER_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return rec


def _tail_lines(n: int) -> list:
    """读取文件末尾约 256KB 的最后 n 行，避免文件变长后每次全量读取。"""
    if not os.path.exists(LEDGER_FILE):
        return []
    try:
        with open(LEDGER_FILE, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            raw = f.read().decode("utf-8", "replace")
        lines = [ln for ln in raw.splitlines() if ln.strip()]
        return lines[-n:]
    except Exception:
        return []


def _parse(lines: list) -> list:
    out = []
    for ln in lines:
        try:
            d = json.loads(ln)
            if isinstance(d, dict):
                out.append(d)
        except Exception:
            continue          # 截断的首行直接跳过
    return out


def _within(rec: dict, minutes: int) -> bool:
    if not minutes or minutes <= 0:
        return True
    try:
        t = datetime.datetime.strptime(rec.get("ts", ""), "%Y-%m-%d %H:%M:%S")
    except Exception:
        return True
    now = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
    return (now - t).total_seconds() <= minutes * 60


def recent_errors(limit: int = 5, minutes: int = 120) -> list:
    """返回末尾的失败记录（默认最近 120 分钟、最多 5 条），供提示词注入使用。"""
    recs = _parse(_tail_lines(_RECENT_LINES))
    fails = [r for r in recs if r.get("status") == "fail" and _within(r, minutes)]
    return fails[-limit:]


def prompt_block(limit: int = 5) -> str:
    """返回提示词中「来源账本异常」段落的文本；无异常时也明确写出无失败记录。"""
    try:
        fails = recent_errors(limit=limit)
    except Exception:
        fails = []
    head = ("\n\n【来源账本·最近异常】（系统自动记录的外部接口调用流水，不是猜测。"
            "回答涉及图片识别、游戏状态、接口是否正常时，必须以这里为准；"
            "有失败就如实说明失败原因，禁止编造识别结果或假装游戏在正常推进。）\n")
    if not fails:
        return head + "最近 2 小时没有失败记录。\n"
    rows = []
    for r in fails:
        code = f" HTTP {r.get('http')}" if r.get("http") is not None else ""
        rows.append(f"- [{r.get('ts')}] {r.get('source')} / {r.get('endpoint')}{code}"
                    f" 失败：{r.get('error') or '（无详情）'}")
    return head + "\n".join(rows) + "\n"


def stats_text(minutes: int = 0) -> str:
    """按来源与接口统计调用次数和失败次数，返回可直接放入提示词的文本。"""
    recs = _parse(_tail_lines(_STATS_LINES))
    recs = [r for r in recs if _within(r, minutes)]
    if not recs:
        return "来源账本暂无记录。"
    agg = {}
    for r in recs:
        key = (r.get("source") or "?", r.get("endpoint") or "?")
        a = agg.setdefault(key, {"total": 0, "fail": 0, "last_fail": None,
                                 "last_error": "", "last_ts": ""})
        a["total"] += 1
        if r.get("status") == "fail":
            a["fail"] += 1
            a["last_fail"] = r.get("ts")
            a["last_error"] = r.get("error") or ""
        a["last_ts"] = r.get("ts") or a["last_ts"]
    win = f"最近 {minutes} 分钟" if minutes and minutes > 0 else "全部记录"
    rows = [f"来源账本统计（{win}，共 {len(recs)} 条调用）"]
    for (src, ep), a in sorted(agg.items(), key=lambda kv: (-kv[1]["fail"], kv[0][0])):
        rate = a["fail"] / a["total"] * 100 if a["total"] else 0.0
        row = f"- {src} / {ep}：{a['total']} 次，失败 {a['fail']}（{rate:.0f}%）"
        if a["last_fail"]:
            row += f"；最近失败 {a['last_fail']}：{a['last_error'][:120]}"
        rows.append(row)
    return "\n".join(rows)
