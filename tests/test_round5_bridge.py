# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""bridge 命令测试：notes/annotate/timeline_*/derived_list、inject 注入手记、
version/status 兼容字段、写入口兼容校验、approve 支持派生条目。

兼容校验（service/runtime/schema/policy 不匹配）在进程内直接调用
bridge.require_compatible_write 模拟；registry schema 不匹配通过临时 monkeypatch
memory_stores.read_registry_schema 模拟。
"""
import glob
import importlib.util
import json
import os
import shutil
import subprocess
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

BRIDGE = os.path.join(ROOT, "dsh-convergence-memory", "python", "bridge.py")


def _load_bridge_module():
    spec = importlib.util.spec_from_file_location("bridge_round5", BRIDGE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BridgeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 测试数据统一放在 tempfile 目录；bridge 子进程通过 --data 显式指定数据根，
        # 避免子进程按默认值把 agent_memory/ 写进仓库。
        cls.base = tempfile.mkdtemp(prefix="conv-glm1-r5-bridge-")
        cls.data_dir = os.path.join(cls.base, "data")
        os.makedirs(cls.data_dir, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self.root = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(self.root, exist_ok=True)

    def _call(self, command, payload):
        proc = subprocess.run(
            [sys.executable, BRIDGE, "--repo", ROOT, "--root", self.root,
             "--data", self.data_dir, command],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual(proc.returncode, 0,
                         "bridge 退出码异常：%s\n%s" % (proc.stderr, proc.stdout))
        lines = [l for l in proc.stdout.splitlines() if l.strip()]
        self.assertTrue(lines, "bridge 没有输出：%s" % proc.stderr)
        return json.loads(lines[-1])


class TestCompatFieldsAndGate(BridgeCase):
    def test_version_and_status_expose_compat_fields(self):
        res = self._call("version", {})
        self.assertTrue(res["ok"])
        for key in ("serviceVersion", "runtimeVersion", "storeSchema",
                    "registrySchema", "expectedStoreSchema", "admissionPolicy"):
            self.assertIn(key, res)
        # registrySchema 取自 memory_stores 的 registry 读取接口；接口不可用时为 None
        self.assertIsNone(res["registrySchema"])
        self.assertEqual(res["expectedStoreSchema"], res["storeSchema"])

    def test_write_gate_passes_on_compatible_runtime(self):
        self._call("ensure", {"session_id": "s1", "cwd": self.root})
        bind = self._call("bind", {"cwd": self.root, "name": "gate-ok"})
        self.assertTrue(bind["ok"])
        res = self._call("remember", {
            "storeId": bind["project"]["id"], "kind": "fact",
            "content": "兼容门放行的记忆", "evidence_text": "用户原话：兼容门放行的记忆",
            "evidence_refs": [], "keywords": ["兼容"],
        })
        self.assertTrue(res["ok"], res)

    def test_gate_blocks_version_mismatches_in_process(self):
        from runtime import memory_stores as ms
        from runtime import memory_admission as ma
        bridge = _load_bridge_module()
        policy = ma.POLICY_VERSION
        # 期望值统一取自仓库根 compat.json，文件缺失或损坏时按失败关闭处理
        expected = bridge.expected_compat(ROOT)
        self.assertEqual(expected["runtimeVersion"], ms.RUNTIME_VERSION)

        def expect_blocked(patch_target, patch_value, field):
            orig = getattr(patch_target[0], patch_target[1], None)
            setattr(patch_target[0], patch_target[1], patch_value)
            try:
                blocked = []
                bridge.require_compatible_write(ms, self.root, policy,
                                                fail=blocked.append, repo=ROOT)
                self.assertTrue(blocked, "应拦截 %s 不匹配" % field)
                self.assertIn('"field": "%s"' % field, blocked[0])
            finally:
                setattr(patch_target[0], patch_target[1], orig)

        from runtime import memory_service as msvc
        for target, field in (
            ((msvc, "SERVICE_VERSION"), "serviceVersion"),
            ((ms, "RUNTIME_VERSION"), "runtimeVersion"),
            ((ms, "SCHEMA_VERSION"), "storeSchema"),
            ((ma, "POLICY_VERSION"), "admissionPolicy"),
        ):
            orig = getattr(target[0], target[1])
            mismatched = orig + 1 if isinstance(orig, int) else str(orig) + "-mismatch"
            expect_blocked(target, mismatched, field)

        # registry schema 不匹配：临时替换 read_registry_schema，使其返回不兼容版本
        orig_reader = getattr(ms, "read_registry_schema", None)
        with open(os.path.join(self.root, "registry.json"), "w", encoding="utf-8") as f:
            json.dump({"schema": 99, "stores": {}}, f)
        ms.read_registry_schema = lambda root: 99
        try:
            blocked = []
            bridge.require_compatible_write(ms, self.root, policy, fail=blocked.append,
                                            repo=ROOT)
            self.assertTrue(blocked)
            self.assertIn('"field": "registrySchema"', blocked[0])
        finally:
            if orig_reader is None:
                if hasattr(ms, "read_registry_schema"):
                    del ms.read_registry_schema
            else:
                ms.read_registry_schema = orig_reader

    def test_registry_corrupt_or_schemaless_fails_closed(self):
        # registry.json 存在但内容损坏或缺 schema 键时，version 报错、写入校验失败关闭，
        # 不得表现为全新安装（registrySchema=None + ok:true）。
        reg = os.path.join(self.root, "registry.json")
        for content in ("{ 这不是 json", json.dumps({"stores": {}})):
            with open(reg, "w", encoding="utf-8") as f:
                f.write(content)
            ver = self._call("version", {})
            self.assertFalse(ver["ok"], (content, ver))
            self.assertIn("registry", ver.get("error", ""))
            bind = self._call("bind", {"cwd": self.root, "name": "should-fail"})
            self.assertFalse(bind["ok"], (content, bind))
            self.assertIn("fail closed", bind.get("error", ""))
        # 对照：仅当文件不存在时才返回 None（ok:true）
        os.remove(reg)
        ver = self._call("version", {})
        self.assertTrue(ver["ok"], ver)
        self.assertIsNone(ver["registrySchema"])


class TestNotesAndTimelineCommands(BridgeCase):
    def _bind(self, name="nb"):
        res = self._call("bind", {"cwd": self.root, "name": name})
        self.assertTrue(res["ok"], res)
        return res["project"]["id"]

    def test_notes_and_annotate_roundtrip(self):
        pid = self._bind()
        rec = self._call("record", {"scope": "project", "storeId": pid,
                                    "tool": "notebook", "content": "周五发版前跑全量测试",
                                    "summary": "发版纪律", "keywords": ["发版"],
                                    "entry_type": "约定", "source": "self",
                                    "pinned": True})
        self.assertTrue(rec["ok"], rec)
        notes = self._call("notes", {"scope": "project", "storeId": pid})
        self.assertTrue(notes["ok"])
        self.assertTrue(notes["entries"])
        entry_id = notes["entries"][0]["id"]
        # 批注（ref 寻址）
        anno = self._call("annotate", {"scope": "project", "storeId": pid,
                                       "ref": entry_id, "text": "上次漏跑导致回滚"})
        self.assertTrue(anno["ok"], anno)
        self.assertIn("批注已追加", anno["message"])
        # 批注（行号寻址）
        line_no = notes["entries"][0]["line"]
        anno2 = self._call("annotate", {"scope": "project", "storeId": pid,
                                        "line_no": line_no, "text": "再补一句"})
        self.assertTrue(anno2["ok"])
        # 关键词检索
        hit = self._call("notes", {"scope": "project", "storeId": pid,
                                   "query": "回滚"})
        self.assertTrue(hit["ok"])
        # scope 隔离：另一个项目库查不到数据；cwd 需位于首个绑定目录的子树之外，
        # 否则 _ensure_project_unlocked 的最长前缀匹配会复用第一个库
        beta_dir = os.path.join(self.base, self._testMethodName + "-beta")
        os.makedirs(beta_dir, exist_ok=True)
        res2 = self._call("bind", {"cwd": beta_dir, "name": "beta"})
        pid2 = res2["project"]["id"]
        self.assertNotEqual(pid, pid2)
        notes2 = self._call("notes", {"scope": "project", "storeId": pid2})
        self.assertTrue(notes2["ok"])
        self.assertEqual(notes2["entries"], [])

    def test_timeline_commands(self):
        pid = self._bind()
        self._call("record", {"scope": "project", "storeId": pid, "tool": "note",
                              "text": "时间线手记", "date": "2026-12-16",
                              "slot": "上午"})
        sk = self._call("timeline_skeleton", {"scope": "project", "storeId": pid,
                                              "today": "2026-12-16"})
        self.assertTrue(sk["ok"])
        self.assertIn("今天", sk["text"])
        month = self._call("timeline_month", {"scope": "project", "storeId": pid,
                                              "month": "2026-12"})
        self.assertTrue(month["ok"])
        search = self._call("timeline_search", {"scope": "project", "storeId": pid,
                                                "query": "时间线手记"})
        self.assertTrue(search["ok"])
        self.assertIn("时间线手记", search["text"])

    def test_derived_list_and_approve_flow(self):
        pid = self._bind()
        rec = self._call("record", {"scope": "project", "storeId": pid,
                                    "tool": "summary", "content": "这个项目的构建脚本是 gradle",
                                    "keywords": ["构建"], "topic": "工程",
                                    "session_id": "s-x",
                                    "request_id": "req-dl-1"})
        self.assertTrue(rec["ok"])
        entry = rec["entry"]
        self.assertEqual(entry["status"], "derived")
        # 该条目出现在 derived_list，不在 candidate 通道
        dl = self._call("derived_list", {"storeId": pid})
        self.assertTrue(dl["ok"])
        ids = [e["id"] for e in dl["entries"]]
        self.assertIn(entry["id"], ids)
        cands = self._call("candidates", {"storeId": pid})
        self.assertNotIn(entry["id"], [e["id"] for e in cands["entries"]])
        # 批准派生条目后状态转为 active / user_approved；只有人工操作才标记 trusted
        ap = self._call("approve", {"storeId": pid, "id": entry["id"]})
        self.assertTrue(ap["ok"], ap)
        self.assertEqual(ap["entry"]["status"], "active")
        self.assertEqual(ap["entry"]["admission_decision"], "user_approved")
        # 批准后进默认召回，退出待审列表
        rc = self._call("recall", {"storeId": pid, "query": "gradle"})
        self.assertIn(entry["id"], [h["id"] for h in rc["hits"]])
        dl2 = self._call("derived_list", {"storeId": pid})
        self.assertNotIn(entry["id"], [e["id"] for e in dl2["entries"]])
        # 幂等重复批准
        ap2 = self._call("approve", {"storeId": pid, "id": entry["id"]})
        self.assertTrue(ap2["ok"])
        # reject 派生条目
        rec2 = self._call("record", {"scope": "project", "storeId": pid,
                                     "tool": "summary", "content": "再猜一条派生记忆",
                                     "session_id": "s-x"})
        rj = self._call("reject", {"storeId": pid, "id": rec2["entry"]["id"]})
        self.assertTrue(rj["ok"])
        self.assertEqual(rj["entry"]["status"], "rejected")


class TestInjectNotes(BridgeCase):
    def test_inject_appends_scope_notes(self):
        res = self._call("ensure", {"session_id": "s-inj", "cwd": self.root})
        self.assertTrue(res["ok"])
        bind = self._call("bind", {"cwd": self.root, "name": "inj"})
        pid = bind["project"]["id"]
        self._call("record", {"scope": "project", "storeId": pid,
                              "tool": "notebook", "content": "注入验证：钉选条目",
                              "summary": "钉选", "keywords": ["注入"],
                              "entry_type": "约定", "source": "self",
                              "pinned": True})
        base = self._call("inject", {"session_id": "s-inj",
                                     "project_store_id": pid})
        with_notes = self._call("inject", {"session_id": "s-inj",
                                           "project_store_id": pid,
                                           "include_notes": True,
                                           "query": "钉选"})
        self.assertTrue(with_notes["ok"])
        self.assertIn("注入验证：钉选条目", with_notes["text"])
        self.assertGreater(len(with_notes["text"]), len(base["text"]))
        # 不开 include_notes：不追加手记
        self.assertNotIn("注入验证：钉选条目", base["text"])
        # scope 无法解析（未绑定项目的库）时注入不报错，仅不追加
        lonely = self._call("inject", {"session_id": "s-inj",
                                       "include_notes": True,
                                       "project_store_id": "no-such-store"})
        self.assertTrue(lonely["ok"])
        self.assertNotIn("注入验证：钉选条目", lonely["text"])


if __name__ == "__main__":
    unittest.main()
