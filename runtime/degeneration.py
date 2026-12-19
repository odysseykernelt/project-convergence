# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""运行时退化监控（只记录，不调用模型）。三种退化形态（周期重复、无周期洗牌、短语池重排）可机械测量：复读率 rep、行词汇集中度 conc、MATTR(50)。
指标只落日志，不切断输出，也不参与任何打分；日志每行必带 len_tokens / len_bucket / seg_n / kind，flag 只看 rep 绝对值（>0.5 即标）。
分句按全角标点切分，英文句点只在后跟空白时切分，避免切碎小数与版本号。"""
import json
import os
import re
from collections import Counter

from runtime.config import DATA_ROOT
# 落盘目录：DATA_ROOT/logs（不在 agent_memory/ 下，不计入存储文件数量约束）
LOG_DIR = os.path.join(DATA_ROOT, "logs")

# ---------- 分句 ----------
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
    """重复 segment 的累计字符数除以全文字符数（Holtzman 2019 repetition 的 segment 级做法）。"""
    segs = segments(text)
    seen, hit = Counter(), 0
    for s in segs:
        seen[s] += 1
        if seen[s] > 1:
            hit += len(s)
    return hit / max(1, len(text or ""))


def concentration(segs) -> float:
    """平均每个 segment 出现的次数；无周期洗牌时周期为零，该值会显著升高。"""
    c = Counter(segs)
    return sum(c.values()) / len(c) if c else 1.0


def mattr(toks, window: int = 50) -> float:
    """移动平均类符比：固定窗口，使结果可跨文本长度比较（Covington & McFall 2010）。"""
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
    """估算 token 数：字符数乘 1.5，与 MEM_TOKEN_TRIGGER 使用同一估算标准，仅用于内部比较。"""
    return int(len(text or "") * 1.5)


def len_bucket(n: int) -> str:
    return "<50" if n < 50 else ("50-300" if n <= 300 else "300+")


def tool_repeat_flag(names) -> bool:
    """同一工具连续调用达到 3 次即判为工具循环信号。"""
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
    """一次算完所有指标：计算指标、写入日志文件并返回该指标字典，由调用方决定是否打日志。"""
    _LOG_SEQ[0] += 1
    m = compute_metrics(text, kind=kind,
                        call_id=f"{_LOG_SEQ[0]:06d}", tools=tools, recall_ids=recall_ids)
    log_metrics(m)
    return m


def summarize(m: dict) -> str:
    return (f"[退化监控] kind={m['kind']} bucket={m['len_bucket']} rep={m['rep']} "
            f"conc={m['conc']} mattr50={m['mattr50']} seg_n={m['seg_n']} "
            f"flag={m['flag']} tool_rep={m['tool_repeat_flag']}")


# ---------- 自测：分句用例与复读检测 ----------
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
