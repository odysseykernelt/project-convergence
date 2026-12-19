# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""memory_admission 准入策略测试：证据核对、准入裁决、可信/低信任判定，
以及准入收紧后的不变量（Agent 不能自报可信、派生记忆不进默认召回口径）。"""
import sys
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from runtime import memory_admission as ma  # noqa: E402


def _user_event(eid="ev-1", text="我周五要交稿"):
    return {"id": eid, "type": "message", "role": "user", "text": text}


class TestValidateEvidence(unittest.TestCase):
    def test_exact_quote_from_user_event_verifies(self):
        res = ma.validate_evidence(["ev-1"], "我周五要交稿", [_user_event()])
        self.assertTrue(res["ok"])
        self.assertEqual(res["quality"], ma.EVIDENCE_EXACT_USER_QUOTE)
        self.assertEqual(res["matched_refs"], ["ev-1"])

    def test_missing_ref_fails(self):
        res = ma.validate_evidence([], "我周五要交稿", [_user_event()])
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], ma.REASON_NO_EVIDENCE)

    def test_ref_not_in_session_fails(self):
        res = ma.validate_evidence(["ev-404"], "我周五要交稿", [_user_event()])
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], ma.REASON_EVIDENCE_MISSING)

    def test_agent_message_is_not_user_evidence(self):
        res = ma.validate_evidence(["ev-a"], "我周五要交稿",
                                   [{"id": "ev-a", "type": "message",
                                     "role": "assistant", "text": "我周五要交稿"}])
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], ma.REASON_EVIDENCE_NOT_USER)

    def test_paraphrase_never_auto_verifies(self):
        res = ma.validate_evidence(["ev-1"], "交稿是周五", [_user_event()],
                                   allow_paraphrase=True)
        self.assertFalse(res["ok"])
        self.assertEqual(res["quality"], ma.EVIDENCE_PARAPHRASE)


class TestDecideAdmission(unittest.TestCase):
    def test_verified_tidy_statement_auto_actives(self):
        ev = ma.validate_evidence(["ev-1"], "我周五要交稿", [_user_event()])
        out = ma.decide_admission(ma.ORIGIN_TIDY_USER_STATEMENT,
                                  author_role=ma.AUTHOR_TIDY,
                                  evidence_refs=["ev-1"], evidence_text="我周五要交稿",
                                  evidence=ev)
        self.assertEqual(out["status"], "active")
        self.assertEqual(out["admission_decision"], ma.DECISION_AUTO_ACTIVE)

    def test_agent_inference_stays_candidate(self):
        out = ma.decide_admission(ma.ORIGIN_AGENT_INFERENCE,
                                  author_role=ma.AUTHOR_ASSISTANT, evidence_refs=["ev-1"],
                                  evidence_text="我周五要交稿")
        self.assertEqual(out["status"], "candidate")
        self.assertEqual(out["admission_decision"], ma.DECISION_NEEDS_USER_APPROVAL)

    def test_secret_and_conflict_go_to_manual_review(self):
        out = ma.decide_admission(ma.ORIGIN_TIDY_USER_STATEMENT, secret_hit=1)
        self.assertEqual(out["status"], "candidate")
        self.assertEqual(out["admission_reason"], ma.REASON_SECRET_DETECTED)
        out2 = ma.decide_admission(ma.ORIGIN_TIDY_USER_STATEMENT, conflict_unresolved=True)
        self.assertEqual(out2["status"], "candidate")
        self.assertEqual(out2["admission_reason"], ma.REASON_CONFLICT_UNRESOLVED)

    def test_external_rejected_and_legacy_grandfathered(self):
        out = ma.decide_admission(ma.ORIGIN_EXTERNAL)
        self.assertEqual(out["status"], "rejected")
        out2 = ma.decide_admission(ma.ORIGIN_LEGACY)
        self.assertEqual(out2["admission_decision"], ma.DECISION_GRANDFATHERED)

    def test_strict_mode_forces_candidate(self):
        ev = ma.validate_evidence(["ev-1"], "我周五要交稿", [_user_event()])
        out = ma.decide_admission(ma.ORIGIN_TIDY_USER_STATEMENT,
                                  author_role=ma.AUTHOR_TIDY,
                                  evidence_refs=["ev-1"], evidence_text="我周五要交稿",
                                  evidence=ev, candidate_mode=True)
        self.assertEqual(out["status"], "candidate")
        self.assertEqual(out["admission_reason"], ma.REASON_STRICT_CANDIDATE_MODE)


class TestTrustInvariants(unittest.TestCase):
    def test_trusted_decisions_exclude_agent_settable_values(self):
        """model_derived_unverified 不能出现在可信集合里；
        user_explicit_save（旧版 Agent 自报值）也不再是可信决定。"""
        self.assertNotIn(ma.DECISION_MODEL_DERIVED_UNVERIFIED, ma.TRUSTED_DECISIONS)
        self.assertNotIn("user_explicit_save", ma.TRUSTED_DECISIONS)
        for d in ma.TRUSTED_DECISIONS:
            self.assertIn(d, tuple(ma.DECISIONS) + ("user_approved",))

    def test_is_trusted_entry(self):
        self.assertTrue(ma.is_trusted_entry({"admission_decision": ma.DECISION_AUTO_ACTIVE,
                                             "origin": ma.ORIGIN_TIDY_USER_STATEMENT}))
        self.assertFalse(ma.is_trusted_entry({}))  # 老条目无字段 → 保守不可信
        self.assertFalse(ma.is_trusted_entry({"admission_decision": "user_explicit_save"}))
        self.assertFalse(ma.is_trusted_entry(
            {"admission_decision": ma.DECISION_GRANDFATHERED,
             "origin": ma.ORIGIN_TIDY_USER_STATEMENT}))  # grandfather 必须配 legacy
        self.assertTrue(ma.is_trusted_entry({"admission_decision": "user_approved"}))

    def test_is_low_trust_entry(self):
        self.assertTrue(ma.is_low_trust_entry({"status": "derived"}))
        self.assertTrue(ma.is_low_trust_entry({"status": "candidate"}))
        self.assertTrue(ma.is_low_trust_entry({"status": "active", "needs_review": True}))
        self.assertFalse(ma.is_low_trust_entry({"status": "active"}))
        self.assertFalse(ma.is_low_trust_entry("not-a-dict"))

    def test_decide_summary_admission_matrix(self):
        # 无用户原话佐证时为低信任派生
        out = ma.decide_summary_admission()
        self.assertEqual(out["status"], "derived")
        self.assertEqual(out["admission_decision"], ma.DECISION_MODEL_DERIVED_UNVERIFIED)
        self.assertEqual(out["trust"], "low")
        self.assertTrue(out["derived"])
        self.assertFalse(out["needs_review"])
        # 有用户原话时为 active
        out = ma.decide_summary_admission(is_user_quote=True)
        self.assertEqual(out["status"], "active")
        self.assertEqual(out["evidence_quality"], ma.EVIDENCE_EXACT_USER_QUOTE)
        # persona scope：即使有原话也只到 candidate
        out = ma.decide_summary_admission(is_user_quote=True, persona_scope=True)
        self.assertEqual(out["status"], "candidate")
        self.assertTrue(out["needs_review"])
        # 冲突未决 / strict：派生条目也要进待审区
        out = ma.decide_summary_admission(conflict_unresolved=True)
        self.assertEqual(out["status"], "derived")
        self.assertTrue(out["needs_review"])
        out = ma.decide_summary_admission(is_user_quote=True, candidate_mode=True)
        self.assertEqual(out["status"], "candidate")
        # 敏感信息优先级最高
        out = ma.decide_summary_admission(is_user_quote=True, secret_hit=1)
        self.assertEqual(out["status"], "candidate")
        self.assertEqual(out["admission_reason"], ma.REASON_SECRET_DETECTED)

    def test_is_l3_eligible_excludes_low_trust(self):
        self.assertFalse(ma.is_l3_eligible({"status": "derived",
                                            "admission_decision": ma.DECISION_MODEL_DERIVED_UNVERIFIED}))
        self.assertFalse(ma.is_l3_eligible({"status": "active",
                                            "admission_decision": ma.DECISION_NEEDS_USER_APPROVAL}))
        self.assertFalse(ma.is_l3_eligible({
            "status": "active", "admission_decision": ma.DECISION_AUTO_ACTIVE,
            "origin": ma.ORIGIN_AGENT_SUMMARY,
            "evidence_quality": ma.EVIDENCE_EXACT_USER_QUOTE}))
        self.assertTrue(ma.is_l3_eligible({
            "status": "active", "admission_decision": ma.DECISION_AUTO_ACTIVE,
            "origin": ma.ORIGIN_TIDY_USER_STATEMENT,
            "evidence_quality": ma.EVIDENCE_EXACT_USER_QUOTE}))


class TestQuoteStrengthGate(unittest.TestCase):
    """D-6 引文强度门槛：证据核对只证「引文在用户消息里出现过」，
    不证「小结结论由引文支持」。过短/纯应答词/覆盖率过低的引文
    不自动 active，降级 candidate 转人工审（阈值见 ma.QUOTE_* 常量注释）。"""

    def test_stopword_acknowledgment_downgraded_to_candidate(self):
        # 命中停用词清单的应答词（含大小写变体）一律降为 candidate
        for q in ("好的", "可以", "嗯", "行", "是的", "对", "OK", "okay"):
            out = ma.decide_summary_admission(is_user_quote=True,
                                              quote_text=q, summary_text=q)
            self.assertEqual(out["status"], "candidate", q)
            self.assertEqual(out["admission_decision"], ma.DECISION_NEEDS_USER_APPROVAL, q)
            self.assertEqual(out["admission_reason"], ma.REASON_QUOTE_TOO_WEAK, q)
            self.assertTrue(out["needs_review"], q)
            self.assertEqual(out["evidence_quality"], ma.EVIDENCE_EXACT_USER_QUOTE, q)

    def test_stopword_composition_downgraded_even_if_long(self):
        # 停用词拼出来的「长」引文（去标点后 ≥ 阈值）同样按纯应答词降级
        out = ma.decide_summary_admission(is_user_quote=True,
                                          quote_text="好的，好的，可以嗯",
                                          summary_text="好的，好的，可以嗯")
        self.assertEqual(out["status"], "candidate")
        self.assertEqual(out["quote_strength"], "quote_stopword")

    def test_short_quote_downgraded_to_candidate(self):
        # 非停用词但去空白/标点后长度 < QUOTE_MIN_STRONG_CHARS
        out = ma.decide_summary_admission(is_user_quote=True,
                                          quote_text="周五交", summary_text="周五交")
        self.assertEqual(out["status"], "candidate")
        self.assertEqual(out["admission_reason"], ma.REASON_QUOTE_TOO_WEAK)
        self.assertEqual(out["quote_strength"], "quote_too_short")

    def test_punctuation_only_quote_downgraded(self):
        # 提供了引文文本但去空白/标点后为空（0 < 阈值）→ 按过短降级
        out = ma.decide_summary_admission(is_user_quote=True,
                                          quote_text="。。。", summary_text="。。。")
        self.assertEqual(out["status"], "candidate")
        self.assertEqual(out["quote_strength"], "quote_too_short")

    def test_normal_quote_still_active(self):
        # 空白折叠后长度 ≥ 阈值、非停用词、覆盖率 1.0 → 仍 active（唯一可信通道不收紧）
        q = "我周五要交稿，到时候提醒我"
        out = ma.decide_summary_admission(is_user_quote=True, quote_text=q, summary_text=q)
        self.assertEqual(out["status"], "active")
        self.assertEqual(out["admission_decision"], ma.DECISION_AUTO_ACTIVE)
        self.assertEqual(out["trust"], "high")
        self.assertEqual(out["quote_strength"], "strong")

    def test_low_coverage_downgraded_to_candidate(self):
        # 引文去空白标点后只有小结正文的两成不到 → 覆盖率过低，降级候选
        quote = "我周五要交稿到时候提醒我"  # 12 字
        summary = quote + "，此外 agent 还补写了一大段没有任何引文支撑的展开内容" * 3
        out = ma.decide_summary_admission(is_user_quote=True,
                                          quote_text=quote, summary_text=summary)
        self.assertEqual(out["status"], "candidate")
        self.assertEqual(out["quote_strength"], "quote_coverage_low")
        self.assertEqual(out["admission_reason"], ma.REASON_QUOTE_TOO_WEAK)

    def test_coverage_exactly_at_threshold_stays_active(self):
        # 覆盖率 == QUOTE_MIN_COVERAGE（12/60）不小于阈值 → 不降级（阈值语义是严格小于）
        quote = "一二三四五六七八九十十一"          # 12 字
        summary = "一二三四五六七八九十" * 6        # 60 字
        out = ma.decide_summary_admission(is_user_quote=True,
                                          quote_text=quote, summary_text=summary)
        self.assertEqual(out["status"], "active")

    def test_no_quote_text_keeps_legacy_active(self):
        # 未传引文文本（quote_text=None）时无法评估强度，保持 active
        out = ma.decide_summary_admission(is_user_quote=True)
        self.assertEqual(out["status"], "active")
        self.assertEqual(out["quote_strength"], "strong")

    def test_gate_priority_with_strict_mode(self):
        # strict（candidate_mode）先截停：原因码保持 strict_candidate_mode 不被弱引文覆盖
        out = ma.decide_summary_admission(is_user_quote=True, candidate_mode=True,
                                          quote_text="好的", summary_text="好的")
        self.assertEqual(out["status"], "candidate")
        self.assertEqual(out["admission_reason"], ma.REASON_STRICT_CANDIDATE_MODE)

    def test_quote_strength_unit(self):
        self.assertEqual(ma.quote_strength("好的")["grade"], "weak")
        # 过短判定优先于停用词判定：「OK！」归一化后只有 2 字
        self.assertEqual(ma.quote_strength("OK！")["grade"], "weak")
        self.assertEqual(ma.quote_strength("OK！")["reason"], "quote_too_short")
        self.assertEqual(ma.quote_strength("okayokay")["reason"], "quote_stopword")
        # 「好的可以」恰为 4 字（== 下限不触发过短），由纯停用词组成判定处理
        self.assertEqual(ma.quote_strength("好的，可以。")["reason"], "quote_stopword")
        # 4 字真原话（= 下限）不被误伤：对齐既有验收的最短 active 引文
        self.assertEqual(ma.quote_strength("证据原话")["grade"], "strong")
        # 含停用词字面但不纯由停用词组成的正常句子不误伤
        self.assertEqual(ma.quote_strength("核对行程安排")["grade"], "strong")
        self.assertEqual(ma.quote_strength(None)["reason"], "not_evaluable")
        self.assertEqual(ma.quote_strength(None)["grade"], "strong")


if __name__ == "__main__":
    unittest.main()
