# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""审计用例：逐项验证小结准入与证据边界、损坏 L2 的保真、L0/L1 一致性、
tidy 回滚、project 缺 store_id、同槽位随手记、符号链接、时间线缓存与时区。

测试卫生：每次运行用 tempfile.mkdtemp 生成带唯一前缀的独立目录，只清理自己创建的目录。
运行：python -m pytest tests/test_audit_round5.py -q
"""
import asyncio
import glob
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import _tmp_paths  # noqa: E402

_tmp_paths.install_data_root()  # noqa: E402  必须在导入 runtime 之前执行，用于重定向数据根

from runtime import memory_service as service_mod  # noqa: E402
from runtime import memory_stores as ms  # noqa: E402
from runtime import notes as notes_mod  # noqa: E402
from runtime import ledger_anchor as ledger_mod  # noqa: E402
from runtime import tiered  # noqa: E402

# 每次运行使用独立临时目录（tempfile 保证全局唯一且不落在仓库内；由 tearDownClass 清理）
AUDIT_BASE = tempfile.mkdtemp(prefix="conv-audit5-py-")


def _l0_rows(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _chain_ok(rows):
    prev = ""
    for row in rows:
        if row.get("prev_hash") != prev or row.get("hash") != ms._chain_hash(row):
            return False
        prev = row["hash"]
    return True


class AuditCase(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(AUDIT_BASE, ignore_errors=True)

    def setUp(self):
        self.root = os.path.join(AUDIT_BASE, self._testMethodName)
        os.makedirs(self.root, exist_ok=True)
        self.store = ms.MemoryStore(self.root)
        self.workdir = os.path.join(self.root, "work", "alpha")
        os.makedirs(self.workdir, exist_ok=True)

    def _project_service(self):
        rec = self.store.bind_project(self.workdir)
        pid = rec["id"]
        ctx = service_mod.MemoryContext(self.root, self.root, "project", pid)
        return service_mod.MemoryService(ctx), pid

    def _l2_path(self, pid):
        return os.path.join(self.root, "stores", pid, "agent_memory", "L2_long_term.json")


# ---------- record_summary 证据边界 ----------
class TestP1_1SummaryEvidence(AuditCase):
    def test_no_user_quote_summary_is_derived_and_not_recalled(self):
        svc, pid = self._project_service()
        res = svc.record_summary("构建脚本用的是 gradle", keywords=["构建"])
        entry = res["entry"]
        # 没有用户原话时不允许进入 active，只能是 derived 且带准入标记
        self.assertEqual(entry["status"], "derived")
        self.assertTrue(entry.get("derived"))
        self.assertNotEqual(entry.get("admission_decision"), "user_explicit_save")
        # 默认 recall 不返回 derived 条目
        hits = self.store.recall_project(pid, query="gradle").get("entries", [])
        self.assertNotIn(entry["id"], [h["id"] for h in hits])
        # 注入文本中同样不含派生内容
        inj = self.store.build_injection(project_store_id=pid, query="gradle")
        self.assertNotIn("gradle", inj)

    def test_same_session_user_quote_earns_active(self):
        svc, pid = self._project_service()
        self.store.ensure_session("s-u")
        self.store.append_session_event(
            "s-u", {"type": "message", "role": "user", "text": "交稿日期定在周五"})
        res = svc.record_summary("交稿日期定在周五", keywords=["交稿"], session_id="s-u")
        self.assertEqual(res["entry"]["status"], "active")

    def test_agent_cannot_self_declare_trusted_decision(self):
        svc, pid = self._project_service()
        # Agent 无法自行声明 admission_decision / status，由服务端裁决覆盖
        res = svc.record_summary("模型自己说这是用户明确要求保存的", session_id="s-none")
        entry = res["entry"]
        self.assertEqual(entry["status"], "derived")
        self.assertNotEqual(entry.get("admission_decision"), "user_explicit_save")

    def test_secret_in_summary_is_redacted_and_not_active(self):
        svc, pid = self._project_service()
        secret = "sk-" + "B" * 32
        res = svc.record_summary("部署要用 " + secret)
        entry = res["entry"]
        self.assertNotEqual(entry["status"], "active")
        self.assertTrue(entry.get("needs_review"))
        with open(self._l2_path(pid), "r", encoding="utf-8") as f:
            self.assertNotIn("B" * 32, f.read())


# ---------- 损坏的 L2 不被清空覆盖 ----------
class TestP1_2CorruptL2(AuditCase):
    def test_corrupt_l2_rejected_original_kept_and_quarantined(self):
        svc, pid = self._project_service()
        l2_path = self._l2_path(pid)
        os.makedirs(os.path.dirname(l2_path), exist_ok=True)
        broken = '[{"id": "audit-old", "trunc'
        with open(l2_path, "w", encoding="utf-8") as f:
            f.write(broken)
        with self.assertRaises(ValueError):
            svc.record_summary("审计写入尝试")
        # 原文件内容逐字保留，未被清空或覆盖
        with open(l2_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), broken)
        # 存在隔离副本
        copies = glob.glob(l2_path + ".corrupt-*")
        self.assertTrue(copies)
        with open(copies[0], "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), broken)
        # 非 list 结构同样拒绝并保留原文件
        with open(l2_path, "w", encoding="utf-8") as f:
            json.dump({"not": "a list"}, f)
        with self.assertRaises(ValueError):
            svc.record_summary("再试一次")
        with open(l2_path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"not": "a list"})


# ---------- L0/L1 一致性与残缺行 ----------
class TestP1_5L0L1Consistency(AuditCase):
    def setUp(self):
        super().setUp()
        self.session = self.store.ensure_session("s1", cwd=self.workdir)["session"]
        self.sdir = self.store._store_dir(self.session)
        self.l0 = os.path.join(self.sdir, "L0_events.jsonl")
        self.l1 = os.path.join(self.sdir, "L1_working.json")

    def test_l1_failure_then_retry_repairs_without_duplicate_l0(self):
        self.store.record_message("s1", "user", "第一条", source_seq=1)
        real_write = ms._atomic_write_json

        def flaky(path, data):
            if str(path).endswith("L1_working.json"):
                raise OSError("审计模拟：L1 落盘失败")
            return real_write(path, data)

        with mock.patch.object(ms, "_atomic_write_json", flaky):
            with self.assertRaises(OSError):
                self.store.record_message("s1", "assistant", "第二条", source_seq=2)
        self.assertEqual(len(_l0_rows(self.l0)), 2)   # L0 已写入
        state = self.store.session_state("s1")
        self.assertEqual(len(state["messages"]), 1)   # L1 未写入
        # 重试时命中 L0 已有记录，补齐 L1 后返回 duplicate，L0 不重复写入
        out = self.store.record_message("s1", "assistant", "第二条", source_seq=2)
        self.assertTrue(out.get("duplicate"))
        self.assertTrue(out.get("l1Repaired"))
        self.assertEqual(len(_l0_rows(self.l0)), 2)
        self.assertTrue(_chain_ok(_l0_rows(self.l0)))
        self.assertEqual(self.store.session_state("s1")["messages"][-1]["text"], "第二条")

    def test_bad_jsonl_tail_quarantined_not_silently_skipped(self):
        for i in range(3):
            self.store.record_message("s1", "user", "m%d" % i, source_seq=i)
        with open(self.l0, "a", encoding="utf-8") as fh:
            fh.write('{"id": "ev-tail", "seq": 4, "type": "mess')
        out = self.store.recover()
        entry = next(r for r in out["report"] if r["file"].endswith("L0_events.jsonl"))
        self.assertEqual(entry["status"], "quarantined_trailing")
        self.assertTrue(entry.get("quarantined"))
        self.assertTrue(os.path.exists(entry["quarantined"]))
        self.assertEqual(len(_l0_rows(self.l0)), 3)
        self.assertTrue(_chain_ok(_l0_rows(self.l0)))


# ---------- tidy 写 L2 失败时回滚 L3、失败可见、重试结果一致 ----------
EVIDENCE = "我每周三要交论文初稿"
TIDY_REPLY = json.dumps({
    "长期记忆": [{"内容": "用户在准备每周三的论文初稿汇报", "关键词": ["论文"], "话题": "",
                "重要性": 0.6, "证据": EVIDENCE}],
    "核心新增": [{"内容": "用户每周三要交论文初稿", "证据": EVIDENCE}],
    "判断": "论文冲刺期", "想法": "下次主动问进度",
}, ensure_ascii=False)


def _fake_llm_post(payload, timeout=180):
    return {"choices": [{"message": {"content": TIDY_REPLY}}],
            "usage": {"total_tokens": 120}}


def _make_qa(n=46):
    qa = []
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        content = (EVIDENCE + " 第%d条请记住" % i) if (role == "user" and i < 12) \
            else ("第%d条填充文本，写长一点保证能凑足折叠预算额度。" % i)
        qa.append({"role": role, "content": content,
                   "ts": time.time() - (n - i) * 30, "event_id": "l0_t%02d" % i})
    return qa


class TestP1_6TidyRollback(AuditCase):
    def _tidy_env(self):
        tdir = os.path.join(AUDIT_BASE, "tidy-" + self._testMethodName)
        os.makedirs(tdir, exist_ok=True)
        mem = tiered.AsyncTieredMemory(tdir)
        qa = _make_qa()
        patches = [
            mock.patch.object(tiered, "get_qa_memory", lambda: qa),
            mock.patch.object(tiered, "llm_post", _fake_llm_post),
            mock.patch.object(tiered, "log_msg", lambda *a, **k: None),
            mock.patch.object(tiered, "_append_sessions_jsonl", lambda chunk: "sess-audit5"),
            mock.patch.object(tiered, "_upsert_qa_rolling", lambda *a, **k: None),
            mock.patch.object(tiered.ledger_anchor, "build_chunk_anchor", lambda *a, **k: None),
            mock.patch.object(tiered.degeneration, "observe", lambda *a, **k: None),
            mock.patch.object(tiered.tuning, "MEMORY_CANDIDATE_MODE", 0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return mem, qa

    def _disk(self, path, default=None):
        if not os.path.exists(path):
            return default
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_l2_save_failure_returns_failure_and_rolls_back(self):
        mem, qa = self._tidy_env()
        real_save_l2 = mem._save_l2
        mem._save_l2 = lambda: False   # 模拟 L2 写入失败
        try:
            ok = asyncio.run(mem.tidy_once("audit5"))
            self.assertFalse(ok)   # 返回失败而非部分成功
        finally:
            mem._save_l2 = real_save_l2
        # L3 磁盘与内存都不保留新值
        l3_disk = self._disk(mem.l3_path, {"facts": []})
        self.assertNotIn("每周三", json.dumps(l3_disk, ensure_ascii=False))
        self.assertNotIn("每周三", json.dumps(mem.l3_core, ensure_ascii=False))
        self.assertEqual(mem.l2_long_term, [])
        # L1 折叠消息未被提前移除
        self.assertEqual(len(qa), 46)
        # 事务文件已清理干净
        self.assertFalse(os.path.exists(os.path.join(mem.dir, "tidy_tx.json")))
        self.assertFalse(os.path.exists(os.path.join(mem.dir, "tidy_tx_l3_before.json")))

    def test_retry_after_failure_consistent(self):
        mem, qa = self._tidy_env()
        real_save_l2 = mem._save_l2
        mem._save_l2 = lambda: False
        asyncio.run(mem.tidy_once("audit5"))
        mem._save_l2 = real_save_l2
        ok = asyncio.run(mem.tidy_once("audit5"))
        self.assertTrue(ok)
        l2_disk = self._disk(mem.l2_path, [])
        self.assertEqual(len(l2_disk), 1)   # 单次 tidy 只产生一条长期记忆，无重复
        l3_disk = self._disk(mem.l3_path, {"facts": []})
        self.assertIn("每周三", json.dumps(l3_disk, ensure_ascii=False))


# ---------- 作用域解析、随手记写入、符号链接、时间线缓存与时区 ----------
class TestP2Misc(AuditCase):
    def test_p2_3_project_without_store_id_errors(self):
        # 没有任何 project 库且 store_id 为空时报错，不静默选中第一个库
        with self.assertRaises(ValueError) as cm:
            service_mod.resolve_scope(self.root, "project", store_id="")
        self.assertTrue(cm.exception)
        # 已有一个库但未传 store_id 时仍报错并提示缺少 store_id，不选中该唯一库
        self.store.bind_project(self.workdir)
        with self.assertRaises(ValueError) as cm2:
            service_mod.resolve_scope(self.root, "project", store_id="")
        self.assertIn("store_id", str(cm2.exception))
        # 显式传入 store_id 时正常解析
        rec = self.store.bind_project(self.workdir)
        got, _ = service_mod.resolve_scope(self.root, "project", store_id=rec["id"])
        self.assertEqual(got["id"], rec["id"])

    def test_p2_5_two_casual_notes_same_slot_both_kept(self):
        notes_path = os.path.join(self.root, "agent_notes.md")
        r1 = notes_mod.append_note_to(notes_path, "周五站会改到上午十点",
                                      summary="站会时间", keywords=["站会"], source="self")
        r2 = notes_mod.append_note_to(notes_path, "周三下午有评审会",
                                      summary="站会时间", keywords=["站会"], source="self")
        self.assertTrue(r1["ok"], r1)
        self.assertTrue(r2["ok"], r2)
        with open(notes_path, "r", encoding="utf-8") as f:
            body = f.read()
        self.assertIn("周五站会改到上午十点", body)
        self.assertIn("周三下午有评审会", body)
        self.assertNotEqual(r1["id"], r2["id"])

    def test_p2_7_symlink_md_outside_is_skipped(self):
        outside = os.path.join(AUDIT_BASE, "outside-" + self._testMethodName + ".md")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("目录外的机密内容绝不该被导入")
        folder = os.path.join(self.root, "persona-src")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "real.md"), "w", encoding="utf-8") as fh:
            fh.write("真实人格内容")
        link = os.path.join(folder, "evil.md")
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境不允许创建符号链接（Windows 需开发者模式/特权）")
        out = self.store.import_persona_dir(folder)
        self.assertEqual(out["files"], ["real.md"])
        skipped = {s["file"]: s["reason"] for s in out.get("skipped", [])}
        self.assertIn("evil.md", skipped)
        content = self.store.read_persona()["content"]
        self.assertIn("真实人格内容", content)
        self.assertNotIn("机密内容", content)

    def test_p2_8_timeline_cache_invalidated_by_same_day_append(self):
        session = self.store.ensure_session("s-tl", cwd=self.workdir)["session"]
        self.store.record_message("s-tl", "user", "时间线第一事件", source_seq=1)
        l0_path = os.path.join(self.store._store_dir(session), "L0_events.jsonl")
        rolling = os.path.join(self.root, "rolling.md")   # rolling 路径不存在时也必须可用
        sk1 = ledger_mod.timeline_skeleton(l0_path, rolling)
        # 同日追加一条 L0 后缓存必须失效，骨架能看到新事件
        self.store.record_message("s-tl", "assistant", "时间线第二事件", source_seq=2)
        sk2 = ledger_mod.timeline_skeleton(l0_path, rolling)
        self.assertIn("今天 L0：2 条", str(sk2), "同日 L0 追加后缓存未失效或未重算")
        self.assertNotEqual(str(sk1), str(sk2))

    def test_p2_9_utc_storage_beijing_display(self):
        # 存储侧：新事件的 ts 以 UTC 的 Z 结尾
        self.store.ensure_session("s-tz", cwd=self.workdir)
        self.store.record_message("s-tz", "user", "时区检查", source_seq=1)
        rows = _l0_rows(os.path.join(self.store._store_dir(
            self.store.ensure_session("s-tz", cwd=self.workdir)["session"]),
            "L0_events.jsonl"))
        self.assertRegex(rows[0]["ts"], r"Z$")
        # 展示侧：UTC 转北京时间（+8）结果一致
        import datetime
        utc_dt = datetime.datetime(2026, 1, 1, 4, 0, 0,
                                   tzinfo=datetime.timezone.utc)
        shown = service_mod.bj_from_utc(utc_dt)
        self.assertEqual((shown.hour, shown.day), (12, 1))
        # 以 Z 结尾的字符串形式同样转换正确
        shown2 = service_mod.bj_from_utc("2026-01-01T16:30:00Z")
        self.assertEqual((shown2.hour, shown2.day), (0, 2))


if __name__ == "__main__":
    unittest.main()
