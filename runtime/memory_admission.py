# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""记忆准入的纯逻辑层：无 I/O、无宿主依赖。

判定材料来源是否可信（classify_origin / validate_evidence），以及在该来源与现有证据下
应落成 active、candidate、pending_verify 还是 rejected（decide_admission）。宿主存储
（memory_stores 的 DSH 适配、tiered 的旧内核）只负责把返回字段写进条目，不重写判定规则。
所有字段值都是稳定的英文枚举，显示文案由前端提供。
"""
import re

POLICY_VERSION = "admission-20261216.2"

# ---------- 来源 ----------
ORIGIN_USER_EXPLICIT_SAVE = "user_explicit_save"
ORIGIN_TIDY_USER_STATEMENT = "tidy_user_statement"
ORIGIN_AGENT_INFERENCE = "agent_inference"
ORIGIN_AGENT_SUMMARY = "agent_summary"    # Agent 记录工具（record_summary）整理的小结
ORIGIN_EXTERNAL = "external"
ORIGIN_LEGACY = "legacy_unattributed"

ORIGINS = (
    ORIGIN_USER_EXPLICIT_SAVE,
    ORIGIN_TIDY_USER_STATEMENT,
    ORIGIN_AGENT_INFERENCE,
    ORIGIN_AGENT_SUMMARY,
    ORIGIN_EXTERNAL,
    ORIGIN_LEGACY,
)

# ---------- 作者角色 ----------
AUTHOR_USER = "user"
AUTHOR_ASSISTANT = "assistant"
AUTHOR_TIDY = "tidy"
AUTHOR_SYSTEM = "system"
AUTHOR_UNKNOWN = "unknown"

AUTHOR_ROLES = (AUTHOR_USER, AUTHOR_ASSISTANT, AUTHOR_TIDY, AUTHOR_SYSTEM, AUTHOR_UNKNOWN)

# ---------- 证据质量 ----------
EVIDENCE_EXPLICIT = "explicit"
EVIDENCE_EXACT_USER_QUOTE = "exact_user_quote"
EVIDENCE_PARAPHRASE = "paraphrase"
EVIDENCE_UNVERIFIED = "unverified"
EVIDENCE_LEGACY_UNKNOWN = "legacy_unknown"

# ---------- 准入决定 ----------
DECISION_AUTO_ACTIVE = "auto_active"
DECISION_NEEDS_USER_APPROVAL = "needs_user_approval"
DECISION_REJECTED = "rejected"
DECISION_GRANDFATHERED = "grandfathered"
# Agent 记录工具整理、且未对应到用户明确表达的条目：低信任派生，默认不召回/不注入。
# 该决定只能由服务端在核对 session L0 后写入，Agent 调用方无法自报。
DECISION_MODEL_DERIVED_UNVERIFIED = "model_derived_unverified"

DECISIONS = (
    DECISION_AUTO_ACTIVE,
    DECISION_NEEDS_USER_APPROVAL,
    DECISION_REJECTED,
    DECISION_GRANDFATHERED,
    DECISION_MODEL_DERIVED_UNVERIFIED,
)

# 只有这些决定可以以「已验证/已批准」身份进入默认召回。
# 不含 model_derived_unverified：Agent 不能自行设置任何可信决定。
# 用户的显式保存不在此列，走 DECISION_AUTO_ACTIVE（由服务端按来源判定）。
TRUSTED_DECISIONS = (
    DECISION_AUTO_ACTIVE,
    DECISION_GRANDFATHERED,
    "user_approved",          # 用户在前端点批准后写入
)

# ---------- 拒绝/待确认的原因码 ----------
REASON_EXPLICIT_USER_REQUEST = "explicit_user_request"
REASON_VERIFIED_USER_STATEMENT = "verified_user_statement"
REASON_NO_EVIDENCE = "no_evidence_ref"
REASON_EVIDENCE_MISSING = "evidence_event_missing"
REASON_EVIDENCE_NOT_USER = "evidence_role_not_user"
REASON_QUOTE_NOT_FOUND = "quote_not_found"
REASON_QUOTE_NOT_VERIFIED = "quote_not_verified"
REASON_PARAPHRASE_NOT_ALLOWED = "paraphrase_not_allowed"
REASON_SECRET_DETECTED = "secret_detected"
REASON_CONFLICT_UNRESOLVED = "conflict_unresolved"
REASON_AGENT_INFERENCE = "agent_inference"
REASON_EXTERNAL_SOURCE = "external_source"
REASON_STRICT_CANDIDATE_MODE = "strict_candidate_mode"
REASON_LEGACY_BACKFILL = "legacy_backfill"
REASON_MODEL_DERIVED = "model_summary_not_user_quote"      # 模型整理，未对应到用户明确表达
REASON_PERSONA_SCOPE_REVIEW = "persona_scope_needs_review"  # persona 库（人格核心/锚）需人工审
REASON_QUOTE_TOO_WEAK = "quote_too_weak"                   # 引文强度不足：过短、纯应答词或覆盖率过低

# ---------- 引文强度门槛 ----------
# 证据核对（validate_evidence / find_user_quote_event 的子串命中）只能证明
# 「这段引文在用户某条消息里出现过」，不证明小结的结论由这段引文支持。若把用户
# 的应答词（「好的」「可以」）当小结正文，子串核对必然通过，小结就会以
# auto_active 进入默认召回。下面的启发式把引文强度不足的小结降级为 candidate
# 转人工审。门槛只作用于 decide_summary_admission 的用户原话通道，不改变
# validate_evidence 的子串语义：tidy 路径（runtime/tiered.py）与宿主路径
# （runtime/memory_stores.remember_project）依赖该语义，既有判定不能动。
#
# 阈值理由：
# - QUOTE_MIN_STRONG_CHARS=4：既有用例用更短的真原话断言 active——
#   tests/test_round5_service.py 用 4 字「证据原话」、tests/test_memory_service.py
#   用 6 字「我周五要交稿」、tests/test_audit_round5.py 用 8 字「交稿日期定在周五」。
#   取下限 4 可同时满足全部既有约定。风险词（好的/可以/嗯/行/是的/对/ok/okay）
#   去标点后都 ≤2 字；纯停用词拼接（如「好的可以嗯」）另由组成判定处理，
#   不受长度下限影响。
# - QUOTE_MIN_COVERAGE=0.2：引文去空白标点后不足小结正文两成时，小结大部分
#   内容没有引文支撑，按原话直写会放大杜撰面，转候选人工审。
QUOTE_MIN_STRONG_CHARS = 4
QUOTE_MIN_COVERAGE = 0.2
QUOTE_STOPWORDS = ("好的", "可以", "嗯", "行", "是的", "对", "ok", "okay")
_QUOTE_STOPWORDS_CF = frozenset(w.casefold() for w in QUOTE_STOPWORDS)
# 长词先替换，避免「okay」先被「ok」替换成「ay」导致漏判
_QUOTE_STOPWORDS_ORDERED = tuple(sorted(_QUOTE_STOPWORDS_CF, key=len, reverse=True))

# \w 在 py3 str 上含 CJK/字母/数字：删掉的是空白、ASCII 与全角标点、符号、下划线
_WS_PUNCT_RE = re.compile(r"[\W_]+", re.UNICODE)


def _quote_core(text):
    """去掉空白与标点后的引文正文字符（中文/字母/数字保留，标点不参与计数）。"""
    return _WS_PUNCT_RE.sub("", str(text or ""))


def _is_pure_stopword(core):
    """引文去空白与标点后，把停用词反复剥离到不动点仍为空串 → 纯应答词
    （含停用词拼接，如「好的可以嗯」「OKOK」）。"""
    if not core:
        return False
    s = core.casefold()
    prev = None
    while prev != s:
        prev = s
        for w in _QUOTE_STOPWORDS_ORDERED:
            s = s.replace(w, "")
    return not s


def quote_strength(quote_text=None, summary_text=""):
    """引文强度启发式：返回 {"grade": "strong"|"weak", "reason": ...}。

    weak（命中任一，按顺序判定）：
      - 去空白与标点后长度 < QUOTE_MIN_STRONG_CHARS（含归一化后为空）→ "quote_too_short"；
      - 整段由停用词组成（含拼接，如「好的可以嗯」）→ "quote_stopword"；
      - 给了 summary_text 且 引文长度/小结正文长度 < QUOTE_MIN_COVERAGE
        → "quote_coverage_low"（引文只覆盖小结正文的一小部分，结论大多无引文支撑）。
    quote_text=None（未提供）→ 无法评估 → strong，保持只传 is_user_quote 时的既有行为；
    提供但归一化后为空（纯标点或空白）按过短处理（0 < QUOTE_MIN_STRONG_CHARS）。
    """
    if quote_text is None:
        return {"grade": "strong", "reason": "not_evaluable"}
    core = _quote_core(quote_text)
    if len(core) < QUOTE_MIN_STRONG_CHARS:
        return {"grade": "weak", "reason": "quote_too_short"}
    if _is_pure_stopword(core):
        return {"grade": "weak", "reason": "quote_stopword"}
    body = _quote_core(summary_text)
    if body and len(core) / len(body) < QUOTE_MIN_COVERAGE:
        return {"grade": "weak", "reason": "quote_coverage_low"}
    return {"grade": "strong", "reason": "ok"}


def classify_origin(author_role, explicit_user_request=False):
    """Map (author_role, explicit flag) to one of the ORIGINS values."""
    role = str(author_role or "").strip().lower()
    if role == AUTHOR_USER and explicit_user_request:
        return ORIGIN_USER_EXPLICIT_SAVE
    if role == AUTHOR_USER:
        return ORIGIN_AGENT_INFERENCE  # 用户说过但没明确「存下来」：仍需证据流程
    if role in (AUTHOR_TIDY,):
        return ORIGIN_TIDY_USER_STATEMENT
    if role in (AUTHOR_ASSISTANT, "agent", AUTHOR_SYSTEM):
        return ORIGIN_AGENT_INFERENCE
    if role in ("external", "web", "tool", "import"):
        return ORIGIN_EXTERNAL
    if role in ("", AUTHOR_UNKNOWN, "legacy"):
        return ORIGIN_LEGACY
    return ORIGIN_AGENT_INFERENCE


def _norm_text(text):
    return " ".join(str(text or "").split())


def validate_evidence(evidence_refs, evidence_text, source_events, allow_paraphrase=False):
    """Check an evidence claim against the session's source events.

    ``source_events`` is an iterable of dicts that have at least
    ``id``/``role``/``text`` (and optionally ``type``/``message_id``).
    Returns a dict: {ok, quality, reason, matched_refs}.

    A claim only verifies when *all* of these hold:
      - at least one evidence ref is given;
      - the referenced event exists in the source session;
      - the referenced event is a real user message (role == "user");
      - the evidence_text is an exact (whitespace-normalized) substring of that
        user message.
    A paraphrase can never auto-verify; it is returned with quality="paraphrase"
    and ok=False.
    """
    refs = [str(r).strip() for r in (evidence_refs or []) if str(r).strip()]
    quote = _norm_text(evidence_text)
    if not refs:
        return {"ok": False, "quality": EVIDENCE_UNVERIFIED, "reason": REASON_NO_EVIDENCE, "matched_refs": []}
    if not quote:
        return {"ok": False, "quality": EVIDENCE_UNVERIFIED, "reason": REASON_QUOTE_NOT_FOUND, "matched_refs": []}
    by_id = {}
    by_msg = {}
    for ev in source_events or []:
        if not isinstance(ev, dict):
            continue
        if ev.get("id"):
            by_id[str(ev["id"])] = ev
        if ev.get("message_id"):
            by_msg[str(ev["message_id"])] = ev
    matched = []
    saw_user = False
    saw_event = False
    for ref in refs:
        ev = by_id.get(ref) or by_msg.get(ref)
        if ev is None:
            continue
        saw_event = True
        etype = ev.get("type", "message")
        if etype != "message" or ev.get("role") != AUTHOR_USER:
            continue
        saw_user = True
        hay = _norm_text(ev.get("text") or ev.get("content") or "")
        if quote and quote in hay:
            matched.append(ref)
    if matched:
        return {"ok": True, "quality": EVIDENCE_EXACT_USER_QUOTE, "reason": "ok", "matched_refs": matched}
    if not saw_event:
        return {"ok": False, "quality": EVIDENCE_UNVERIFIED, "reason": REASON_EVIDENCE_MISSING, "matched_refs": []}
    if not saw_user:
        return {"ok": False, "quality": EVIDENCE_UNVERIFIED, "reason": REASON_EVIDENCE_NOT_USER, "matched_refs": []}
    if allow_paraphrase:
        return {"ok": False, "quality": EVIDENCE_PARAPHRASE, "reason": REASON_PARAPHRASE_NOT_ALLOWED, "matched_refs": []}
    return {"ok": False, "quality": EVIDENCE_UNVERIFIED, "reason": REASON_QUOTE_NOT_FOUND, "matched_refs": []}


def decide_admission(origin, author_role=AUTHOR_UNKNOWN, evidence_refs=None, evidence_text="",
                     evidence=None, secret_hit=0, conflict_unresolved=False,
                     explicit_user_request=False, candidate_mode=False,
                     active_status="active", candidate_status="candidate",
                     rejected_status="rejected", pending_status=None):
    """Return the admission decision plus the metadata to persist on an entry.

    Parameters mirror the spec; ``evidence`` may be a precomputed
    validate_evidence() result to avoid repeating the check. When omitted and
    origin suggests a tidy user statement, evidence is treated as unverified.
    ``candidate_mode`` (strict mode) forces every model-derived write into the
    candidate state, even when it would otherwise have auto-activated.
    """
    origin = str(origin or ORIGIN_LEGACY)
    role = str(author_role or AUTHOR_UNKNOWN)
    refs = [str(r).strip() for r in (evidence_refs or []) if str(r).strip()]
    quote = str(evidence_text or "")
    ev = evidence if isinstance(evidence, dict) else None
    if ev is not None:
        verified = bool(ev.get("ok"))
        quality = ev.get("quality") or EVIDENCE_UNVERIFIED
        reason = ev.get("reason") or ""
    else:
        verified = False
        quality = EVIDENCE_UNVERIFIED
        reason = ""

    def _out(status, decision, why, quality_value, evidence_quality_value):
        return {
            "status": status,
            "admission_decision": decision,
            "admission_reason": why,
            "evidence_quality": quality_value,
            "admission_policy_version": POLICY_VERSION,
            "origin": origin,
            "author_role": role,
            "evidence_refs": refs,
        }

    # 1) legacy：保留原 status，只补齐元数据，算已登记 grandfather。
    if origin == ORIGIN_LEGACY:
        return _out(active_status, DECISION_GRANDFATHERED, REASON_LEGACY_BACKFILL,
                    EVIDENCE_LEGACY_UNKNOWN, EVIDENCE_LEGACY_UNKNOWN)

    # 2) 外部来源：默认不进长期记忆、不进默认召回。
    if origin == ORIGIN_EXTERNAL:
        return _out(rejected_status, DECISION_REJECTED, REASON_EXTERNAL_SOURCE,
                    EVIDENCE_UNVERIFIED, EVIDENCE_UNVERIFIED)

    # 3) 敏感信息（脱敏后留痕）与未处理的冲突：转向人工确认。
    if secret_hit and int(secret_hit) > 0:
        return _out(candidate_status, DECISION_NEEDS_USER_APPROVAL, REASON_SECRET_DETECTED,
                    quality if quality else EVIDENCE_UNVERIFIED, EVIDENCE_EXPLICIT)
    if conflict_unresolved:
        return _out(candidate_status, DECISION_NEEDS_USER_APPROVAL, REASON_CONFLICT_UNRESOLVED,
                    quality if quality else EVIDENCE_UNVERIFIED, EVIDENCE_EXPLICIT)

    # 4) 用户明确保存（斜杠命令 / 设置页保存）：直接 active。
    if origin == ORIGIN_USER_EXPLICIT_SAVE:
        return _out(active_status, DECISION_AUTO_ACTIVE, REASON_EXPLICIT_USER_REQUEST,
                    EVIDENCE_EXPLICIT, EVIDENCE_EXPLICIT)

    # 5) tidy 提炼的用户原话：必须做过引文核对，且 quote 来自 role=user 的事件。
    if origin == ORIGIN_TIDY_USER_STATEMENT:
        if candidate_mode:
            return _out(candidate_status, DECISION_NEEDS_USER_APPROVAL, REASON_STRICT_CANDIDATE_MODE,
                        quality if verified else EVIDENCE_UNVERIFIED, EVIDENCE_EXPLICIT if verified else EVIDENCE_UNVERIFIED)
        if verified and quality == EVIDENCE_EXACT_USER_QUOTE:
            return _out(active_status, DECISION_AUTO_ACTIVE, REASON_VERIFIED_USER_STATEMENT,
                        EVIDENCE_EXACT_USER_QUOTE, EVIDENCE_EXPLICIT)
        why = reason or REASON_QUOTE_NOT_VERIFIED
        return _out(candidate_status, DECISION_NEEDS_USER_APPROVAL, why,
                    quality if quality else EVIDENCE_UNVERIFIED, EVIDENCE_UNVERIFIED)

    # 6) agent 推断 / 默认：只能做候选（strict 模式同样，只是原因码不同）。
    if origin == ORIGIN_AGENT_INFERENCE:
        why = REASON_STRICT_CANDIDATE_MODE if candidate_mode else REASON_AGENT_INFERENCE
        return _out(candidate_status, DECISION_NEEDS_USER_APPROVAL, why,
                    quality if verified else EVIDENCE_UNVERIFIED, EVIDENCE_UNVERIFIED)

    # 7) 未知 origin：fail-closed。
    return _out(candidate_status, DECISION_NEEDS_USER_APPROVAL, "unknown_origin",
                EVIDENCE_UNVERIFIED, EVIDENCE_UNVERIFIED)


def is_trusted_entry(entry):
    """True only for entries whose admission decision allows default recall."""
    if not isinstance(entry, dict):
        return False
    decision = entry.get("admission_decision")
    origin = entry.get("origin")
    # 未迁移的老条目没有这些字段——调用方应先跑迁移；这里保守判为不可信。
    if decision is None:
        return False
    if decision not in TRUSTED_DECISIONS:
        return False
    if decision == DECISION_GRANDFATHERED and origin != ORIGIN_LEGACY:
        return False
    return True


def is_low_trust_entry(entry):
    """低信任或待审条目：status 为 candidate/derived，或显式标记了 needs_review。
    设置页的批量待审区（derived_list）按此规则过滤。"""
    if not isinstance(entry, dict):
        return False
    return (entry.get("status") in ("candidate", "derived")
            or bool(entry.get("needs_review")))


def decide_summary_admission(is_user_quote=False, secret_hit=0, conflict_unresolved=False,
                             persona_scope=False, candidate_mode=False,
                             quote_text=None, summary_text=""):
    """Agent 记录工具（record_summary）的准入判定：由服务端裁决，调用方不能自报可信。

    规则：
      - 敏感内容 → candidate（脱敏后待人工审）；
      - 与既有可信条目冲突未决 → 用户原话降为 candidate，其余低信任派生，均置 needs_review；
      - persona scope（人格核心）→ 一律不自动 active，置 needs_review；
      - MEMORY_CANDIDATE_MODE=1（strict）→ 全部 candidate；
      - 内容规范化后是本 session 某条用户事件原文的子串 → active（唯一可信通道）；
      - 引文强度过弱（过短/纯应答词/覆盖率过低，见 quote_strength()）→ 不自动
        active，降级 candidate 转人工审（引文核对只能证明「出现过」，不能证明
        「结论由引文支持」）。quote_text=None（未提供引文文本）时跳过该门槛，
        保持旧调用方行为；
      - 其余一律低信任派生：status=derived / trust=low / derived=true，
        admission_decision=model_derived_unverified，默认 recall/inject 排除。

    返回 dict：{status, trust, derived, needs_review, admission_decision,
    admission_reason, evidence_quality[, quote_strength]}；quote_strength 只在
    走用户原话通道（is_user_quote=True 且未被前面分支截停）时给出，取值为
    quote_strength() 的 reason（弱因）或 "strong"，不影响既有字段。
    """
    if secret_hit and int(secret_hit) > 0:
        return {"status": "candidate", "trust": "low", "derived": True,
                "needs_review": True, "admission_decision": DECISION_NEEDS_USER_APPROVAL,
                "admission_reason": REASON_SECRET_DETECTED, "evidence_quality": EVIDENCE_UNVERIFIED}
    if conflict_unresolved:
        status = "candidate" if is_user_quote else "derived"
        return {"status": status, "trust": "low", "derived": not is_user_quote,
                "needs_review": True, "admission_decision": DECISION_NEEDS_USER_APPROVAL,
                "admission_reason": REASON_CONFLICT_UNRESOLVED,
                "evidence_quality": EVIDENCE_EXACT_USER_QUOTE if is_user_quote else EVIDENCE_UNVERIFIED}
    if persona_scope:
        status = "candidate" if is_user_quote else "derived"
        return {"status": status, "trust": "low", "derived": not is_user_quote,
                "needs_review": True, "admission_decision": DECISION_NEEDS_USER_APPROVAL,
                "admission_reason": REASON_PERSONA_SCOPE_REVIEW,
                "evidence_quality": EVIDENCE_EXACT_USER_QUOTE if is_user_quote else EVIDENCE_UNVERIFIED}
    if candidate_mode:
        return {"status": "candidate", "trust": "low", "derived": True,
                "needs_review": True, "admission_decision": DECISION_NEEDS_USER_APPROVAL,
                "admission_reason": REASON_STRICT_CANDIDATE_MODE,
                "evidence_quality": EVIDENCE_EXACT_USER_QUOTE if is_user_quote else EVIDENCE_UNVERIFIED}
    if is_user_quote:
        strength = quote_strength(quote_text, summary_text)
        if strength["grade"] != "strong":
            # 引文太弱（过短、纯应答词或覆盖率过低）时不自动 active，转候选人工审。
            # 内容确系用户原话（子串已核对），只是强度不足，故与 conflict/persona 的
            # 原话降级路径一致：derived=False + needs_review。
            return {"status": "candidate", "trust": "low", "derived": False,
                    "needs_review": True, "admission_decision": DECISION_NEEDS_USER_APPROVAL,
                    "admission_reason": REASON_QUOTE_TOO_WEAK,
                    "evidence_quality": EVIDENCE_EXACT_USER_QUOTE,
                    "quote_strength": strength["reason"]}
        return {"status": "active", "trust": "high", "derived": False,
                "needs_review": False, "admission_decision": DECISION_AUTO_ACTIVE,
                "admission_reason": REASON_VERIFIED_USER_STATEMENT,
                "evidence_quality": EVIDENCE_EXACT_USER_QUOTE,
                "quote_strength": "strong"}
    return {"status": "derived", "trust": "low", "derived": True,
            "needs_review": False, "admission_decision": DECISION_MODEL_DERIVED_UNVERIFIED,
            "admission_reason": REASON_MODEL_DERIVED, "evidence_quality": EVIDENCE_UNVERIFIED}


def is_l3_eligible(entry):
    """L3（每次固定注入的核心层）只收已批或显式保存的用户事实。"""
    if not isinstance(entry, dict):
        return False
    if entry.get("admission_decision") not in (DECISION_AUTO_ACTIVE, "user_approved"):
        return False
    if entry.get("origin") not in (ORIGIN_USER_EXPLICIT_SAVE, ORIGIN_TIDY_USER_STATEMENT):
        return False
    return entry.get("evidence_quality") in (EVIDENCE_EXPLICIT, EVIDENCE_EXACT_USER_QUOTE)
