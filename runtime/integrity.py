# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""记忆文件完整性校验（sha256 哈希链）与启动恢复提示。"""

import hashlib
import json
import os

from runtime.config import AGENT_MEMORY_DIR
from runtime.logging_sec import log_msg
from runtime.webfetch import now_bj_str
from runtime.common import _ctr

# _recovery_notice_prepare 需要读 SESSIONS_JSONL 取最后一条留档。该常量定义在 runtime.diary，
# 而 diary 已 import 本模块的 _integrity_seal_record，反向 import 会成环，故在此按同一表达式
# 本地定义一份只读副本；diary 侧定义仍是唯一定义点，两处取值恒等。
SESSIONS_JSONL = os.path.join(AGENT_MEMORY_DIR, "sessions.jsonl")

# ---------- 文件完整性哈希链 ----------
# L2/sessions 每次落盘计算整文件 SHA-256 链（上一链头 + 本次内容），链头写入日志；
# 文件在写入链记录后被改动时，下一次启动校验即告警。纯计算，不调用模型。
# 局限：integrity.json 只是旁证；改动者连它一起伪造则无法发现。覆盖的是误改、工具误写
# 与运行间隙的手改。逐行哈希链的完整方案留待后续迁移。
# 校验失败只告警、不拒绝启动（与 JSONL 尾行防护一致）；确认后按当前内容续链并计入 rebuild 计数。
INTEGRITY_FILE = os.path.join(AGENT_MEMORY_DIR, "integrity.json")
# 监视名单含 L3（人格核心）与 activity_trace：这两者被改动或被截断同样需要检测。
# 链记录写入位置在 _save_l3 / _save_activity_trace。
# agent_notes.md 暂不入链：写路径较多（annotate / write_note 等），改动面大，留待迁移统一处理。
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
    # 链状态文件自身也原子写：integrity.json 写坏会让 _integrity_load 静默返回 {}，
    # 下次启动把全部文件重新打 baseline，篡改痕迹被一次崩溃抹掉。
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
    """追加链记录：new_hash = sha256(prev + 当前文件字节)，prev 为该文件上一次记录的
    链头（首次封存时为空串基线）。
    persist=True（默认，供落盘点调用）：独立 load/save integrity.json，并按 log_head 追加
    链头日志行；persist=False（启动校验用）：只计算哈希不落盘，由调用方统一维护状态后
    一次性 save，避免外层旧状态覆盖。"""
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
    """启动校验：重算 sha256(哈希链头 + 当前内容) 并与封存值比对，不一致表示上次写入哈希链后
    文件被改动。只告警，不拒绝启动（由人工核对）；确认后按当前内容续链（integrity_rebuild 留痕）。"""
    st = _integrity_load()
    heads = []
    # 笔记索引文件在项目根、不在 agent_memory/ 下，故延迟 import 取其路径常量
    # （notes 顶层 import 本模块，模块级反向 import 会成环）；
    # os.path.join 对绝对路径返回其自身，链记录与校验逻辑无需改动。
    # 笔记正文（agent_notes.md）同样入链：只记录整文件哈希，不改动正文内容；
    # 变化只告警到部署者日志（log_msg → bot.log，不进每轮注入），确认后按当前内容续链。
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
            # 校验重算的前缀 = 写入链记录时的 prev（写入时 hash = sha256(prev+当时字节)）；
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


# ---------- 恢复指令 ----------
# 恢复行只陈述事实（上次断点、留档最后一条），不做人性化解读。
# 异常中断判定：上一次启动后没有写入关停记录（进程未走到 finally：被终止、崩溃或断电）。
_LAST_SHUTDOWN_FILE = os.path.join(AGENT_MEMORY_DIR, "last_shutdown.json")
_recovery_notice_text = ""
_recovery_rounds_left = 0


def _recovery_notice_prepare() -> None:
    """启动时生成恢复行（前 3 轮对话随状态行输出），并写入本次 boot 记录。失败留空，不阻断启动。"""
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
    """关停记录：在 finally 中写入 shutdown_ts，下次启动据此判断正常关停还是异常中断。"""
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
    """状态行的恢复段：启动后前 3 轮输出恢复行，之后不再输出。"""
    global _recovery_rounds_left
    if _recovery_rounds_left > 0 and _recovery_notice_text:
        _recovery_rounds_left -= 1
        return _recovery_notice_text
    return ""
