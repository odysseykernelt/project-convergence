# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.probe —— 梦境记录 / 房间心跳配额 / 提醒时间解析（纯数据与判定函数）。

自 coc_pc_napcat.py 机械搬移（S5b 批，2026-11-21），函数体逐行一致，仅新增顶部集中
import；常量 DREAM_*/SPACE_MSG_*/SPACE_HEARTBEAT_STATE 已迁 runtime/config.py。

留守 coc_pc_napcat.py 的相关函数（及原因）：
- parse 之外的全部提醒链路（add_reminder/_consult_overdue_reminder/reminder_loop）：
  reminders 列表被 coc 的 save_state/load_state 序列化，且发送依赖 OneBot；
- _mark_human_activity/_probe_note_reset_if_new_day：写 coc 核心可变全局
  （last_human_msg_ts/dream_*/ai_sleeping_until/probe_note_*，与 save_state、
  call_qa_private 共享同一命名空间）；
- _idle_probe_question：读 coc 活全局 last_human_msg_ts；
- _generate_dream/run_dream：依赖 coc 的 build_qa_prompt_with_memory、tiered_memory、
  MEM_DREAM_GAP_FACTOR、last_human_msg_ts、dream_next_ts；
- _probe_deliver/run_idle_probe/idle_probe_loop：OneBot 发送 + call_qa_private +
  napcat_ws + ep_player 联动；
- _capsule_open_day_allowance：唯一调用方 run_idle_probe 留守，且调本模块 _hb_state_load。
"""
import datetime
import json
import os
import re
import time

from .config import (
    BJ_TZ, DREAM_FILE, DREAM_NIGHT_END, DREAM_NIGHT_START,
    SPACE_HEARTBEAT_STATE, SPACE_MSG_DAILY_MAX, SPACE_MSG_MIN_GAP, SPACE_MSG_QUIET_END,
    SPACE_MSG_QUIET_START,
)          # BJ_TZ/DREAM_*/SPACE_MSG_*/SPACE_HEARTBEAT_STATE
from .logging_sec import log_msg
from .webfetch import now_bj_str
from .space import _space_atomic_write_text

# ========= 闹钟/提醒功能（标记解析）=========
REMINDER_RE = re.compile(r"[\[［]\s*提醒\s*[|｜]\s*([^|｜\]]+?)\s*[|｜]\s*([^\]］]+?)\s*[\]］]")


def parse_reminder_time(tstr):
    """解析提醒时间，返回带北京时间时区的datetime；无法解析返回None"""
    if not tstr:
        return None
    s = (tstr.replace("年", "-").replace("月", "-").replace("日", " ")
            .replace("/", "-").replace(".", "-"))
    s = re.sub(r"\s+", " ", s).strip().strip("-").strip()
    now = datetime.datetime.now(BJ_TZ).replace(tzinfo=None)
    # 1) 完整日期（可带时间）：2026-10-14 / 2026-10-14 08:00 / 2026-10-14 08:00:00
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(s, fmt)
            if "%H" not in fmt:
                dt = dt.replace(hour=9, minute=0)
            return dt.replace(tzinfo=BJ_TZ)
        except ValueError:
            continue
    # 2) 只有月-日（可带时间）：10-15 18:30 → 补当前年，已过则顺延一天
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(f"{now.year}-{s}", fmt)
            if "%H" not in fmt:
                dt = dt.replace(hour=9, minute=0)
            if dt <= now:
                dt = dt + datetime.timedelta(days=1)
            return dt.replace(tzinfo=BJ_TZ)
        except ValueError:
            continue
    # 3) 只有时:分：08:00 → 取今天该时刻，已过则顺延到明天
    try:
        hm = datetime.datetime.strptime(s, "%H:%M")
    except ValueError:
        return None
    dt = now.replace(hour=hm.hour, minute=hm.minute, second=0, microsecond=0)
    if dt <= now:
        dt = dt + datetime.timedelta(days=1)
    return dt.replace(tzinfo=BJ_TZ)


def extract_reminder_markers(text):
    """从AI回复中提取 [提醒|YYYY-MM-DD HH:MM|内容] 标记
    返回 (提醒列表[(datetime, 内容)], 去掉标记后的文本)"""
    if not text:
        return [], text
    found = []
    for m in REMINDER_RE.finditer(text):
        dt = parse_reminder_time(m.group(1))
        content = m.group(2).strip()
        if dt and content:
            found.append((dt, content))
    return found, REMINDER_RE.sub("", text).strip()


# ========= 房间心跳：主动说话配额状态（计数跨重启保留在 SPACE_HEARTBEAT_STATE）=========
def _hb_state_load() -> dict:
    default = {"date": "", "spoken": 0, "last_spoke_ts": 0.0, "capsule_day_spoken": ""}
    try:
        with open(SPACE_HEARTBEAT_STATE, "r", encoding="utf-8") as f:
            obj = json.load(f)
        if not isinstance(obj, dict):
            return dict(default)
        out = dict(default)
        for k in default:
            if k in obj:
                out[k] = obj[k]
        return out
    except Exception:
        return dict(default)


def _hb_state_save(st: dict):
    _space_atomic_write_text(SPACE_HEARTBEAT_STATE, json.dumps(st, ensure_ascii=False, indent=2))


def _hb_today() -> str:
    return datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d")


def _hb_in_quiet(now: datetime.datetime) -> bool:
    hm = now.hour * 60 + now.minute
    start = SPACE_MSG_QUIET_START[0] * 60 + SPACE_MSG_QUIET_START[1]
    end = SPACE_MSG_QUIET_END[0] * 60 + SPACE_MSG_QUIET_END[1]
    if start <= end:
        return start <= hm < end
    return hm >= start or hm < end


def _hb_quota() -> dict:
    """主动说话配额：每天 2 次、间隔 ≥2 小时、夜间静默。计数跨重启保留。"""
    st = _hb_state_load()
    if st.get("date") != _hb_today():
        st["date"] = _hb_today()
        st["spoken"] = 0
    remaining = max(0, SPACE_MSG_DAILY_MAX - int(st.get("spoken") or 0))
    gap_ok = (time.time() - float(st.get("last_spoke_ts") or 0)) >= SPACE_MSG_MIN_GAP
    quiet = _hb_in_quiet(datetime.datetime.now(BJ_TZ))
    reason = ""
    if remaining <= 0:
        reason = "今天的主动说话次数用完了"
    elif not gap_ok:
        reason = f"距离上次主动说话还不到 {SPACE_MSG_MIN_GAP // 3600} 小时"
    elif quiet:
        reason = "现在是夜间静默时段"
    return {"allowed": (remaining > 0 and gap_ok and not quiet),
            "remaining": remaining, "reason": reason, "state": st}


def _hb_mark_spoken():
    st = _hb_state_load()
    if st.get("date") != _hb_today():
        st["date"] = _hb_today()
        st["spoken"] = 0
    st["spoken"] = int(st.get("spoken") or 0) + 1
    st["last_spoke_ts"] = time.time()
    _hb_state_save(st)


def strip_time_marks(text):
    """去掉AI回复中可能泄露的时间标注/时间戳/来源标注（这些只给AI看，不发给用户）"""
    if not text:
        return text
    # 【…】/[…]/（…）形式的 时间/来源/发送者 标注
    text = re.sub(r"【\s*(时间|当前时间|发送者|来源)[:：][^】]*】", "", text)
    text = re.sub(r"[\[［]\s*(时间|当前时间|来源)[:：][^\]］]*[\]］]", "", text)
    text = re.sub(r"[（(]\s*(时间|当前时间)[:：][^）)]*[）)]", "", text)
    # 日期与时间片段（支持 2026-10-14 / 2026年10月14日 / 22:20:01）
    dt = r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?"
    tm = r"\d{1,2}:\d{2}(?::\d{2})?"
    # 方括号/圆括号包裹的 日期+时间 / 纯日期 / 纯时间
    text = re.sub(rf"[\[［（(]\s*(?:{dt}\s*(?:{tm})?|{tm})\s*[\]］）)]", "", text)
    # 裸写的 日期+时间（不含纯日期，避免误删正常的日聊内容）
    text = re.sub(rf"{dt}\s*{tm}", "", text)
    # 去掉换行/空行/行首空格：整条回复必须连续输出，句与句之间只用标点连接
    text = re.sub(r"[ \t\u3000]*[\r\n]+[ \t\u3000]*", "", text)
    return text.strip()


def _is_night_now() -> bool:
    """北京时间是否处于深夜时段"""
    h = datetime.datetime.now(BJ_TZ).hour
    if DREAM_NIGHT_START <= DREAM_NIGHT_END:
        return DREAM_NIGHT_START <= h < DREAM_NIGHT_END
    return h >= DREAM_NIGHT_START or h < DREAM_NIGHT_END


def append_dream(text: str) -> str:
    """把一段梦追加写入 dream1.txt（只追加、不覆盖，段间用 --- 分隔）"""
    text = strip_time_marks((text or "").strip())
    if not text:
        return ""
    with open(DREAM_FILE, "a", encoding="utf-8") as f:
        f.write(f"\n---\n[{now_bj_str()}]\n{text}\n")
    return text


def read_last_dream() -> str:
    """读取 dream1.txt 里最近一段梦（用于唤醒时注入上下文）"""
    try:
        if not os.path.exists(DREAM_FILE):
            return ""
        with open(DREAM_FILE, "r", encoding="utf-8") as f:
            raw = f.read()
        parts = [p.strip() for p in re.split(r"^---\s*$", raw, flags=re.M) if p.strip()]
        if not parts:
            return ""
        return strip_time_marks(parts[-1]).strip()
    except Exception:
        return ""


def _all_dreams() -> list:
    """返回 dream1.txt 里全部梦（已剥离时间戳），按时间先后排列"""
    try:
        if not os.path.exists(DREAM_FILE):
            return []
        with open(DREAM_FILE, "r", encoding="utf-8") as f:
            raw = f.read()
        parts = [strip_time_marks(p.strip()).strip() for p in re.split(r"^---\s*$", raw, flags=re.M) if p.strip()]
        return [p for p in parts if p]
    except Exception as e:
        log_msg(f"[读梦失败] {e}")
        return []


def read_dreams(recent: int = 0) -> str:
    """读取自己的梦（供 AI 调用 read_dream 工具）。recent>0 时只取最近 recent 段，否则返回全部。"""
    dreams = _all_dreams()
    if not dreams:
        return "（dream1.txt 目前还没有记录，你还没有做过梦）"
    total = len(dreams)
    if recent and recent > 0:
        dreams = dreams[-recent:]
        start = total - len(dreams) + 1
    else:
        start = 1
    lines = []
    for i, d in enumerate(dreams):
        lines.append(f"梦{start + i}：{d}")
    return "\n\n".join(lines)
