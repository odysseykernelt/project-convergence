# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.integrity —— 记忆文件完整性哈希链（P20）+ P9 恢复指令（S9 拆分自 coc_pc_napcat.py，2026-11-21）。逻辑零改动，仅物理搬移。"""

import hashlib
import json
import os

from runtime.config import AGENT_MEMORY_DIR
from runtime.logging_sec import log_msg
from runtime.webfetch import now_bj_str
from runtime.common import _ctr

# S9 偏差修正（见拆分报告）：_recovery_notice_prepare 函数体逐字保留，其中要读 SESSIONS_JSONL
# （原文留档账本）取最后一条留档。该常量定义在 runtime.diary（M4 常量区），而 diary 已 import
# 本模块的 _integrity_seal_record——本模块反向 import diary 会成环，故按同表达式在此本地定义
# 一份（值恒等；diary 侧定义逐字不动、作为唯一定义点，本处仅为打破依赖环的只读副本）。
SESSIONS_JSONL = os.path.join(AGENT_MEMORY_DIR, "sessions.jsonl")

# =====================【P20 账本防手改——哈希链（轻量版）】=====================
# 方案 §3.2：L2/sessions 每次落盘算整文件 SHA-256 链（上轮链头 + 本轮内容），链头进日志；
# 文件在封链后被手改 → 下一轮启动校验即告警。纯机械零 LLM。
# 诚实边界（轻量版定位）：integrity.json 是旁证不是保险柜——手改者连它一起伪造则发现不了；
# 防的是"无意识误改/工具误写/运行间隙手改"，防篡改完整版（逐行哈希链）等 convergence M3a 迁移落。
# 对账失败降级为告警不拒启动（与 JSONL 尾行防护同哲学）；确认后按当前内容续链、rebuild 计数留痕。
INTEGRITY_FILE = os.path.join(AGENT_MEMORY_DIR, "integrity.json")
# A3（2026-11-20）：watch 扩容——L3（人格核心）/activity_trace 入链（此前只罩 L2+sessions，
# 最不该裸奔的 L3 被改/被截断无任何检测）。封链点在 _save_l3/_save_activity_trace。
# agent_notes.md 暂不入链：写路径多（annotate/write_note 等），全接封链改动面大，等 M3a 迁移统一做。
_INTEGRITY_WATCH = ("L2_long_term.json", "sessions.jsonl", "L3_core.json", "activity_trace.json")


def _integrity_load() -> dict:
    try:
        if os.path.exists(INTEGRITY_FILE):
            with open(INTEGRITY_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def _integrity_save(d: dict) -> None:
    # A1（2026-11-20）：链状态文件自身也原子写——integrity.json 半截会让 _integrity_load
    # 静默返回 {} → 下次启动全部文件重新打 baseline，链的"篡改可见"就被一次崩溃洗掉。
    try:
        tmp = INTEGRITY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, INTEGRITY_FILE)
    except OSError as e:
        print(f"[完整性] 链状态写入失败: {e}", flush=True)


def _integrity_seal_record(name: str, log_head: bool = True, persist: bool = True) -> str:
    """封链：new_hash = sha256(prev + 当前文件字节)，prev=该文件上一次封存链头（首封为空串基线）。
    persist=True（默认，供落盘点用）：独立 load/save integrity.json 并按 log_head 打链头行；
    persist=False（启动校验用）：只算哈希不落盘——调用方统一维护状态后一次性 save，防外层旧状态覆盖。"""
    p = os.path.join(AGENT_MEMORY_DIR, name)
    if not os.path.exists(p):
        return ""
    try:
        with open(p, "rb") as f:
            raw = f.read()
        if persist:
            st = _integrity_load()
            rec = st.get(name) if isinstance(st.get(name), dict) else {}
            prev = str(rec.get("hash") or "")
            h = hashlib.sha256(prev.encode("utf-8") + raw).hexdigest()
            st[name] = {"prev": prev, "hash": h, "ts": now_bj_str()}
            _integrity_save(st)
            _ctr("integrity_sealed")
            if log_head:
                log_msg(f"[完整性] {name} 封链 {h[:12]} (prev={prev[:12] or '基线'})")
            return h
        rec = _integrity_load().get(name)
        prev = str(rec.get("hash") or "") if isinstance(rec, dict) else ""
        return hashlib.sha256(prev.encode("utf-8") + raw).hexdigest()
    except Exception as e:
        print(f"[完整性] {name} 封链失败: {e}", flush=True)
        return ""


def _startup_integrity_check() -> None:
    """启动校验：重算 sha256(封存链头 + 当前内容) 与封存值比对，不符 = 上次封链后文件被改动。
    告警不拒启动（人工对账兜底），确认后按当前内容续链（integrity_rebuild 留痕）。"""
    st = _integrity_load()
    heads = []
    # 批 B（2026-11-30，§2.5①）：笔记索引入完整性检查圈——文件在项目根不在 agent_memory/，
    # 延迟 import 取单一来源路径（notes 顶层 import integrity，模块级反向 import 会成环）；
    # os.path.join 对绝对路径返回其自身，封链/校验逻辑零改动兼容。
    # 批 H（2026-12-12，§4.9①）：笔记正文（agent_notes.md）入圈——条件⑤落点：
    # 指纹只记机器的（整文件哈希链），正文一个字不替使用方动，改动只告警到开发者
    # （log_msg→bot.log，不进每轮注入），确认后按当前内容续链。
    _watch = list(_INTEGRITY_WATCH)
    try:
        from runtime.notes import NOTES_INDEX_FILE
        if NOTES_INDEX_FILE not in _watch:
            _watch.append(NOTES_INDEX_FILE)
    except Exception:
        pass  # notes 不可用时保持原名单（内核可独立）
    try:
        from runtime.notes import NOTES_FILE
        if NOTES_FILE not in _watch:
            _watch.append(NOTES_FILE)
    except Exception:
        pass
    for name in _watch:
        p = os.path.join(AGENT_MEMORY_DIR, name)
        if not os.path.exists(p):
            continue
        rec = st.get(name) if isinstance(st.get(name), dict) else {}
        if not rec.get("hash"):
            h = _integrity_seal_record(name, log_head=False, persist=False)   # 只算不写，外层统一 save
            if h:
                st[name] = {"prev": "", "hash": h, "ts": now_bj_str()}
            _ctr("integrity_baseline")
            if h:
                heads.append(f"{name}={h[:12]}(baseline)")
            continue
        try:
            with open(p, "rb") as f:
                raw = f.read()
            # 校验重算的前缀 = 封链时的 prev（封存时 hash = sha256(prev+当时字节)）；
            # 文件未动 → sha256(prev+现在字节) 仍等于封存 hash；动过 → 不等，告警。
            prev = str(rec.get("prev") or "")
            actual = hashlib.sha256(prev.encode("utf-8") + raw).hexdigest()
            if actual == rec.get("hash"):
                heads.append(f"{name}={actual[:12]}")
            else:
                _ctr("integrity_mismatch")
                _ctr("integrity_rebuild")
                log_msg(f"[完整性] ⚠ {name} 在上次封链后被改动（封存 {str(rec.get('hash'))[:12]}，实际 {actual[:12]}）"
                        f"——未拒启动，已按当前内容续链；请人工核对是误改还是有意变更")
                st[name] = {"prev": prev, "hash": actual, "ts": now_bj_str()}
                heads.append(f"{name}={actual[:12]}(rebuild)")
        except Exception as e:
            print(f"[完整性] {name} 校验失败: {e}", flush=True)
    _integrity_save(st)
    if heads:
        log_msg("[完整性] 启动校验 " + " ".join(heads))


# =====================【P9 恢复指令（要留话，只留事实）】=====================
# "上次断在 X 点，账本最后一条是 Y"——不要机器替使用方报平安的口吻。
# 异常中断判定：上一次启动后没写过关停记录（进程没走到 finally——被杀/崩溃/断电）。
_LAST_SHUTDOWN_FILE = os.path.join(AGENT_MEMORY_DIR, "last_shutdown.json")
_recovery_notice_text = ""
_recovery_rounds_left = 0


def _recovery_notice_prepare() -> None:
    """启动时生成恢复行（前 3 轮对话随状态行带给角色），并落本次 boot 记录。失败留空不阻断。"""
    global _recovery_notice_text, _recovery_rounds_left
    try:
        prev = {}
        if os.path.exists(_LAST_SHUTDOWN_FILE):
            try:
                with open(_LAST_SHUTDOWN_FILE, encoding="utf-8") as f:
                    prev = json.load(f) or {}
            except Exception:
                prev = {}
        had_shutdown = bool(prev.get("shutdown_ts")) and str(prev.get("shutdown_ts")) >= str(prev.get("boot_ts", ""))
        how = "正常关停" if had_shutdown else "异常中断（进程没走到关停路径——被杀/崩溃/断电）"
        last_ts, last_peek = "?", ""
        try:
            with open(SESSIONS_JSONL, encoding="utf-8") as f:
                last_line = ""
                for ln in f:
                    ln = ln.strip()
                    if ln:
                        last_line = ln
            if last_line:
                d = json.loads(last_line)
                last_ts = str(d.get("archived_at") or "?")
                ents = d.get("entries") or []
                if ents:
                    last_peek = str(ents[-1].get("content", ""))[:40]
        except Exception:
            pass
        _recovery_notice_text = (f"上次运行：{how}。上次启动 {prev.get('boot_ts', '?')}，"
                                 f"关停记录 {prev.get('shutdown_ts') or '无'}。"
                                 f"账本最后一条留档：{last_ts}「{last_peek}」。\n")
        _recovery_rounds_left = 3
        with open(_LAST_SHUTDOWN_FILE, "w", encoding="utf-8") as f:
            json.dump({"boot_ts": now_bj_str(), "shutdown_ts": ""}, f, ensure_ascii=False)
        log_msg(f"[恢复指令] 已就绪（前 3 轮随状态行）：{_recovery_notice_text.strip()[:80]}")
    except Exception as e:
        log_msg(f"[恢复指令] 准备失败（留空不阻断）: {e}")


def _write_shutdown_record() -> None:
    """关停留痕：finally 里写 shutdown_ts——下次启动据此判"正常关停 vs 异常中断"。"""
    try:
        st = {}
        if os.path.exists(_LAST_SHUTDOWN_FILE):
            try:
                with open(_LAST_SHUTDOWN_FILE, encoding="utf-8") as f:
                    st = json.load(f) or {}
            except Exception:
                st = {}
        st["shutdown_ts"] = now_bj_str()
        with open(_LAST_SHUTDOWN_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception:
        pass


def _recovery_notice_fragment() -> str:
    """状态行恢复段：启动后前 3 轮带恢复行，之后不再带（留一句就够）。"""
    global _recovery_rounds_left
    if _recovery_rounds_left > 0 and _recovery_notice_text:
        _recovery_rounds_left -= 1
        return _recovery_notice_text
    return ""
