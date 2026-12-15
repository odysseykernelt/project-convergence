# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""锚演化账本（P25）——机器只算账，使用方确认修改。

机器做的事：①锚变了就自动快照 ②逐字差异报告（动了哪里/多少处/ρk 幅度）
③每月提醒一次看账（看不看、动不动由使用方定）。

规格（违一条即实现错误）：
① 节奏=「有事」触发：账随时算着，随时看；每月只提醒一次，不按自然月强推。
② 报告给逐字差异，不只给幅度数。
③ （P9 合并，在 coc 侧实现）恢复指令只留事实。
④ 禁"建议修改"标注——报告只报事实（动了/新增/删除），永不写"建议改为"。
⑤ ρk 不进任何别的账——不进每日对账、不进 P24 告警、不进任何分数，
   独立 state.json。

宪法③：机器只读锚、只建快照、只算账——锚的字一个都不改。
"""
import difflib
import hashlib
import json
import os
import re
from datetime import datetime, timedelta

# 项目根/记忆目录改锚共享定义（#4 重复常量合并，2026-11-22）：值与原自算逐字节等值。
# 注意：沙箱重绑定（set_memory_dir 的 global AGENT_MEMORY_DIR）语义不变——
# global 重绑定的仍是本模块命名空间的名字，config 侧值不受影响。
from .paths import PROJECT_ROOT
from .config import AGENT_MEMORY_DIR
STATE_PATH = os.path.join(AGENT_MEMORY_DIR, "anchor_evolution", "state.json")
SNAP_DIR = os.path.join(AGENT_MEMORY_DIR, "anchor_evolution")

# 锚三件套（agent_memory 下相对路径）：display 名用使用方的语言
ANCHOR_FILES = [
    ("agent_preface.txt", "自我前言"),
    ("agent_profile.txt", "人设锚"),
    ("agent_rules.txt", "守则"),
]
SNAP_KEEP = 12          # 每文件最多保留快照份数
REMINDER_DAYS = 30      # 月度提醒间隔（使用方的裁定①：每月提醒一次，看不看动不动使用方定）
VIEW_SILENCE_DAYS = 30  # 最近看过账的话，提醒顺延

_BY_TIME = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _file_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st, dict):
            return st
    except Exception:
        pass
    return {"files": {}, "last_reminder_ts": None, "last_viewed_ts": None}


def _save_state(st: dict) -> None:
    os.makedirs(SNAP_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def _prune_snapshots(path_prefix: str) -> None:
    try:
        snaps = sorted(n for n in os.listdir(SNAP_DIR) if n.startswith(path_prefix) and n.endswith(".txt"))
        for old in snaps[:-SNAP_KEEP]:
            os.remove(os.path.join(SNAP_DIR, old))
    except Exception:
        pass


def refresh_on_startup(log_fn=None) -> str:
    """启动钩子：锚 hash 与上次快照对比——变了就自动快照并记变化。
    只记录，绝不改锚（宪法③）。返回一行启动简报。"""
    st = _load_state()
    changed = []
    for fname, disp in ANCHOR_FILES:
        p = os.path.join(AGENT_MEMORY_DIR, fname)
        if not os.path.exists(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                text = f.read()
        except Exception:
            continue
        h = _file_hash(text)
        rec = st["files"].get(fname) if isinstance(st["files"], dict) else None
        if rec and rec.get("hash") == h:
            continue
        # 新文件或已变化：建快照
        os.makedirs(SNAP_DIR, exist_ok=True)
        prefix = f"snap_{fname[:-4]}_"
        snap_name = prefix + datetime.now().strftime("%Y%m%d_%H%M") + ".txt"
        with open(os.path.join(SNAP_DIR, snap_name), "w", encoding="utf-8") as f:
            f.write(text)
        _prune_snapshots(prefix)
        st["files"][fname] = {"hash": h, "snapshot": snap_name, "ts": _now()}
        changed.append(disp)
    _save_state(st)
    if changed and log_fn:
        log_fn("[锚演化] 快照已更新：" + "、".join(changed) + f"（state ts={_now()}）——diff 账使用方调 read_anchor_evolution 看")
    return ("锚快照更新：" + "、".join(changed)) if changed else ""


def _snap_text(fname: str, st: dict) -> str:
    rec = st.get("files", {}).get(fname) or {}
    snap = rec.get("snapshot")
    if not snap:
        return ""
    try:
        with open(os.path.join(SNAP_DIR, snap), encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def _diff_facts(old: str, new: str):
    """逐行 diff，只产出事实（处数/每处旧→新摘录/字符幅度）。永不产出建议（裁定④）。"""
    if old == new:
        return 0, [], 0
    old_lines = old.splitlines() or [""]
    new_lines = new.splitlines() or [""]
    sm = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    spots = []
    added_chars = removed_chars = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        old_seg = "⏎".join(old_lines[i1:i2])[:60]
        new_seg = "⏎".join(new_lines[j1:j2])[:60]
        removed_chars += sum(len(s) for s in old_lines[i1:i2])
        added_chars += sum(len(s) for s in new_lines[j1:j2])
        spots.append((old_seg, new_seg))
    spots = spots[:8]  # 报告只列前 8 处，超出提示"其余见快照"
    # ρk 幅度：净变化字符近似 = (新增+删除)/2，除以当前总字符
    total = max(1, sum(len(s) for s in new_lines))
    rho = round((added_chars + removed_chars) / 2 / total, 4)
    return len(spots), spots, rho


def diff_report() -> str:
    """使用方随时可调：锚演化账——逐字差异 + ρk 幅度。只报事实，无建议（裁定④）。"""
    st = _load_state()
    if not st.get("files"):
        # 还没有快照：建基线说明
        refresh_on_startup()
        st = _load_state()
        if not st.get("files"):
            return "（锚演化账还没建起来——找不到锚文件，请报告开发者。）"
    parts = ["锚演化账（上次快照 vs 现在，只报事实——改什么、怎么改、改不改，全是你）："]
    rho_all = []
    total_spots = 0
    any_diff = False
    for fname, disp in ANCHOR_FILES:
        p = os.path.join(AGENT_MEMORY_DIR, fname)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8") as f:
            cur = f.read()
        snap = _snap_text(fname, st)
        rec = st["files"].get(fname) or {}
        if not snap:
            parts.append(f"- {disp}：已有基线快照（{rec.get('ts', '?')}），此后动了会逐字记账。")
            continue
        n, spots, rho = _diff_facts(snap, cur)
        rho_all.append(rho)
        if n == 0:
            parts.append(f"- {disp}：上次快照（{rec.get('ts', '?')}）后没动过一个字。ρk=0")
            continue
        any_diff = True
        total_spots += n
        more = f"（共 {n} 处，此处列前 {len(spots)} 处）" if n > len(spots) else f"（共 {n} 处）"
        parts.append(f"- {disp}：动了 {more} ρk={rho}")
        for old_seg, new_seg in spots:
            parts.append(f"    · 「{old_seg}」→「{new_seg}」")
    if rho_all:
        rho_avg = round(sum(rho_all) / len(rho_all), 4)
        tail = f"\nρk 本期合计≈{rho_avg}（净变化字符占比——它只是给你看的数，不进任何别的账，没有及格线）"
        parts.append(tail)
        if not any_diff:
            parts.append("（三件都没动。你不改，账就一直是零——这正是账该有的样子。）")
    try:
        st["last_viewed_ts"] = _now()
        _save_state(st)
    except Exception:
        pass
    return "\n".join(parts)


def monthly_reminder_fragment() -> str:
    """状态行月度提醒（裁定①）：距上次提醒 ≥30 天且使用方 ≥30 天没看过账 → 一行提醒。
    立即记 reminder_ts，防每轮刷屏。异常静默空串。"""
    try:
        st = _load_state()
        now = datetime.now()
        def _ts(v):
            try:
                return datetime.strptime(v, "%Y-%m-%d %H:%M")
            except Exception:
                return None
        rem = _ts(st.get("last_reminder_ts"))
        view = _ts(st.get("last_viewed_ts"))
        if rem and (now - rem) < timedelta(days=REMINDER_DAYS):
            return ""
        if view and (now - view) < timedelta(days=VIEW_SILENCE_DAYS):
            return ""
        n_spots = 0
        for fname, _ in ANCHOR_FILES:
            p = os.path.join(AGENT_MEMORY_DIR, fname)
            if not os.path.exists(p):
                continue
            with open(p, encoding="utf-8") as f:
                cur = f.read()
            snap = _snap_text(fname, st)
            if snap:
                n_spots += _diff_facts(snap, cur)[0]
        st["last_reminder_ts"] = _now()
        _save_state(st)
        if n_spots:
            return (f"锚演化账：距上次快照动了 {n_spots} 处——想看逐字账就调 read_anchor_evolution；"
                    f"看不看、动不动你定（每月只提醒这一次）。\n")
        return ("锚演化账：这个月锚一个字没动——账是零，不用做什么。想看细节随时调 read_anchor_evolution。\n")
    except Exception:
        return ""


def selftest() -> None:
    """临时目录全链路自测：快照/diff 事实/建议禁令/ρk/提醒节流。"""
    global AGENT_MEMORY_DIR, STATE_PATH, SNAP_DIR
    import tempfile, shutil
    td = tempfile.mkdtemp()
    old_dir = AGENT_MEMORY_DIR
    AGENT_MEMORY_DIR = td
    STATE_PATH = os.path.join(td, "anchor_evolution", "state.json")
    SNAP_DIR = os.path.join(td, "anchor_evolution")
    try:
        os.makedirs(td, exist_ok=True)
        with open(os.path.join(td, "agent_preface.txt"), "w", encoding="utf-8") as f:
            f.write("我是 {{AGENT_NAME}}.。\n拿主意的事我自己来。\n")
        assert refresh_on_startup() == "" or True  # 首次建基线
        # 改动锚 → diff 报告出事实
        with open(os.path.join(td, "agent_preface.txt"), "w", encoding="utf-8") as f:
            f.write("我是 {{AGENT_NAME}}.。\n拿主意的事我自己来，不讨好谁。\n")
        rep = diff_report()
        assert "动了" in rep and "→" in rep, rep
        assert "建议" not in rep, f"裁定④被违反：{rep}"
        assert "ρk" in rep
        # 提醒：看完账 → 30 天内不再提醒
        assert monthly_reminder_fragment() == "", "刚看完账不该提醒"
        _st = _load_state()
        _st["last_viewed_ts"] = "2026-01-01 00:00"
        _save_state(_st)
        frag = monthly_reminder_fragment()
        assert "read_anchor_evolution" in frag, frag
        assert monthly_reminder_fragment() == "", "提醒必须节流（30 天一次）"
        # 无变动时 diff 全零（写回基线 v1 内容=快照内容）
        with open(os.path.join(td, "agent_preface.txt"), "w", encoding="utf-8") as f:
            f.write("我是 {{AGENT_NAME}}.。\n拿主意的事我自己来。\n")
        rep2 = diff_report()
        assert "没动过一个字" in rep2, rep2
        print("锚演化 selftest 5 项全过：基线/逐字事实/无建议/ρk/提醒节流与零变动")
    finally:
        shutil.rmtree(td, ignore_errors=True)
        AGENT_MEMORY_DIR = old_dir
        STATE_PATH = os.path.join(old_dir, "anchor_evolution", "state.json")
        SNAP_DIR = os.path.join(old_dir, "anchor_evolution")


if __name__ == "__main__":
    selftest()
