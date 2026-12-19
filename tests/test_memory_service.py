# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""MemoryContext / MemoryService 与记录工具、上下文存储（DSH 侧）的测试。"""
import atexit
import datetime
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

_tmp_paths.install_data_root()  # noqa: E402  必须在导入 runtime 之前执行，用于重定向数据根

from runtime import memory_service as service_mod  # noqa: E402
from runtime import memory_stores  # noqa: E402
from runtime import memory_admission  # noqa: E402
from runtime import persona  # noqa: E402
from runtime import diary as diary_mod  # noqa: E402
from runtime import notes as notes_mod  # noqa: E402
from runtime import ledger_anchor as ledger_mod  # noqa: E402


# 默认 memory/data root 使用 tempfile 生成的跨平台绝对路径：
# 形如 C:\conv\mem 的路径在 POSIX 上不是绝对路径，
# 会被 MemoryContext 的 os.path.isabs 校验判为 ValueError；因此不改动源码校验逻辑。
_CTX_MEM_TMP = tempfile.mkdtemp(prefix="conv-glm1-ctx-mem-")
_CTX_DATA_TMP = tempfile.mkdtemp(prefix="conv-glm1-ctx-data-")
atexit.register(shutil.rmtree, _CTX_MEM_TMP, True, None)
atexit.register(shutil.rmtree, _CTX_DATA_TMP, True, None)


def _make_context(**overrides):
    kwargs = {
        "memory_root": _CTX_MEM_TMP,
        "data_root": _CTX_DATA_TMP,
        "scope_kind": "session",
        "scope_id": "s-1",
        "persona_id": "",
    }
    kwargs.update(overrides)
    return service_mod.MemoryContext(**kwargs)


class TestMemoryContext(unittest.TestCase):
    def test_valid_context_keeps_attributes(self):
        # 属性原样保留的断言使用跨平台绝对路径（Windows 与 POSIX 都能通过 isabs）。
        # 若源码增加盘符归一化等平台特有语义，需按新行为调整本用例。
        ctx = _make_context(
            memory_root=_CTX_MEM_TMP, data_root=_CTX_DATA_TMP,
            scope_kind="persona", scope_id="p-9", persona_id="persona-a",
        )
        self.assertEqual(ctx.memory_root, _CTX_MEM_TMP)
        self.assertEqual(ctx.data_root, _CTX_DATA_TMP)
        self.assertEqual(ctx.scope_kind, "persona")
        self.assertEqual(ctx.scope_id, "p-9")
        self.assertEqual(ctx.persona_id, "persona-a")

    def test_relative_memory_root_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(memory_root="rel/mem")

    def test_empty_memory_root_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(memory_root="")

    def test_relative_data_root_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(data_root="rel/data")

    def test_empty_data_root_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(data_root="")

    def test_bad_scope_kind_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(scope_kind="global")

    def test_empty_scope_id_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(scope_id="")

    def test_non_str_memory_root_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(memory_root=123)

    def test_non_str_data_root_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(data_root=None)

    def test_non_str_scope_kind_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(scope_kind=["session"])

    def test_non_str_scope_id_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(scope_id=42)

    def test_non_str_persona_id_rejected(self):
        with self.assertRaises(ValueError):
            _make_context(persona_id=3.14)


class TestMemoryService(unittest.TestCase):
    def test_non_context_rejected(self):
        with self.assertRaises(ValueError):
            service_mod.MemoryService(context={"scope_id": "s-1"})

    def test_manifest_keys_exact(self):
        svc = service_mod.MemoryService(_make_context())
        manifest = svc.manifest()
        self.assertEqual(
            set(manifest.keys()),
            {"service", "runtime", "schema", "registrySchema", "policy"},
        )

    def test_manifest_values_match_module_constants(self):
        svc = service_mod.MemoryService(_make_context())
        manifest = svc.manifest()
        self.assertEqual(manifest["service"], service_mod.SERVICE_VERSION)
        self.assertEqual(manifest["runtime"], memory_stores.RUNTIME_VERSION)
        self.assertEqual(manifest["schema"], memory_stores.SCHEMA_VERSION)
        self.assertEqual(manifest["registrySchema"],
                         service_mod._registry_schema(_make_context().memory_root))
        self.assertEqual(manifest["policy"], memory_admission.POLICY_VERSION)

    def test_render_persona_passes_text_through(self):
        svc = service_mod.MemoryService(_make_context())
        with mock.patch.object(persona, "render", return_value="r") as fake:
            result = svc.render_persona("原文TEXT")
        fake.assert_called_once_with("原文TEXT")
        self.assertEqual(result, "r")

    def test_render_persona_returns_original_when_identity(self):
        svc = service_mod.MemoryService(_make_context())
        with mock.patch.object(persona, "render", side_effect=lambda t: t):
            self.assertEqual(svc.render_persona("keep"), "keep")


class _ServiceCase(unittest.TestCase):
    """记录工具/上下文存储共用底座：真实临时 memory_root（tempfile 独立目录，
    不落仓库根/父目录，D-4）。"""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="conv-glm1-service-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self.root = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(self.root, ignore_errors=True)
        self.store = memory_stores.MemoryStore(self.root)
        self.workdir = os.path.join(self.root, "work", "alpha")
        os.makedirs(self.workdir, exist_ok=True)

    def _persona_service(self, name="小七"):
        self.store.ensure_persona(name=name)
        record, store_dir = service_mod.resolve_scope(self.root, "persona")
        ctx = service_mod.MemoryContext(self.root, self.root, "persona", record["id"])
        return service_mod.MemoryService(ctx), record, store_dir

    def _project_service(self):
        rec = self.store.bind_project(self.workdir)
        pid = rec["id"]
        ctx = service_mod.MemoryContext(self.root, self.root, "project", pid)
        return service_mod.MemoryService(ctx), pid


class TestScopeResolution(_ServiceCase):
    def test_session_scope_rejected_for_record_tools(self):
        ctx = _make_context(memory_root=self.root, data_root=self.root,
                            scope_kind="session", scope_id="s-1")
        svc = service_mod.MemoryService(ctx)
        with self.assertRaises(ValueError) as cm:
            svc.tool_prompts()
        self.assertEqual(str(cm.exception), "记录工具只支持 persona / project 两个 scope")
        with self.assertRaises(ValueError) as cm:
            svc.record_note("x")
        self.assertEqual(str(cm.exception), "记录工具只支持 persona / project 两个 scope")

    def test_unknown_scope_kind_rejected(self):
        with self.assertRaises(ValueError) as cm:
            service_mod.resolve_scope(self.root, "team")
        self.assertEqual(str(cm.exception), "scope 只能是 persona 或 project")

    def test_persona_auto_resolution_single_store(self):
        with self.assertRaises(ValueError) as cm:
            service_mod.resolve_scope(self.root, "persona")
        self.assertEqual(str(cm.exception), "还没有人格记忆库")
        self.store.ensure_persona(name="小七")
        record, store_dir = service_mod.resolve_scope(self.root, "persona")
        self.assertEqual(record["name"], "小七")
        self.assertTrue(os.path.isdir(store_dir))

    def test_persona_multiple_stores_require_persona_id(self):
        self.store.ensure_persona(name="甲")
        # ensure_persona 复用同一个人格库；多个人格库要手工注入注册表
        with memory_stores._StoreLock(self.root):
            reg = self.store._load_registry_unlocked()
            now = memory_stores._now_iso()
            reg["stores"]["persona-2"] = {
                "id": "persona-2", "kind": "persona", "name": "乙",
                "created_at": now, "updated_at": now,
                "previous_names": [], "source_path": "", "files": [],
            }
            self.store._save_registry_unlocked(reg)
        with self.assertRaises(ValueError) as cm:
            service_mod.resolve_scope(self.root, "persona")
        self.assertEqual(str(cm.exception), "有多个人格记忆库，需要明确 persona_id")
        # 按名字 / id 都能唯一定位
        record, _ = service_mod.resolve_scope(self.root, "persona", persona_id="乙")
        self.assertEqual(record["name"], "乙")
        record2, _ = service_mod.resolve_scope(self.root, "persona", persona_id=record["id"])
        self.assertEqual(record2["id"], record["id"])
        with self.assertRaises(ValueError) as cm:
            service_mod.resolve_scope(self.root, "persona", persona_id="不存在")
        self.assertEqual(str(cm.exception), "找不到人格记忆库：不存在")

    def test_store_id_kind_mismatch_and_unknown(self):
        self.store.ensure_persona(name="小七")
        rec = self.store.bind_project(self.workdir)
        pid = rec["id"]
        with self.assertRaises(ValueError) as cm:
            service_mod.resolve_scope(self.root, "persona", store_id=pid)
        self.assertEqual(str(cm.exception), "找不到对应的人格记忆库：%s" % pid)
        with self.assertRaises(ValueError) as cm:
            service_mod.resolve_scope(self.root, "project", store_id="nope")
        self.assertEqual(str(cm.exception), "找不到对应的项目记忆库：nope")

    def test_project_scope_needs_store_id(self):
        """project scope 无 store_id 一律报错（不按 registry 顺序取 records[0]）：
        没有库时报「还没有」，有库时报「缺少 store_id」。"""
        with self.assertRaises(ValueError) as cm:
            service_mod.resolve_scope(self.root, "project")
        self.assertEqual(str(cm.exception), "缺少项目记忆库 store_id/当前会话未绑定项目")
        rec = self.store.bind_project(self.workdir)
        with self.assertRaises(ValueError) as cm:
            service_mod.resolve_scope(self.root, "project")
        self.assertEqual(str(cm.exception), "缺少项目记忆库 store_id/当前会话未绑定项目")
        # 显式 store_id 仍可用
        record, _ = service_mod.resolve_scope(self.root, "project", store_id=rec["id"])
        self.assertEqual(record["id"], rec["id"])


class TestRecordTools(_ServiceCase):
    def test_record_note_writes_manual_line(self):
        svc, record, store_dir = self._persona_service()
        res = svc.record_note("他周五要交稿", date="2026-12-16", slot="上午")
        entry = res["entry"]
        self.assertEqual(entry["date"], "2026-12-16")
        self.assertEqual(entry["slot"], "上午")
        self.assertTrue(entry["id"])          # 唯一 id（8 位十六进制）
        self.assertFalse(entry["replaced"])   # 每次都是追加，不替换旧行
        self.assertIn("上午·写#" + entry["id"], entry["line"])
        with open(os.path.join(store_dir, "qa_rolling.txt"), "r", encoding="utf-8") as f:
            self.assertIn("· 2026-12-16 上午·写#" + entry["id"] + "｜他周五要交稿", f.read())
        # 非法输入
        with self.assertRaises(ValueError):
            svc.record_note(" ")
        with self.assertRaises(ValueError):
            svc.record_note("长" * 401)
        with self.assertRaises(ValueError):
            svc.record_note("x", slot="半夜")
        with self.assertRaises(ValueError):
            svc.record_note("x", date="2026/12/16")

    def test_record_summary_entry_contract_and_recall(self):
        """小结准入（服务端裁决，Agent 不能自报可信）：
        - 无用户原话佐证 → 低信任派生（derived/low，默认不召回不注入）；
        - 内容是本 session 用户事件原话的子串 → active（唯一可信通道）。
        （旧断言「record_summary 直接写 active/user_explicit_save」是 Agent 自报可信的
        错误行为，已按 admission-20261216.2 收紧并同步改测试。）"""
        svc, pid = self._project_service()
        # ① 普通小结：没有会话佐证 → derived，且 recall_project 不召回
        res = svc.record_summary("本周在赶交稿", keywords=["交稿"], topic="工作",
                                 session_id="s-ut")
        entry = res["entry"]
        self.assertTrue(entry["id"].startswith("self-"))
        self.assertEqual(entry["content"], "本周在赶交稿")
        self.assertEqual(entry["keywords"], ["交稿"])
        self.assertEqual(entry["thread_id"], "工作")
        self.assertEqual(entry["status"], "derived")
        self.assertEqual(entry["origin"], memory_admission.ORIGIN_AGENT_SUMMARY)
        self.assertEqual(entry["trust"], "low")
        self.assertTrue(entry["derived"])
        self.assertEqual(entry["admission_decision"],
                         memory_admission.DECISION_MODEL_DERIVED_UNVERIFIED)
        self.assertIn("未对应到用户", entry["admission_reason"] + res.get("message", ""))
        self.assertEqual(entry["source"], {"kind": "record_tool", "tool": "summary",
                                           "session_id": "s-ut"})
        result = self.store.recall_project(pid, query="交稿")
        hit_ids = [e["id"] for e in result.get("entries", [])]
        self.assertNotIn(entry["id"], hit_ids)
        # ② 用户原话摘录：内容是本 session L0 里某条用户消息原文的子串 → active
        self.store.ensure_session("s-quote")
        self.store.append_session_event(
            "s-quote", {"type": "message", "role": "user",
                        "text": "我周五要交稿，到时候提醒我"})
        res2 = svc.record_summary("我周五要交稿", keywords=["交稿"], session_id="s-quote")
        entry2 = res2["entry"]
        self.assertEqual(entry2["status"], "active")
        self.assertEqual(entry2["trust"], "high")
        self.assertFalse(entry2["derived"])
        self.assertTrue(entry2["source_event_ids"])
        result2 = self.store.recall_project(pid, query="交稿")
        self.assertIn(entry2["id"], [e["id"] for e in result2.get("entries", [])])
        # ③ 跨 session 引用不采信：session 没说过 → 仍 derived
        res3 = svc.record_summary("周三例会改到十点", session_id="s-other")
        self.assertEqual(res3["entry"]["status"], "derived")
        # 非法输入
        with self.assertRaises(ValueError):
            svc.record_summary(" ")
        with self.assertRaises(ValueError):
            svc.record_summary("长" * 2001)

    def test_record_summary_weak_quote_degrades_to_candidate(self):
        """D-6 引文强度门槛端到端（record_summary → decide_summary_admission）：
        小结正文同时充当引文与小结。内容虽是本 session 用户事件原文的子串
        （子串核对通过、is_user_quote=True），但引文本身过短 / 纯应答词拼接时
        不得 auto_active，降级 candidate 转人工审。断言字段为
        runtime/memory_admission 当前真实返回（entry 不含 quote_strength 键，
        弱因用 quote_strength() 直接核对）。QUOTE_MIN_STRONG_CHARS=4。"""
        svc, pid = self._project_service()
        # ① 过短引文（去标点后 < 4 字）：「好的」
        self.assertEqual(memory_admission.quote_strength("好的", "好的"),
                         {"grade": "weak", "reason": "quote_too_short"})
        self.store.ensure_session("s-weak")
        self.store.append_session_event(
            "s-weak", {"type": "message", "role": "user", "text": "好的，我会安排"})
        res = svc.record_summary("好的", session_id="s-weak")
        entry = res["entry"]
        self.assertEqual(entry["status"], "candidate")
        self.assertEqual(entry["trust"], "low")
        self.assertFalse(entry["derived"])          # 确系用户原话，只是强度不足
        self.assertTrue(entry["needs_review"])
        self.assertEqual(entry["admission_decision"],
                         memory_admission.DECISION_NEEDS_USER_APPROVAL)
        self.assertEqual(entry["admission_reason"], "quote_too_weak")
        self.assertEqual(entry["evidence_quality"], "exact_user_quote")
        self.assertTrue(entry["source_event_ids"])
        # candidate 不进默认召回
        result = self.store.recall_project(pid, query="安排")
        self.assertNotIn(entry["id"], [e["id"] for e in result.get("entries", [])])
        # ② 纯应答词拼接（去标点后 ≥4 字但全由停用词组成）：「好的可以嗯」
        self.assertEqual(memory_admission.quote_strength("好的可以嗯", "好的可以嗯"),
                         {"grade": "weak", "reason": "quote_stopword"})
        self.store.ensure_session("s-stop")
        self.store.append_session_event(
            "s-stop", {"type": "message", "role": "user", "text": "好的可以嗯，都听你的安排"})
        res2 = svc.record_summary("好的可以嗯", session_id="s-stop")
        entry2 = res2["entry"]
        self.assertEqual(entry2["status"], "candidate")
        self.assertEqual(entry2["admission_reason"], "quote_too_weak")
        self.assertEqual(entry2["evidence_quality"], "exact_user_quote")
        self.assertTrue(entry2["needs_review"])
        # ③ 对照：同量级实词引文（4 字达下限）→ strong → active
        self.store.ensure_session("s-strong")
        self.store.append_session_event(
            "s-strong", {"type": "message", "role": "user", "text": "周五要交稿，记得提醒我"})
        res3 = svc.record_summary("周五要交稿", session_id="s-strong")
        entry3 = res3["entry"]
        self.assertEqual(entry3["status"], "active")
        self.assertEqual(entry3["admission_reason"], "verified_user_statement")

    def test_record_notebook_uses_context_notes(self):
        svc, record, store_dir = self._persona_service()
        res = svc.record_notebook("他一直习惯先看结论", summary="先看结论",
                                  keywords=["习惯"], entry_type="关于他", source="self")
        entry = res["entry"]
        self.assertEqual(entry["summary"], "先看结论")
        self.assertTrue(entry["indexed"])
        notes_path = os.path.join(store_dir, "agent_notes.md")
        with open(notes_path, "r", encoding="utf-8") as f:
            self.assertIn("他一直习惯先看结论", f.read())
        self.assertTrue(os.path.exists(os.path.join(store_dir, "agent_notes.index.json")))
        # 重复内容拒绝
        with self.assertRaises(ValueError) as cm:
            svc.record_notebook("他一直习惯先看结论", summary="x", keywords=["y"], source="self")
        self.assertIn("未重复写入", str(cm.exception))
        with self.assertRaises(ValueError):
            svc.record_notebook(" ")
        with self.assertRaises(ValueError):
            svc.record_notebook("长" * 401)

    def test_global_append_note_unchanged_behavior(self):
        """append_note 包装全局路径：消息字符串逐字保留（用 mock 隔离全局副作用）。"""
        tmp = os.path.join(self.base, self._testMethodName + "_global")
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        global_notes = os.path.join(tmp, "agent_notes.md")
        with open(global_notes, "w", encoding="utf-8", newline="\n") as f:
            f.write("# 笔记\n\n## 第二部分（重要事件）\n")
        with mock.patch.object(notes_mod, "NOTES_FILE", global_notes), \
                mock.patch.object(notes_mod, "_integrity_seal_record", lambda p: None), \
                mock.patch.object(notes_mod, "_notify_notes_threshold", lambda n: None):
            msg = notes_mod.append_note("第一件事", source="self",
                                        summary="摘要", keywords=["关键词"])
            self.assertIn("已追加写入笔记", msg)
            self.assertIn("索引已用你填的摘要/关键词建成", msg)
            msg = notes_mod.append_note("第一件事", source="self")
            self.assertEqual(msg, "该内容已存在于笔记中（或与已有条目同义），未重复写入。")
            msg = notes_mod.append_note("", source="self")
            self.assertEqual(msg, "笔记内容为空，未写入")
            msg = notes_mod.append_note("x", source="auto")
            self.assertIn("source 字段必须显式填写", msg)
            # append_note_to 的索引/派生路径由 notes_path 推导
            ctx_notes = os.path.join(tmp, "store", "agent_notes.md")
            res = notes_mod.append_note_to(ctx_notes, "另一件事", summary="摘要2",
                                           keywords=["关键词2"], source="self")
            self.assertTrue(res["ok"])
            self.assertEqual(res["keywords"], ["关键词2"])
            self.assertFalse(os.path.exists(os.path.join(tmp, "agent_notes.index.json")))
            self.assertTrue(os.path.exists(os.path.join(tmp, "store", "agent_notes.index.json")))

    def test_diary_manual_line_and_upsert_coexist(self):
        """手写行与自动线互不覆盖；手写行带唯一 id——同 (日期,时段) 两次手记**各自保留**
        （追加语义，不再替换旧行）。"""
        tmp = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        rolling = os.path.join(tmp, "qa_rolling.txt")
        # 无时区时间按北京时间处理：上午 9:30
        now = datetime.datetime(2026, 12, 16, 9, 30)
        res = diary_mod.append_manual_line(rolling, "手写一条", now=now)
        self.assertTrue(res["id"])
        self.assertFalse(res["replaced"])
        self.assertEqual(res["line"], "· 2026-12-16 上午·写#" + res["id"] + "｜手写一条")
        diary_mod.append_manual_line(rolling, "晚上补一条",
                                     date="2026-12-16", slot="晚上", now=now)
        diary_mod.append_manual_line(rolling, "昨天的",
                                     date="2026-12-15", slot="下午", now=now)
        # 非法输入
        with self.assertRaises(ValueError):
            diary_mod.append_manual_line(rolling, " ", now=now)
        with self.assertRaises(ValueError):
            diary_mod.append_manual_line(rolling, "长" * 401, now=now)
        with self.assertRaises(ValueError):
            diary_mod.append_manual_line(rolling, "x", slot="深夜不改", now=now)
        # 排序：日期升序，同日内按写入顺序
        lines = diary_mod._load_qa_rolling(rolling)
        self.assertEqual(len(lines), 3)
        self.assertIn("· 2026-12-15 下午·写#", lines[0])
        self.assertTrue(lines[1].startswith("· 2026-12-16 上午·写#"))
        self.assertIn("｜手写一条", lines[1])
        self.assertTrue(lines[2].startswith("· 2026-12-16 晚上·写#"))
        # 同 (日期,时段) 再写：旧行保留，新行追加（id 唯一 ⇒ 键唯一）
        res2 = diary_mod.append_manual_line(rolling, "手写一条改", date="2026-12-16",
                                            slot="上午", now=now)
        lines = diary_mod._load_qa_rolling(rolling)
        self.assertEqual(len(lines), 4)
        self.assertIn("｜手写一条", "".join(lines))
        self.assertIn("｜手写一条改", "".join(lines))
        # 两个 id 不同、键互不相等
        self.assertNotEqual(res["id"], res2["id"])
        self.assertNotEqual(diary_mod._rolling_line_key(res["line"]),
                            diary_mod._rolling_line_key(res2["line"]))

    def test_upsert_qa_rolling_keeps_manual_lines(self):
        """main 侧自动汇总线 upsert 时不覆盖/不删除手写行（全局路径行为，mock 隔离）。"""
        tmp = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        global_rolling = os.path.join(tmp, "qa_rolling.txt")
        manual = "· 2026-12-16 上午·写｜手写保留"
        with mock.patch.object(diary_mod, "QA_ROLLING_FILE", global_rolling), \
                mock.patch.object(diary_mod, "_qa_rolling_lines", [manual]):
            diary_mod._upsert_qa_rolling(["· 2026-12-16 上午｜自动线"])
        lines = diary_mod._load_qa_rolling(global_rolling)
        self.assertIn(manual, lines)
        self.assertIn("· 2026-12-16 上午｜自动线", lines)
        # 键区分：上午·写 ≠ 上午
        self.assertEqual(diary_mod._rolling_line_key(manual), ("2026-12-16", "上午·写"))
        self.assertEqual(diary_mod._rolling_line_key("· 2026-12-16 上午｜自动线"),
                         ("2026-12-16", "上午"))

    def test_service_timeline_skeleton_and_search(self):
        svc, record, store_dir = self._persona_service()
        svc.record_note("他周五要交稿", date="2026-12-16", slot="上午")
        res = svc.timeline_skeleton(today="2026-12-16")
        self.assertEqual(res["scope"], "persona")
        self.assertIn("· 今天｜他周五要交稿", res["text"])
        res = svc.search_timeline("交稿")
        self.assertIn("他周五要交稿", res["text"])
        res = svc.timeline_month(month="2026-12")
        self.assertIn("【时间树·2026-12】", res["text"])
        # scope 库没有 L0 时传入空路径，骨架仍由 rolling 数据生成
        self.assertFalse(os.path.exists(os.path.join(store_dir, "L0_events.jsonl")))

    def test_service_anchor_proposal_flow(self):
        svc, record, store_dir = self._persona_service()
        res = svc.record_anchor_proposal("preface", "新前言", reason="r", request_id="req-9")
        self.assertEqual(res["proposal"]["status"], "pending")
        res = svc.anchor_proposals()
        self.assertEqual(len(res["proposals"]), 1)
        res = svc.decide_anchor_proposal(res["proposals"][0]["id"], "approve")
        self.assertEqual(res["proposal"]["status"], "approved")
        with open(os.path.join(store_dir, "anchors", "agent_preface.txt"),
                  "r", encoding="utf-8") as f:
            self.assertIn("新前言", f.read())


if __name__ == "__main__":
    unittest.main()
