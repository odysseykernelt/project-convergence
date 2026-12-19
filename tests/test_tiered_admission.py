# -*- coding: utf-8 -*-
"""tiered.py 记忆准入测试：迁移、可见性、fail-closed。"""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import _tmp_paths  # noqa: E402

_tmp_paths.install_data_root()  # noqa: E402  须在导入 runtime 前执行：重定向数据根

from runtime import memory_admission as ma  # noqa: E402
from runtime import tiered  # noqa: E402

BASE = tempfile.mkdtemp(prefix="conv-tiered-admission-")  # 独占的 tempfile 目录，不写入仓库根


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


class TieredAdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        shutil.rmtree(BASE, ignore_errors=True)
        os.makedirs(BASE, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(BASE, ignore_errors=True)

    def _new_mem(self, name):
        d = os.path.join(BASE, name)
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d, exist_ok=True)
        return d, tiered.AsyncTieredMemory(d)

    def test_legacy_migration_preserves_id_content_status_and_is_idempotent(self):
        d, mem = self._new_mem("legacy")
        _write(os.path.join(d, "L2_long_term.json"), [
            {"id": "e1", "date": "2026-01-01", "content": "旧事实", "keywords": ["旧"], "status": "active"},
        ])
        _write(os.path.join(d, "L3_core.json"), {
            "identity": "旧人格", "tone": "", "rules": [],
            "facts": [{"id": "f1", "date": "2026-01-01", "content": "旧核心", "claim_type": "概括"}],
        })
        mem = tiered.AsyncTieredMemory(d)
        e = mem.l2_long_term[0]
        self.assertEqual((e["id"], e["content"], e["status"]), ("e1", "旧事实", "active"))
        self.assertEqual(e["origin"], ma.ORIGIN_LEGACY)
        self.assertEqual(e["admission_decision"], ma.DECISION_GRANDFATHERED)
        f = mem.l3_core["facts"][0]
        self.assertEqual((f["id"], f["content"]), ("f1", "旧核心"))
        self.assertEqual(f["admission_decision"], ma.DECISION_GRANDFATHERED)
        # 重新加载时不再次触发迁移，内容不变
        mem2 = tiered.AsyncTieredMemory(d)
        self.assertEqual(mem2._admission_migrated, {"l2": 0, "l3": 0})
        self.assertEqual(mem2.l2_long_term[0]["content"], "旧事实")

    def test_l3_visible_hides_inferred_and_pending_but_keeps_legacy(self):
        d, _ = self._new_mem("l3vis")
        mem = tiered.AsyncTieredMemory(d)
        legacy = {"content": "旧核心"}
        verified = {"content": "已验证", "origin": ma.ORIGIN_TIDY_USER_STATEMENT,
                    "author_role": ma.AUTHOR_TIDY, "evidence_quality": ma.EVIDENCE_EXACT_USER_QUOTE,
                    "evidence_refs": ["l0_1"], "admission_decision": ma.DECISION_AUTO_ACTIVE,
                    "claim_type": "概括"}
        inferred = {"content": "推断", "origin": ma.ORIGIN_AGENT_INFERENCE,
                    "author_role": ma.AUTHOR_TIDY, "evidence_quality": ma.EVIDENCE_UNVERIFIED,
                    "evidence_refs": [], "admission_decision": ma.DECISION_NEEDS_USER_APPROVAL,
                    "claim_type": "推断"}
        self.assertTrue(tiered._l3_fact_visible(legacy))
        self.assertTrue(tiered._l3_fact_visible(verified))
        self.assertFalse(tiered._l3_fact_visible(inferred))
        # _ensure_entry_fields：新格式缺 status 时按失败关闭置为待校验；旧格式补为 active
        new_entry = {"content": "新格式", "origin": ma.ORIGIN_AGENT_INFERENCE}
        old_entry = {"content": "旧格式"}
        mem._ensure_entry_fields(new_entry)
        mem._ensure_entry_fields(old_entry)
        self.assertEqual(new_entry["status"], tiered.ENTRY_STATUS_PENDING_VERIFY)
        self.assertEqual(old_entry["status"], tiered.ENTRY_STATUS_ACTIVE)

    def test_admission_decision_default_and_strict(self):
        src = [{"id": "l0_1", "role": "user", "type": "message", "text": "我下周三交论文"}]
        ev = ma.validate_evidence(["l0_1"], "我下周三交论文", src)
        self.assertTrue(ev["ok"])
        default = ma.decide_admission(origin=ma.ORIGIN_TIDY_USER_STATEMENT,
                                      author_role=ma.AUTHOR_TIDY, evidence_refs=["l0_1"],
                                      evidence_text="我下周三交论文", evidence=ev,
                                      active_status="active", candidate_status="pending_verify")
        self.assertEqual(default["status"], "active")
        strict = ma.decide_admission(origin=ma.ORIGIN_TIDY_USER_STATEMENT,
                                     author_role=ma.AUTHOR_TIDY, evidence_refs=["l0_1"],
                                     evidence_text="我下周三交论文", evidence=ev,
                                     candidate_mode=True,
                                     active_status="active", candidate_status="pending_verify")
        self.assertEqual(strict["status"], "pending_verify")
        # 引文与源文本不一致时不通过
        bad = ma.validate_evidence(["l0_1"], "我下个月交论文", src)
        self.assertFalse(bad["ok"])
        # 无证据时默认也不能为 active
        none = ma.decide_admission(origin=ma.ORIGIN_AGENT_INFERENCE,
                                   author_role=ma.AUTHOR_TIDY, evidence_refs=[],
                                   evidence_text="", evidence={"ok": False},
                                   active_status="active", candidate_status="pending_verify")
        self.assertEqual(none["status"], "pending_verify")


if __name__ == "__main__":
    unittest.main()
