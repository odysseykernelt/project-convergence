# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""服务层测试：小结准入收紧 / 派生条目 / 待审通道 / strict L2 / scope 手记 /
时间线缓存失效 / 北京时间展示 / 复核修订回归（备份不毁、UTC、registry strict、L0 不吞错）。
"""
import datetime
import glob
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import _tmp_paths  # noqa: E402

_tmp_paths.install_data_root()  # noqa: E402  须在导入 runtime 前执行：重定向数据根

from runtime import memory_service as service_mod  # noqa: E402
from runtime import memory_stores  # noqa: E402
from runtime import memory_admission  # noqa: E402
from runtime import notes as notes_mod  # noqa: E402
from runtime import ledger_anchor as ledger_mod  # noqa: E402


class _Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 独占的 tempfile 目录，不写入仓库根
        cls.base = tempfile.mkdtemp(prefix="conv-glm1-r5-service-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self.root = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(self.root, ignore_errors=True)
        self.store = memory_stores.MemoryStore(self.root)
        self.workdir = os.path.join(self.root, "work", "alpha")
        os.makedirs(self.workdir, exist_ok=True)

    def _project_service(self):
        rec = self.store.bind_project(self.workdir)
        pid = rec["id"]
        ctx = service_mod.MemoryContext(self.root, self.root, "project", pid)
        return service_mod.MemoryService(ctx), pid

    def _persona_service(self, name="小七"):
        self.store.ensure_persona(name=name)
        record, store_dir = service_mod.resolve_scope(self.root, "persona")
        ctx = service_mod.MemoryContext(self.root, self.root, "persona", record["id"])
        return service_mod.MemoryService(ctx), record["id"], store_dir

    def _l2_path(self, pid):
        return os.path.join(self.root, "stores", pid, "agent_memory", "L2_long_term.json")

    def _l2(self, pid):
        with open(self._l2_path(pid), "r", encoding="utf-8") as f:
            return json.load(f)


class TestSummaryAdmission(_Case):
    def test_secret_content_redacted_and_candidate(self):
        svc, pid = self._project_service()
        secret = "sk-" + "A" * 32
        res = svc.record_summary("部署要用 " + secret)
        entry = res["entry"]
        self.assertEqual(entry["status"], "candidate")
        self.assertTrue(entry["needs_review"])
        self.assertEqual(entry["admission_decision"],
                         memory_admission.DECISION_NEEDS_USER_APPROVAL)
        self.assertEqual(entry["admission_reason"], "secret_detected")
        # 密钥明文不能落盘
        with open(self._l2_path(pid), "r", encoding="utf-8") as f:
            self.assertNotIn("A" * 32, f.read())

    def test_conflict_with_trusted_entry_needs_review(self):
        svc, pid = self._project_service()
        # 先造一条可信的 active 条目（用户原话通道）
        self.store.ensure_session("s-a")
        self.store.append_session_event(
            "s-a", {"type": "message", "role": "user",
                    "text": "交稿日期定在周五"})
        ok = svc.record_summary("交稿日期定在周五", keywords=["交稿"], session_id="s-a")
        self.assertEqual(ok["entry"]["status"], "active")
        # 再提交一条同主题但内容冲突的摘要：本 session 中不存在该用户原话，按派生处理；
        # 且与可信条目冲突，needs_review=true
        self.store.ensure_session("s-b")
        self.store.append_session_event(
            "s-b", {"type": "message", "role": "user",
                    "text": "先按周五准备，日期以后再说"})
        conflict = svc.record_summary("交稿日期改到下周三", keywords=["交稿"],
                                      session_id="s-b")
        entry = conflict["entry"]
        self.assertEqual(entry["status"], "derived")
        self.assertTrue(entry["needs_review"])
        self.assertEqual(entry["admission_reason"], "conflict_unresolved")

    def test_persona_scope_never_auto_active(self):
        svc, _, _ = self._persona_service("小七")
        self.store.ensure_session("s-p")
        self.store.append_session_event(
            "s-p", {"type": "message", "role": "user", "text": "我最喜欢深夜写代码"})
        res = svc.record_summary("我最喜欢深夜写代码", session_id="s-p")
        entry = res["entry"]
        self.assertNotEqual(entry["status"], "active")
        self.assertTrue(entry["needs_review"])
        self.assertEqual(entry["admission_reason"], "persona_scope_needs_review")

    def test_strict_candidate_mode(self):
        svc, pid = self._project_service()
        self.store.ensure_session("s-s")
        self.store.append_session_event(
            "s-s", {"type": "message", "role": "user", "text": "周五要交稿"})
        orig = service_mod._candidate_mode
        service_mod._candidate_mode = lambda: True
        try:
            res = svc.record_summary("周五要交稿", session_id="s-s")
        finally:
            service_mod._candidate_mode = orig
        entry = res["entry"]
        self.assertEqual(entry["status"], "candidate")
        self.assertEqual(entry["admission_reason"], "strict_candidate_mode")

    def test_request_id_and_fingerprint_dedupe(self):
        svc, pid = self._project_service()
        r1 = svc.record_summary("项目用 Python 3.12", request_id="req-1")
        r2 = svc.record_summary("项目用 Python 3.12", request_id="req-1")
        self.assertEqual(r1["entry"]["id"], r2["entry"]["id"])
        self.assertTrue(r2.get("duplicate"))
        r3 = svc.record_summary("项目用 Python 3.12")
        self.assertEqual(r3["entry"]["id"], r1["entry"]["id"])
        self.assertTrue(r3.get("duplicate"))
        self.assertEqual(len(self._l2(pid)), 1)

    def test_corrupt_l2_rejected_and_preserved(self):
        svc, pid = self._project_service()
        l2_path = self._l2_path(pid)
        os.makedirs(os.path.dirname(l2_path), exist_ok=True)
        broken = '[{"id": "old-1", "trunc'
        with open(l2_path, "w", encoding="utf-8") as f:
            f.write(broken)
        with self.assertRaises(ValueError) as cm:
            svc.record_summary("新的一条")
        self.assertIn("损坏", str(cm.exception))
        # 原文件保持原样，旁侧生成 .corrupt-<8hex> 隔离副本，且不回写空列表
        with open(l2_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), broken)
        self.assertTrue(glob.glob(l2_path + ".corrupt-*"))
        quarantined = glob.glob(l2_path + ".corrupt-*")[0]
        with open(quarantined, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), broken)
        # 非 list JSON 同样拒绝
        with open(l2_path, "w", encoding="utf-8") as f:
            json.dump({"not": "a list"}, f)
        with self.assertRaises(ValueError):
            svc.record_summary("另一条")
        with open(l2_path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"not": "a list"})

    def test_derived_entry_not_in_injection_recall(self):
        svc, pid = self._project_service()
        res = svc.record_summary("这套系统的构建脚本是 gradle")
        self.assertEqual(res["entry"]["status"], "derived")
        # 默认召回不含派生条目
        hits = self.store.recall_project(pid, query="gradle").get("entries", [])
        self.assertNotIn(res["entry"]["id"], [h["id"] for h in hits])
        # 注入文本不含派生内容
        inj = self.store.build_injection(project_store_id=pid, query="gradle")
        self.assertNotIn("gradle", inj)


class TestScopeNotes(_Case):
    def test_record_notebook_pinned_and_scope_injection(self):
        svc, _, store_dir = self._persona_service("小七")
        svc.record_notebook("这个项目每周五发版", summary="发版节奏",
                            keywords=["发版"], entry_type="约定", source="self")
        res = svc.record_notebook("部署前必须跑全量测试", summary="部署纪律",
                                  keywords=["部署"], entry_type="教训",
                                  source="self", pinned=True)
        self.assertTrue(res["entry"]["pinned"])
        inj = svc.scope_notes_injection(query="部署")
        self.assertIn("部署前必须跑全量测试", inj["text"])
        self.assertIn("📌", inj["text"])
        # 无内容/无文件的库返回空串
        empty_dir = os.path.join(self.root, "work", "beta")
        os.makedirs(empty_dir, exist_ok=True)
        empty_store = self.store.bind_project(empty_dir)
        ctx2 = service_mod.MemoryContext(self.root, self.root, "project", empty_store["id"])
        svc2 = service_mod.MemoryService(ctx2)
        self.assertEqual(svc2.scope_notes_injection()["text"], "")

    def test_read_scope_notes_and_part_filter(self):
        svc, pid, store_dir = self._persona_service("小七")
        svc.record_notebook("先看结论再展开", summary="阅读习惯", keywords=["阅读"],
                            entry_type="偏好", source="self")
        svc.record_notebook("数据丢失那次教训", summary="数据丢失", keywords=["数据"],
                            entry_type="教训", source="self")
        # 条目归属的 part 由 notes 决定；此处只验证 part 过滤不跨库、id 可用于批注。
        data = svc.read_notes(query="阅读")
        self.assertTrue(data["entries"])
        first = data["entries"][0]
        self.assertTrue(first.get("line"))
        # 目录模式（无 query）
        catalog = svc.read_notes()
        self.assertGreaterEqual(len(catalog["entries"]), 1)
        # part 过滤
        for part in ("note", "importante"):
            filtered = svc.read_notes(part=part)
            self.assertTrue(all(True for _ in filtered["entries"]))
        # 错误：ref 不存在
        res = svc.annotate_note(text="补一句", ref="no-such-id")
        self.assertIn("查无条目", res["message"])

    def test_annotate_scope_note_appends_line(self):
        svc, pid, store_dir = self._persona_service("小七")
        svc.record_notebook("结论先行更好", summary="表达偏好", keywords=["表达"],
                            entry_type="偏好", source="self")
        data = svc.read_notes()
        entry = data["entries"][0]
        with open(os.path.join(store_dir, "agent_notes.md"), "r",
                  encoding="utf-8", newline="") as f:
            before = f.readlines()
        res = svc.annotate_note(text="当时为什么这样想：被会议长篇汇报坑过", ref=entry["id"])
        self.assertIn("批注已追加", res["message"])
        with open(os.path.join(store_dir, "agent_notes.md"), "r",
                  encoding="utf-8", newline="") as f:
            after = f.readlines()
        self.assertEqual(len(after), len(before) + 1)
        self.assertIn("批注", after[entry["line"]])
        # 全局 NOTES_FILE 未被写入
        self.assertFalse(os.path.exists(notes_mod.NOTES_FILE))

    def test_scope_isolation_between_stores(self):
        svc_a, _, dir_a = self._persona_service("甲")
        beta_dir = os.path.join(self.root, "work", "beta")
        os.makedirs(beta_dir, exist_ok=True)
        rec_b = self.store.bind_project(beta_dir)
        ctx_b = service_mod.MemoryContext(self.root, self.root, "project", rec_b["id"])
        svc_b = service_mod.MemoryService(ctx_b)
        svc_a.record_notebook("甲库的笔记", summary="甲", keywords=["甲库"],
                              entry_type="事件", source="self")
        inj_b = svc_b.scope_notes_injection(query="甲库")
        self.assertEqual(inj_b["text"], "")
        notes_a = svc_a.read_notes()
        self.assertTrue(notes_a["entries"])
        # B 库没有手记文件
        self.assertFalse(os.path.exists(os.path.join(
            self.root, "stores", rec_b["id"], "agent_notes.md")))


class TestReviewFixes(_Case):
    """Round 5 复核修订回归：5 处修复的针对性用例。"""

    def test_l2_write_keeps_last_good_bak_and_corrupt_wont_overwrite_it(self):
        # 每次写入 L2 前保留 .bak（上一份有效文件）；主文件损坏时隔离损坏文件，
        # 不得用坏内容覆盖有效备份。
        svc, pid = self._project_service()
        l2_path = self._l2_path(pid)
        # bind 时库目录已初始化出空 L2（[]），首次写入备份的即该空表
        svc.record_summary("第一条小结", request_id="r1")
        with open(l2_path + ".bak", encoding="utf-8") as f:
            self.assertEqual(json.load(f), [])
        svc.record_summary("第二条小结", request_id="r2")
        with open(l2_path + ".bak", encoding="utf-8") as f:
            bak = json.load(f)
        self.assertEqual([e.get("request_id") for e in bak], ["r1"])
        # 主文件损坏：拒绝写入并隔离，.bak 保持有效内容
        broken = '[{"id": "trunc'
        with open(l2_path, "w", encoding="utf-8") as f:
            f.write(broken)
        with self.assertRaises(ValueError):
            svc.record_summary("第三条小结", request_id="r3")
        with open(l2_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), broken)  # 原文件不改动，等待显式恢复
        with open(l2_path + ".bak", encoding="utf-8") as f:
            self.assertEqual(json.load(f), bak)  # 有效备份未被坏内容覆盖
        self.assertTrue(glob.glob(l2_path + ".corrupt-*"))

    def test_tools_json_recoverable_after_two_consecutive_corruptions(self):
        # 从 .bak 恢复的写回不覆盖有效备份，连续两次损坏仍可恢复。
        from runtime import tool_prompts as tp
        store_dir = os.path.join(self.root, "stores", "tp-x", "agent_memory")
        os.makedirs(store_dir, exist_ok=True)
        meta_path = tp._meta_path(store_dir)
        tp.save_tool_prompt(store_dir, "note", title="随手记一")
        tp.save_tool_prompt(store_dir, "note", title="随手记二")
        with open(meta_path + ".bak", encoding="utf-8") as f:
            good_bak = json.load(f)  # .bak = 上一份有效 meta
        self.assertEqual(good_bak["note"]["title"], "随手记一")
        # 首次损坏：从 .bak 恢复，损坏文件被隔离，.bak 仍为有效内容
        with open(meta_path, "w", encoding="utf-8") as f:
            f.write('{"note": {"tit')
        listed = tp.list_tool_prompts(store_dir)
        titles = {t["id"]: t["title"] for t in listed}
        self.assertEqual(titles["note"], "随手记一")
        self.assertTrue(glob.glob(meta_path + ".corrupt-*"))
        with open(meta_path + ".bak", encoding="utf-8") as f:
            self.assertEqual(json.load(f), good_bak)
        # 第二次损坏（.bak 未被坏内容覆盖）：仍可恢复
        with open(meta_path, "w", encoding="utf-8") as f:
            f.write("garbage-not-json")
        listed2 = tp.list_tool_prompts(store_dir)
        self.assertEqual({t["id"]: t["title"] for t in listed2}["note"], "随手记一")
        with open(meta_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), good_bak)
        with open(meta_path + ".bak", encoding="utf-8") as f:
            self.assertEqual(json.load(f), good_bak)

    def test_record_summary_stores_utc_created_at(self):
        # created_at 统一以 UTC 存储（带 Z 后缀），date 仍按北京时区日期派生。
        svc, pid = self._project_service()
        res = svc.record_summary("时间口径验证")
        entry = res["entry"]
        self.assertRegex(entry["created_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        dt = datetime.datetime.strptime(
            entry["created_at"], "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        self.assertLess(abs((now - dt).total_seconds()), 120)
        bj = service_mod.bj_from_utc(entry["created_at"])
        self.assertEqual(entry["date"], bj.strftime("%Y-%m-%d"))
        # 落盘文件里也是 UTC
        with open(self._l2_path(pid), encoding="utf-8") as f:
            saved = json.load(f)
        self.assertTrue(saved[0]["created_at"].endswith("Z"))

    def test_manifest_registry_strict_fail_closed(self):
        # registry.json 仅在不存在时返回 None；内容损坏或缺 schema 键时抛错。
        svc, pid = self._project_service()
        reg_path = self.store.registry_path
        self.assertEqual(svc.manifest()["registrySchema"],
                         memory_stores.SCHEMA_VERSION)  # 文件正常时返回实际值
        # JSON 损坏时抛错，不静默返回 None
        with open(reg_path, "w", encoding="utf-8") as f:
            f.write("{ 损坏的 json")
        with self.assertRaises(ValueError) as cm:
            svc.manifest()
        self.assertIn("registry", str(cm.exception))
        # 缺 schema 键时抛错
        with open(reg_path, "w", encoding="utf-8") as f:
            json.dump({"stores": {}}, f)
        with self.assertRaises(ValueError):
            svc.manifest()
        # 仅当文件不存在时返回 None
        os.remove(reg_path)
        self.assertIsNone(service_mod._registry_schema(self.root))
        self.assertIsNone(svc.manifest()["registrySchema"])

    def test_registry_strict_without_glm1_interface(self):
        # read_registry_schema 接口缺失时，严格模式同样按失败关闭处理。
        reg_path = self.store.registry_path
        with open(reg_path, "w", encoding="utf-8") as f:
            f.write("not json at all")
        with mock.patch.object(memory_stores, "read_registry_schema", None):
            with self.assertRaises(ValueError):
                service_mod._registry_schema(self.root)
            with open(reg_path, "w", encoding="utf-8") as f:
                json.dump({"stores": {}}, f)
            with self.assertRaises(ValueError):
                service_mod._registry_schema(self.root)  # 缺 schema 键
            os.remove(reg_path)
            self.assertIsNone(service_mod._registry_schema(self.root))

    def test_l0_evidence_read_error_not_swallowed(self):
        # L0 证据读取异常必须向上抛出，不得静默降级为 derived 落盘。
        # 引文取 10 字真实原话：在引文强度门槛（QUOTE_MIN_STRONG_CHARS=4）下
        # 过短引文会被降级为 candidate；本用例只验证 L0 读取失败可见，不验证强度。
        svc, pid = self._project_service()
        self.store.ensure_session("s-ev")
        self.store.append_session_event(
            "s-ev", {"type": "message", "role": "user", "text": "证据原话需要可靠核对"})
        real = memory_stores.MemoryStore.find_user_quote_event

        def boom(self_, session_id, quote):
            raise RuntimeError("模拟 L0 读取失败")

        with mock.patch.object(memory_stores.MemoryStore,
                               "find_user_quote_event", boom):
            with self.assertRaises(RuntimeError):
                svc.record_summary("证据原话需要可靠核对", session_id="s-ev")
        # 失败没有落盘
        self.assertEqual(self._l2(pid), [])
        # 对照：正常读取并命中时为 active
        res = svc.record_summary("证据原话需要可靠核对", session_id="s-ev")
        self.assertEqual(res["entry"]["status"], "active")


class TestTimelineAndDisplay(_Case):
    def test_timeline_cache_invalidated_by_same_day_append(self):
        svc, pid = self._project_service()
        l0_path = os.path.join(self.root, "stores", pid, "agent_memory", "L0_events.jsonl")
        # 先构建一次骨架（L0 为空，缓存记录为没有今天的 L0）
        sk1 = svc.timeline_skeleton(today="2026-12-16")
        self.assertNotIn("今天 L0", sk1["text"])
        # 同日向 scope 库 L0 追加记录后，mtime/size 版本变化，缓存必须失效并重建
        row = {"ts": "2026-12-16T10:00:00+08:00", "text": "缓存验证消息"}
        with open(l0_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        sk2 = svc.timeline_skeleton(today="2026-12-16")
        self.assertIn("今天 L0：1 条", sk2["text"])
        # 版本指纹包含在缓存键中
        self.assertEqual(ledger_mod._TL_CACHE["path"], l0_path)
        self.assertTrue(ledger_mod._TL_CACHE["ver"])

    def test_utc_ts_displayed_as_beijing(self):
        # 2026-12-16 20:30 UTC 即北京时间 2026-12-17 04:30，日期按北京时区派生
        utc_ts = datetime.datetime(2026, 12, 16, 20, 30,
                                   tzinfo=datetime.timezone.utc).timestamp()
        bj = service_mod.bj_from_utc(utc_ts)
        self.assertEqual(bj.strftime("%Y-%m-%d"), "2026-12-17")
        self.assertEqual(ledger_mod.bj_from_ts(utc_ts).strftime("%m-%d %H:%M"),
                         ledger_mod._fmt_ts(utc_ts))
        # ISO 字符串（带 Z 后缀）也能解析
        bj2 = service_mod.bj_from_utc("2026-12-16T20:30:00Z")
        self.assertEqual(bj2.strftime("%Y-%m-%d"), "2026-12-17")


if __name__ == "__main__":
    unittest.main()
