# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""MemoryService：显式注入 MemoryContext，不绑定全局路径与单例。"""
import datetime
import hashlib
import json
import os
import re
import uuid

from . import memory_stores, memory_admission, persona
from .config import BJ_TZ

SERVICE_VERSION = "0.1.0"

_SCOPE_KINDS = ("session", "project", "persona")


def bj_now():
    """展示层统一的 Asia/Shanghai 时区：当前北京时间 datetime。存储 ts 由存储层以 UTC 生成。"""
    return datetime.datetime.now(BJ_TZ)


def bj_from_utc(ts):
    """UTC 时间戳或 ISO 字符串 → 北京时间 datetime（展示层统一 Asia/Shanghai，兼容无时区旧数据）。"""
    if isinstance(ts, datetime.datetime):
        dt = ts
    else:
        try:
            return datetime.datetime.fromtimestamp(float(ts), BJ_TZ)
        except (TypeError, ValueError):
            s = str(ts or "").strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BJ_TZ)
    return dt.astimezone(BJ_TZ)


class MemoryContext:
    """接入上下文：只做参数校验与保存，不做 I/O。"""

    def __init__(self, memory_root, data_root, scope_kind, scope_id, persona_id=""):
        for name, value in (
            ("memory_root", memory_root),
            ("data_root", data_root),
            ("scope_kind", scope_kind),
            ("scope_id", scope_id),
            ("persona_id", persona_id),
        ):
            if not isinstance(value, str):
                raise ValueError(f"{name} 必须是 str，实际为 {type(value).__name__}")
        if not memory_root or not os.path.isabs(memory_root):
            raise ValueError("memory_root 必须是非空绝对路径")
        if not data_root or not os.path.isabs(data_root):
            raise ValueError("data_root 必须是非空绝对路径")
        if scope_kind not in _SCOPE_KINDS:
            raise ValueError(
                f"scope_kind 必须是 {', '.join(_SCOPE_KINDS)} 之一，实际为 {scope_kind!r}"
            )
        if not scope_id:
            raise ValueError("scope_id 不能为空")
        self.memory_root = memory_root
        self.data_root = data_root
        self.scope_kind = scope_kind
        self.scope_id = scope_id
        self.persona_id = persona_id


class MemoryService:
    """依赖注入的 Memory 服务入口。"""

    def __init__(self, context):
        if not isinstance(context, MemoryContext):
            raise ValueError(f"context 必须是 MemoryContext，实际为 {type(context).__name__}")
        self.context = context

    def manifest(self):
        """按 README 契约返回 service / runtime / schema / registrySchema / policy。
        registrySchema 走 strict 读取（_registry_schema）：只有 registry.json 不存在
        才是 None；损坏或缺 schema 键直接抛错，不吞成 None。"""
        return {
            "service": SERVICE_VERSION,
            "runtime": memory_stores.RUNTIME_VERSION,
            "schema": memory_stores.SCHEMA_VERSION,
            "registrySchema": _registry_schema(self.context.memory_root),
            "policy": memory_admission.POLICY_VERSION,
        }

    def render_persona(self, text):
        return persona.render(text)

    # ---------- 记录/注入上下文（按 scope 库落盘） ----------

    def _scope(self):
        """解析当前 context 的 scope 库。session 直接拒绝（记录工具只支持 persona/project）。"""
        return resolve_scope(self.context.memory_root, self.context.scope_kind,
                             store_id=self.context.scope_id,
                             persona_id=self.context.persona_id)

    def _store_meta(self, record):
        return {"id": record.get("id"), "name": record.get("name")}

    def _envelope(self, record, **extra):
        env = {"scope": self.context.scope_kind, "store": self._store_meta(record)}
        env.update(extra)
        return env

    # ---------- 工具提示模板 ----------

    def tool_prompts(self):
        from . import tool_prompts as tp
        record, store_dir = self._scope()
        return self._envelope(record, tools=tp.list_tool_prompts(store_dir))

    def save_tool_prompt(self, tool, md=None, title=None, enabled=None):
        from . import tool_prompts as tp
        record, store_dir = self._scope()
        res = tp.save_tool_prompt(store_dir, tool, md=md, title=title, enabled=enabled)
        env = self._envelope(record, tool=res["tool"])
        if res.get("warning"):
            env["warning"] = res["warning"]
        return env

    def restore_tool_prompt(self, tool):
        from . import tool_prompts as tp
        record, store_dir = self._scope()
        res = tp.restore_tool_prompt(store_dir, tool)
        return self._envelope(record, tool=res["tool"])

    def tool_prompt_history(self, tool):
        from . import tool_prompts as tp
        record, store_dir = self._scope()
        res = tp.tool_prompt_history(store_dir, tool)
        return self._envelope(record, tool=res["tool"], versions=res["versions"])

    # ---------- 记录工具 ----------

    def record_note(self, text, date=None, slot=None):
        """随手记：向 scope 库的 qa_rolling.txt 追加一条带唯一 id 的手写日行；同日同时段
        的两次手记各自保留，不互相替换。返回 entry，含 date/slot/line/id/replaced。"""
        from . import diary
        record, store_dir = self._scope()
        os.makedirs(store_dir, exist_ok=True)
        rolling_path = os.path.join(store_dir, "qa_rolling.txt")
        res = diary.append_manual_line(rolling_path, text, date=date, slot=slot)
        entry = {"date": res["date"], "slot": res["slot"], "line": res["line"],
                 "id": res["id"], "replaced": res["replaced"]}
        return self._envelope(record, entry=entry)

    def read_notes(self, query="", part="all", limit=20):
        """读 scope 库手记（agent_notes.md 与索引），返回 entries/pinned/text。
        索引路径由文件推导，不触碰全局 NOTES_FILE。"""
        from . import notes
        record, store_dir = self._scope()
        data = notes.read_scope_notes(store_dir, query=query, part=part, limit=limit)
        return self._envelope(record, entries=data["entries"], pinned=data["pinned"],
                              text=data["text"])

    def annotate_note(self, text, ref="", line_no=None):
        """对 scope 库手记的指定条目追加 `> ` 批注行：优先按条目 id（ref）定位，其次按
        line_no。不触碰全局 NOTES_FILE。"""
        from . import notes
        record, store_dir = self._scope()
        message = notes.annotate_scope_note(store_dir, text, ref=ref, line_no=line_no)
        return self._envelope(record, message=message)

    def scope_notes_injection(self, query="", max_chars=4000):
        """scope 库手记注入串：pinned 条目全量 + 关键词命中的若干条；无内容返回空串。"""
        from . import notes
        record, store_dir = self._scope()
        text = notes.scope_notes_injection(store_dir, query=query, max_chars=max_chars)
        return self._envelope(record, text=text)

    def record_summary(self, content, keywords=None, topic="", session_id="", request_id=""):
        """小结：写入 scope 库 L2_long_term.json。准入由服务端裁决，调用方不能自报可信：

        - 内容规范化后是本 session（由 session_id 绑定）某条用户事件原文的子串 →
          才允许 active（用户原话摘录）；引文查询只在本 session 的 L0 内进行，跨 session 不采信。
        - 其余一律低信任派生：status=derived（默认 recall/inject 排除）、origin=agent_summary、
          trust=low、derived=true、admission_decision=model_derived_unverified，
          并记录 source_session_id/source_event_ids 供审计。
        - 命中密钥：脱敏后转 candidate 待人工审，不原样落盘；与既有可信条目冲突未决、
          persona scope、MEMORY_CANDIDATE_MODE=1、引文强度过弱（过短/纯应答词/覆盖率
          过低；引文核对只能证明「出现过」，不能证明结论由引文支持）→ 一律不自动 active。
        - request_id 幂等 + 内容指纹去重。
        """
        content = str(content or "").strip()
        if not content:
            raise ValueError("小结内容不能为空")
        if len(content) > 2000:
            raise ValueError("小结内容不能超过 2000 字")
        record, store_dir = self._scope()
        redacted, secret_hits = memory_stores.redact_secrets(content)
        if secret_hits:
            content = redacted
        kw = _normalize_keywords(keywords)
        thread = str(topic or "").strip()
        session_id = str(session_id or "").strip()
        request_id = str(request_id or "").strip()
        fingerprint = hashlib.sha256(
            (content.strip() + "\x00" + thread + "\x00" + " ".join(kw)).encode("utf-8")
        ).hexdigest()
        now = bj_now()
        store = memory_stores.MemoryStore(self.context.memory_root)
        candidate_mode = _candidate_mode()
        # 证据只在服务端核对：从本 session L0 中查找包含该内容的真实用户消息，
        # Agent 自报的“用户已保存/批准/同意”一律不予接受。
        # 证据查询在获取库锁之前进行：find_user_quote_event 内部也需要同一把锁。
        source_event_ids = []
        if session_id:
            # L0 证据读取失败必须暴露：L0 损坏或 IO 异常直接向上抛出（工具调用失败），
            # 不得转成 hit=None，避免把“读取失败”当成“无用户原话”而存为 derived。
            hit = store.find_user_quote_event(session_id, content)
            if hit and hit.get("id"):
                source_event_ids = [str(hit["id"])]
        is_user_quote = bool(source_event_ids)
        with memory_stores._StoreLock(self.context.memory_root):
            l2_path = os.path.join(store_dir, "L2_long_term.json")
            l2 = _read_json_list_strict(l2_path)
            for old in l2:
                if not isinstance(old, dict):
                    continue
                if request_id and old.get("request_id") == request_id:
                    return self._envelope(record, entry=dict(old), duplicate=True,
                                          message=_summary_message(old))
                if (old.get("fingerprint") == fingerprint
                        and old.get("status") not in ("rejected", "tombstone")):
                    return self._envelope(record, entry=dict(old), duplicate=True,
                                          message=_summary_message(old))
            conflict = _conflict_with_trusted(l2, thread, kw, content)
            # 引文强度条件：本路径中小结正文即引文（content 必须是用户事件原文
            # 的子串才判 is_user_quote），quote/summary 传同一份文本给
            # decide_summary_admission，由它按过短/纯应答词/覆盖率启发式降级。
            decision = memory_admission.decide_summary_admission(
                is_user_quote=is_user_quote, secret_hit=secret_hits,
                conflict_unresolved=conflict,
                persona_scope=(self.context.scope_kind == "persona"),
                candidate_mode=candidate_mode,
                quote_text=content, summary_text=content)
            entry = {
                "id": "self-" + uuid.uuid4().hex[:10],
                "date": now.strftime("%Y-%m-%d"),
                "content": content,
                "keywords": kw,
                "thread_id": thread,
                "status": decision["status"],
                "origin": memory_admission.ORIGIN_AGENT_SUMMARY,
                "author_role": "assistant",
                "created_at": memory_stores.utc_now_iso(),
                "created_at_precision": "second",
                "author": "agent",
                "source": {"kind": "record_tool", "tool": "summary",
                           "session_id": session_id},
                "evidence_quality": decision["evidence_quality"],
                "admission_decision": decision["admission_decision"],
                "admission_reason": decision["admission_reason"],
                "admission_policy_version": memory_admission.POLICY_VERSION,
                "trust": decision["trust"],
                "derived": decision["derived"],
                "needs_review": decision["needs_review"],
                "source_session_id": session_id,
                "source_event_ids": source_event_ids,
                "evidence_refs": list(source_event_ids),
                "request_id": request_id,
                "fingerprint": fingerprint,
                "redacted": secret_hits,
            }
            _append_json_list(l2_path, entry)
        return self._envelope(record, entry=entry, message=_summary_message(entry))

    def record_notebook(self, content, summary="", keywords=None,
                        entry_type="", source="self", citation="", pinned=False):
        """长期笔记：写入 scope 库的 agent_notes.md（复用 write_note 的校验与写入逻辑）。
        pinned 透传到索引条目（固定条目每轮注入）。失败时以 notes 的报文抛 ValueError。"""
        content = str(content or "").strip()
        if not content:
            raise ValueError("笔记内容不能为空")
        if len(content) > 400:
            raise ValueError("笔记内容不能超过 400 字")
        from . import notes
        record, store_dir = self._scope()
        os.makedirs(store_dir, exist_ok=True)
        notes_path = os.path.join(store_dir, "agent_notes.md")
        res = notes.append_note_to(notes_path, content, summary=summary,
                                   keywords=keywords, entry_type=entry_type,
                                   source=source, citation=citation, pinned=bool(pinned))
        if not res.get("ok"):
            raise ValueError(res.get("message") or "笔记写入失败")
        entry = {"summary": str(summary or "").strip() or content[:80],
                 "line": res.get("start_line"), "indexed": res.get("indexed"),
                 "id": res.get("id"), "pinned": bool(pinned),
                 "message": res.get("message")}
        return self._envelope(record, entry=entry)

    # ---------- 锚提案（模板归 tool_prompts，锚正文落 scope 库 anchors/） ----------

    def record_anchor_proposal(self, kind, content, reason="", request_id=""):
        from . import tool_prompts as tp
        record, store_dir = self._scope()
        proposal = tp.add_anchor_proposal(store_dir, kind, content,
                                          scope=self.context.scope_kind,
                                          reason=reason, request_id=request_id)
        return self._envelope(record, proposal={"id": proposal["id"],
                                                "kind": proposal["kind"],
                                                "status": proposal["status"]})

    def anchor_proposals(self, status=None):
        from . import tool_prompts as tp
        record, store_dir = self._scope()
        return self._envelope(record, proposals=tp.list_anchor_proposals(store_dir, status=status))

    def decide_anchor_proposal(self, proposal_id, decision):
        from . import tool_prompts as tp
        record, store_dir = self._scope()
        proposal = tp.decide_anchor_proposal(store_dir, proposal_id, decision)
        return self._envelope(record, proposal=proposal)

    # ---------- 时间树 ----------

    def _timeline_paths(self):
        """返回 (l0_path, rolling_path)。scope 库没有 L0 时 l0_path 为空串，此时只用 rolling。"""
        _, store_dir = self._scope()
        l0_path = os.path.join(store_dir, "L0_events.jsonl")
        if not os.path.exists(l0_path):
            l0_path = ""
        return l0_path, os.path.join(store_dir, "qa_rolling.txt")

    def timeline_skeleton(self, today=None):
        from . import ledger_anchor
        l0_path, rolling_path = self._timeline_paths()
        return self._timeline_env(
            ledger_anchor.timeline_skeleton(l0_path, rolling_path, today=today))

    def _timeline_env(self, text):
        record, _ = self._scope()
        return self._envelope(record, text=text)

    def timeline_month(self, month=None):
        from . import ledger_anchor
        l0_path, rolling_path = self._timeline_paths()
        return self._timeline_env(
            ledger_anchor.timeline_month_detail(l0_path, rolling_path, month or ""))

    def search_timeline(self, query, start=None, end=None, limit=20):
        from . import ledger_anchor
        l0_path, rolling_path = self._timeline_paths()
        return self._timeline_env(
            ledger_anchor.search_timeline(l0_path, rolling_path, query,
                                          start=start, end=end, limit=limit))


# ---------- scope 解析与记录工具的模块级辅助 ----------

_RECORD_SCOPES = ("persona", "project")


def resolve_scope(memory_root, scope_kind, store_id="", persona_id=""):
    """把 (scope, persona_id/store_id) 解析成已存在的 scope 库。返回 (record, store_dir)。

    非法输入按以下规则抛 ValueError：
      - scope="session" → "记录工具只支持 persona / project 两个 scope"；
      - 其他非法 scope → "scope 只能是 persona 或 project"；
      - store_id 给了但不存在或 kind 不匹配 → "找不到对应的人格/项目记忆库：<store_id>"；
      - project 未给 store_id：不能按 records 顺序猜库 →
        "缺少项目记忆库 store_id/当前会话未绑定项目"；
      - persona 未给 store_id：persona_id 按 id 或 name 匹配（唯一才采用），找不到 →
        "找不到人格记忆库：<persona_id>"；persona_id 也未给时，0 库 →
        "还没有人格记忆库"，1 库直接使用（唯一库不存在选择歧义），多库 →
        "有多个人格记忆库，需要明确 persona_id"。
    """
    if scope_kind == "session":
        raise ValueError("记录工具只支持 persona / project 两个 scope")
    if scope_kind not in _RECORD_SCOPES:
        raise ValueError("scope 只能是 persona 或 project")
    store = memory_stores.MemoryStore(memory_root)
    store_id = str(store_id or "").strip()
    persona_id = str(persona_id or "").strip()
    records = store.list_stores(scope_kind)
    if store_id:
        for rec in records:
            if rec.get("id") == store_id:
                return rec, store._store_dir(rec)
        kind_name = "人格" if scope_kind == "persona" else "项目"
        raise ValueError("找不到对应的%s记忆库：%s" % (kind_name, store_id))
    if scope_kind == "project":
        raise ValueError("缺少项目记忆库 store_id/当前会话未绑定项目")
    if persona_id:
        hits = [r for r in records
                if r.get("id") == persona_id
                or str(r.get("name") or "").casefold() == persona_id.casefold()]
        if len(hits) != 1:
            raise ValueError("找不到人格记忆库：%s" % persona_id)
        rec = hits[0]
        return rec, store._store_dir(rec)
    if not records:
        raise ValueError("还没有人格记忆库")
    if len(records) > 1:
        raise ValueError("有多个人格记忆库，需要明确 persona_id")
    rec = records[0]
    return rec, store._store_dir(rec)


def _normalize_keywords(keywords):
    """keywords 归一：list，或逗号/空格分隔的字符串 → 去空、去重后的列表。"""
    if isinstance(keywords, str):
        parts = re.split(r"[,，、\s]+", keywords)
    elif keywords:
        parts = [str(k) for k in keywords]
    else:
        parts = []
    out = []
    for p in parts:
        p = p.strip()
        if p and p not in out:
            out.append(p)
    return out


def _candidate_mode():
    """strict 模式开关：MEMORY_CANDIDATE_MODE=1 时全部写候选（与 bridge 判定一致）。

    取值必须经 tuning.get() 读 constraints.jsonl 中最后一次滑杆设置——.env/环境变量
    只提供默认值，面板与约束文件里的值优先。不能读 tuning.MEMORY_CANDIDATE_MODE
    模块属性：那是 import 时从 .env 绑定的快照，不随运行期设置变化。
    tuning 不可用或读取失败时回退环境变量解析（与 bridge._strict_mode 判定一致）。
    """
    try:
        from . import tuning
        return bool(int(tuning.get("MEMORY_CANDIDATE_MODE")))
    except Exception:
        raw = (os.environ.get("MEMORY_CANDIDATE_MODE") or "").strip().lower()
        return raw in ("1", "true", "yes", "on")


def _registry_schema(root):
    """实际 registry schema（strict）：只有 registry.json 不存在才返回 None。
    文件存在但 JSON 损坏、顶层不是对象或缺 schema 键 → 一律抛错，让
    manifest/版本兼容检查失败（fail closed），不把损坏的 registry 当成全新安装
    （registrySchema=None + ok:true）。"""
    fn = getattr(memory_stores, "read_registry_schema", None)
    if fn is not None:
        # 对外接口：不存在→None；损坏→MemoryCorruptError；非对象→ValueError。异常上抛。
        value = fn(root)
    else:
        value = _read_registry_schema_fallback(root)
    if value is None and os.path.isfile(os.path.join(os.fspath(root), "registry.json")):
        # 对外接口对「缺 schema 键」返回 None，这里升级为明确错误。
        raise ValueError(
            "registry.json 存在但缺少 schema 键，无法判定兼容性（fail closed）：%s"
            % root)
    return value


def _read_registry_schema_fallback(root):
    """memory_stores 没有 read_registry_schema 时的 strict 回退读取：不存在→None；
    损坏/非对象/缺 schema 键→抛错。"""
    path = os.path.join(os.fspath(root), "registry.json")
    try:
        with open(path, encoding="utf-8") as f:
            reg = json.load(f)
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(
            "registry.json 损坏，拒绝读取 schema（fail closed）：%s（%s）"
            % (path, str(exc)[:120]))
    if not isinstance(reg, dict):
        raise ValueError(
            "registry.json 结构无效（顶层不是对象，fail closed）：%s" % path)
    if "schema" not in reg:
        raise ValueError("registry.json 缺少 schema 键（fail closed）：%s" % path)
    return reg["schema"]


def _summary_message(entry):
    """工具结果文案：告知 Agent 该条写的是什么（派生记忆不等同于用户事实）。"""
    status = (entry or {}).get("status")
    if status == "active":
        return ("已作为用户原话记录（status=active）：内容与该会话里用户说的原话一致，"
                "可作为用户事实召回。")
    if status == "candidate":
        return ("已进入待审区（status=candidate / needs_review=true，原因：%s）："
                "需要用户在设置页批准后才会生效，此前不要当作用户事实引用。"
                % (entry or {}).get("admission_reason", ""))
    return ("已保存为派生记忆（status=derived / trust=low）：这是你（Agent）整理的小结，"
            "未对应到用户在会话里明确说过的原话；默认不注入、不被 recall 召回。"
            "不要把它当作用户确认过的事实引用；如需成为用户事实，请引用用户原话或等用户批准。")


def _conflict_with_trusted(l2, thread, keywords, content):
    """新内容是否与既有可信条目的主题或关键词重叠且内容不一致（冲突未决）。"""
    norm = " ".join(str(content or "").split())
    kw = set(keywords or [])
    for e in l2:
        if not isinstance(e, dict) or e.get("status") != "active":
            continue
        if not memory_admission.is_trusted_entry(e):
            continue
        old_thread = str(e.get("thread_id") or "").strip()
        overlap = bool(thread and old_thread and thread == old_thread) or bool(kw & set(e.get("keywords") or []))
        if not overlap:
            continue
        old = " ".join(str(e.get("content") or "").split())
        if norm and old and norm != old and norm not in old and old not in norm:
            return True
    return False


def _read_json_list_strict(path):
    """strict 读 JSON 列表：缺失返回 []；损坏或非 list 时保留原文件（另存 .corrupt-<8hex>
    副本作为旁证）并抛 ValueError，不重置为空列表再覆盖。"""
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        quarantine = path + ".corrupt-" + uuid.uuid4().hex[:8]
        try:
            import shutil
            shutil.copyfile(path, quarantine)
        except OSError:
            quarantine = ""
        raise ValueError(
            "记忆文件损坏，已拒绝写入并保留原件（隔离副本：%s）：%s（%s）。可用 recover 从 .bak 显式恢复。"
            % (quarantine or "原地", path, str(exc)[:120]))
    if not isinstance(data, list):
        raise ValueError(
            "记忆文件结构无效（不是列表），已拒绝写入并保留原件：%s" % path)
    return data


def _backup_existing_json(path):
    """替换前把上一份有效文件留成 .bak（写前留底，供 recover 显式恢复）。
    调用方（_append_json_list 等）已 strict 读过主文件，此刻它必为有效 JSON，
    因此 .bak 只保存有效内容；损坏文件在 _read_json_list_strict 中已隔离为
    .corrupt-<8hex>，不会走到这里覆盖 .bak。"""
    if not os.path.exists(path):
        return
    import shutil
    bak = path + ".bak"
    bak_tmp = bak + ".tmp-" + uuid.uuid4().hex[:8]
    try:
        shutil.copyfile(path, bak_tmp)
        os.replace(bak_tmp, bak)
    except OSError:
        try:
            os.unlink(bak_tmp)
        except OSError:
            pass


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp-" + uuid.uuid4().hex[:8]
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    try:
        _backup_existing_json(path)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _append_json_list(path, item):
    """strict 追加：文件损坏导致读取失败时抛错（不重置为空列表），写入前保留 .bak。"""
    data = _read_json_list_strict(path)
    data.append(item)
    _atomic_write_json(path, data)
    return data
