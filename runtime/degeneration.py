# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""运行时退化监控（记录型，零 LLM）—— runtime-degeneration-monitoring.md §4.1/§4.2 落码。

定位：P24 家族的运行侧急诊灯。三种退化形态（周期重复/无周期洗牌/短语池重排）在生成文本里
可机械测量：复读率 rep / 行词汇集中度 conc / MATTR(50)。先记录不切断；不进 L2（宪法①）、
不进任何分数（防 Goodhart）；第一版无告警，跑两周看分布再定阈值。

硬约束（验收条）：
- 每行日志必带 len_tokens / len_bucket / seg_n / kind，缺字段=实现失败；
- 短段不过滤：「好。/发。/好。」恰是头号退化形态（seg_n<4 但 rep>0.5 仍标 flag——
  报告 §3"seg_n<4 只记录不判定"与 §2.1"短段正是要抓的"矛盾，按评审修正：flag 看 rep 绝对值）；
- 分句两层切：全角标点 + 英文句点后跟空白（小数/版本号不被切碎）——8 条用例不过=分句废。
"""
import json
import os
import re
from collections import Counter

from runtime.config import DATA_ROOT
# 落盘目录：c:\AGENT\logs\（不是 agent_memory/，不算存储文件，不破"不加第 10 文件"冻结线）
LOG_DIR = os.path.join(DATA_ROOT, "logs")

# ===== 分句（报告 §2.1，8 条用例先跑 selftest）=====
_SEG_RE = re.compile(r"[^。！？!?…；;\n]+[。！？!?…；;]*")
_EN_SPLIT = re.compile(r"(?<=[.!?])\s+")
_TOK_RE = re.compile(r"[a-z]+|[\u4e00-\u9fff]")   # 英文整词 + 中文单字


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def segments(text: str):
    out = []
    for s in _SEG_RE.findall(text or ""):
        for part in _EN_SPLIT.split(s.strip()):
            part = _norm(part)
            if part:
                out.append(part)
    return out


def repetition_rate(text: str) -> float:
    """重复 segment 的累计字符 / 全文字符（Holtzman 2019 repetition % 的 segment 级做法）"""
    segs = segments(text)
    seen, hit = Counter(), 0
    for s in segs:
        seen[s] += 1
        if seen[s] > 1:
            hit += len(s)
    return hit / max(1, len(text or ""))


def concentration(segs) -> float:
    """平均每行重复几次——抓「无周期洗牌」的唯一手段（洗牌时周期为零，conc 飙到 4+）"""
    c = Counter(segs)
    return sum(c.values()) / len(c) if c else 1.0


def mattr(toks, window: int = 50) -> float:
    """移动平均类符比：窗口固定，跨文本长度可比（Covington & McFall 2010）"""
    toks = list(toks)
    if not toks:
        return 1.0
    if len(toks) <= window:
        return len(set(toks)) / len(toks)
    ratios = []
    for i in range(len(toks) - window + 1):
        ratios.append(len(set(toks[i:i + window])) / window)
    return sum(ratios) / len(ratios)


def len_tokens(text: str) -> int:
    """est 口径：字数×1.5，与 MEM_TOKEN_TRIGGER 同一把尺（内部可比，勿跨系统解读）"""
    return int(len(text or "") * 1.5)


def len_bucket(n: int) -> str:
    return "<50" if n < 50 else ("50-300" if n <= 300 else "300+")


def tool_repeat_flag(names) -> bool:
    """同工具连续调用 ≥3 次 = 工具循环信号（3.3.d 只管反复被拒，「反复成功调用」没人管）"""
    run, last = 1, None
    for n in names or []:
        if n == last:
            run += 1
            if run >= 3:
                return True
        else:
            run, last = 1, n
    return False


def compute_metrics(text: str, kind: str = "reply", call_id: str = "",
                    tools=None, recall_ids=None) -> dict:
    text = text or ""
    toks = _TOK_RE.findall(text.lower())
    segs = segments(text)
    n = len_tokens(text)
    rep = repetition_rate(text)
    m = {
        "t": _now_iso(),
        "call_id": call_id,
        "kind": kind,
        "len_tokens": n,
        "len_bucket": len_bucket(n),
        "rep": round(rep, 4),
        "conc": round(concentration(segs), 2),
        "mattr50": round(mattr(toks), 3),
        "seg_n": len(segs),
        # 条件判定：rep>0.5 无视 seg_n（短文本高复读是强信号，短文本低复读才是噪声）
        "flag": 1 if rep > 0.5 else 0,
        "tool_repeat_flag": 1 if tool_repeat_flag(tools) else 0,
        "tools": list(tools or []),
        # 召回 ids 先落原始数据，重合度统计后置离线算
        "recall_ids": list(recall_ids or []),
    }
    return m


_LOG_SEQ = [0]


def log_metrics(m: dict) -> str:
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, f"degeneration_{m['t'][:10].replace('-', '')}.jsonl")
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(m, ensure_ascii=False) + "\n")
    return path


def observe(text: str, kind: str = "reply", tools=None, recall_ids=None) -> dict:
    """统一入口：算指标 → 落日志 → 返回摘要（调用方打 log_msg）"""
    _LOG_SEQ[0] += 1
    m = compute_metrics(text, kind=kind,
                        call_id=f"{_LOG_SEQ[0]:06d}", tools=tools, recall_ids=recall_ids)
    log_metrics(m)
    return m


def summarize(m: dict) -> str:
    return (f"[退化监控] kind={m['kind']} bucket={m['len_bucket']} rep={m['rep']} "
            f"conc={m['conc']} mattr50={m['mattr50']} seg_n={m['seg_n']} "
            f"flag={m['flag']} tool_rep={m['tool_repeat_flag']}")


# ===== 自测：报告 §2.1 的 8 条分句用例 + 复读验收（没跑这几条就不算实现完）=====
_CASES = [
    ("好。发。好。", 3),
    ("这是一句没有标点的中文回复它很长很长", 1),
    ("Hello. How are you? 好的！", 3),
    ("我觉得……然后……就这样", 3),
    ("第一点；第二点；第三点", 3),
    ("他问：为什么？我说不知道！", 2),
    ("Call me. Call me. Call me.", 3),
    ("圆周率是 3.14，版本 1.4.0 不变", 1),
]


def selftest() -> bool:
    ok = True
    for text, want in _CASES:
        got = len(segments(text))
        tag = "OK" if got == want else "FAIL"
        if got != want:
            ok = False
        print(f"  [{tag}] 段数 {got}/{want}  {text[:24]!r}")
    r1 = repetition_rate("好。发。好。")
    r2 = repetition_rate("Call me. Call me. Call me.")
    c1 = concentration(segments(("同一句话换个位置。" * 8)))
    print(f"  [{'OK' if r1 > 0 else 'FAIL'}] 好。发。好。 rep={r1:.2f} >0")
    print(f"  [{'OK' if r2 > 0 else 'FAIL'}] Call me x3 rep={r2:.2f} >0")
    print(f"  [{'OK' if c1 > 4 else 'FAIL'}] 洗牌段 conc={c1:.2f} >4")
    if r1 <= 0 or r2 <= 0 or c1 <= 4:
        ok = False
    print(f"自测{'通过' if ok else '失败'}")
    return ok


def _now_iso():
    import datetime
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


if __name__ == "__main__":
    selftest()
