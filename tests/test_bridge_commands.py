# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""bridge 命令（tool_prompts / record / anchor_proposals*）端到端测试。

运行：python -m unittest tests.test_bridge_commands -v   （工作目录为项目根）
每个用例子进程调起 dsh-convergence-memory/python/bridge.py，stdin JSON → stdout JSON。
"""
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

BRIDGE = os.path.join(ROOT, "dsh-convergence-memory", "python", "bridge.py")


class TestBridgeCommands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 测试数据放在临时目录；子进程通过 --data 显式传入数据目录，不在仓库根生成数据。
        cls.base = tempfile.mkdtemp(prefix="conv-glm1-bridge-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self.root = os.path.join(self.base, self._testMethodName, "mem")
        self.data = os.path.join(self.base, self._testMethodName, "data")
        shutil.rmtree(os.path.dirname(self.root), ignore_errors=True)
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.data, exist_ok=True)
        self.workdir = os.path.join(self.base, self._testMethodName, "work", "alpha")
        os.makedirs(self.workdir, exist_ok=True)

    def _call(self, command, payload=None):
        proc = subprocess.run(
            [sys.executable, BRIDGE, "--repo", ROOT, "--root", self.root,
             "--data", self.data, command],
            input=json.dumps(payload or {}).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        if proc.returncode != 0:
            raise AssertionError("bridge 退出码 %s：%s" % (proc.returncode,
                                                          proc.stderr.decode("utf-8", "replace")))
        return json.loads(proc.stdout.decode("utf-8"))

    def _project_store(self):
        res = self._call("bind", {"cwd": self.workdir})
        self.assertTrue(res["ok"])
        return res["project"]["id"]

    def _persona_store(self):
        res = self._call("status", {"create_persona": True, "persona_name": "小七"})
        self.assertTrue(res["ok"])
        personas = [s for s in res["stores"] if s.get("kind") == "persona"]
        self.assertEqual(len(personas), 1)
        return personas[0]["id"]

    # ---------- tool_prompts ----------

    def test_tool_prompts_list_save_restore_history(self):
        pid = self._persona_store()
        res = self._call("tool_prompts", {"scope": "persona"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["scope"], "persona")
        self.assertEqual(res["store"]["id"], pid)
        tools = res["tools"]
        self.assertEqual([t["id"] for t in tools],
                         ["note", "summary", "notebook", "preface", "profile", "rules"])
        self.assertTrue(all(t["isDefault"] for t in tools))
        self.assertTrue(all(t["rendered"] for t in tools))
        self.assertNotIn("{{", tools[0]["rendered"])

        res = self._call("tool_prompts_save", {
            "scope": "persona", "tool": "note", "md": "随手记自定义 {{OWNER_NAME}}"})
        self.assertTrue(res["ok"])
        self.assertFalse(res["tool"]["isDefault"])

        res = self._call("tool_prompts_save", {
            "scope": "persona", "tool": "note", "title": "随手记改", "enabled": False})
        self.assertEqual(res["tool"]["title"], "随手记改")
        self.assertFalse(res["tool"]["enabled"])

        # 首次保存没有历史版本，再次保存后出现上一版归档
        hist = self._call("tool_prompts_history", {"scope": "persona", "tool": "note"})
        self.assertEqual(hist["versions"], [])
        self._call("tool_prompts_save", {"scope": "persona", "tool": "note",
                                         "md": "第二版 {{OWNER_NAME}}"})
        hist = self._call("tool_prompts_history", {"scope": "persona", "tool": "note"})
        self.assertEqual([v["md"] for v in hist["versions"]], ["随手记自定义 {{OWNER_NAME}}"])

        res = self._call("tool_prompts_restore", {"scope": "persona", "tool": "note"})
        self.assertTrue(res["tool"]["isDefault"])
        hist = self._call("tool_prompts_history", {"scope": "persona", "tool": "note"})
        self.assertEqual([v["md"] for v in hist["versions"]],
                         ["第二版 {{OWNER_NAME}}", "随手记自定义 {{OWNER_NAME}}"])

        # 错误路径：未知工具 / 坏模板 / scope 非法
        res = self._call("tool_prompts_save", {"scope": "persona", "tool": "nope", "md": "x"})
        self.assertFalse(res["ok"])
        self.assertIn("未知工具", res["error"])
        res = self._call("tool_prompts_save", {"scope": "persona", "tool": "note", "md": ""})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "模板不能为空")
        res = self._call("tool_prompts", {"scope": "team"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "scope 只能是 persona 或 project")

    def test_tool_prompts_no_project_store_error(self):
        res = self._call("tool_prompts", {"scope": "project"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "缺少项目记忆库 store_id/当前会话未绑定项目")

    # ---------- record ----------

    def test_record_note_summary_notebook_on_project_scope(self):
        pid = self._project_store()
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "note",
                                    "text": "他周五要交稿", "date": "2026-12-16", "slot": "上午"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["tool"], "note")
        self.assertEqual(res["entry"]["date"], "2026-12-16")
        self.assertEqual(res["entry"]["slot"], "上午")
        self.assertTrue(res["entry"]["id"])
        self.assertIn("上午·写#" + res["entry"]["id"], res["entry"]["line"])
        rolling = os.path.join(self.root, "stores", pid, "agent_memory", "qa_rolling.txt")
        with open(rolling, "r", encoding="utf-8") as f:
            self.assertIn("· 2026-12-16 上午·写#" + res["entry"]["id"] + "｜他周五要交稿",
                          f.read())

        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "summary",
                                    "content": "本周在赶交稿，周日截止",
                                    "keywords": ["交稿"], "topic": "工作",
                                    "session_id": "s-bridge"})
        self.assertTrue(res["ok"])
        entry = res["entry"]
        self.assertTrue(entry["id"].startswith("self-"))
        # 无用户原话佐证时为低信任派生，默认不召回
        self.assertEqual(entry["status"], "derived")
        self.assertEqual(entry["origin"], "agent_summary")
        self.assertEqual(entry["trust"], "low")
        self.assertTrue(entry["derived"])
        self.assertEqual(entry["admission_decision"], "model_derived_unverified")
        self.assertEqual(entry["source"]["kind"], "record_tool")
        self.assertEqual(entry["source"]["session_id"], "s-bridge")
        self.assertTrue(entry["date"])

        # 派生条目不出现在默认 recall 结果中
        res = self._call("recall", {"storeId": pid, "query": "交稿"})
        self.assertTrue(res["ok"])
        hit_ids = [h["id"] for h in res["hits"]]
        self.assertNotIn(entry["id"], hit_ids)

        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "notebook",
                                    "content": "他一直习惯先看结论",
                                    "summary": "先看结论", "keywords": ["习惯"],
                                    "type": "关于他", "source": "self"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["tool"], "notebook")
        self.assertTrue(res["entry"]["summary"])
        notes_path = os.path.join(self.root, "stores", pid, "agent_memory", "agent_notes.md")
        self.assertTrue(os.path.exists(notes_path))
        with open(notes_path, "r", encoding="utf-8") as f:
            self.assertIn("他一直习惯先看结论", f.read())
        index_path = os.path.join(self.root, "stores", pid, "agent_memory", "agent_notes.index.json")
        self.assertTrue(os.path.exists(index_path))

        # 错误路径：session scope / 未知工具 / 空 content
        res = self._call("record", {"scope": "session", "tool": "summary", "content": "x"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "记录工具只支持 persona / project 两个 scope")
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "diary", "content": "x"})
        self.assertFalse(res["ok"])
        self.assertIn("未知工具", res["error"])
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "summary", "content": "  "})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "小结内容不能为空")
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "summary", "content": "长" * 2001})
        self.assertFalse(res["ok"])

    def test_record_notebook_validation_and_dedup(self):
        pid = self._project_store()
        payload = {"scope": "project", "storeId": pid, "tool": "notebook",
                   "content": "第一页内容",
                   "summary": "一页", "keywords": ["a"], "source": "self"}
        self.assertTrue(self._call("record", payload)["ok"])
        res = self._call("record", payload)   # 重复内容被去重逻辑拒绝
        self.assertFalse(res["ok"])
        self.assertIn("未重复写入", res["error"])
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "notebook",
                                    "content": "x" * 401, "source": "self"})
        self.assertFalse(res["ok"])

    def test_record_note_validation(self):
        pid = self._project_store()
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "note", "text": " "})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "内容不能为空")
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "note",
                                    "text": "长" * 401})
        self.assertFalse(res["ok"])
        self.assertIn("400", res["error"])
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "note",
                                    "text": "x", "slot": "半夜"})
        self.assertFalse(res["ok"])
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "note",
                                    "text": "x", "date": "2026/12/16"})
        self.assertFalse(res["ok"])

    # ---------- 锚提案 ----------

    def test_anchor_proposal_flow_via_bridge(self):
        pid = self._project_store()
        res = self._call("record", {"scope": "project", "storeId": pid, "tool": "preface",
                                    "content": "我是谁（桥测前言）", "reason": "更正",
                                    "request_id": "req-1"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["tool"], "preface")
        proposal = res["proposal"]
        self.assertEqual(proposal["status"], "pending")
        self.assertTrue(proposal["id"].startswith("prop-"))

        res = self._call("anchor_proposals", {"scope": "project", "storeId": pid})
        self.assertEqual([p["id"] for p in res["proposals"]], [proposal["id"]])
        res = self._call("anchor_proposals", {"scope": "project", "storeId": pid, "status": "pending"})
        self.assertEqual(len(res["proposals"]), 1)

        anchor_file = os.path.join(self.root, "stores", pid, "agent_memory",
                                   "anchors", "agent_preface.txt")
        self.assertFalse(os.path.exists(anchor_file))

        res = self._call("anchor_proposals_decide", {"scope": "project", "storeId": pid,
                                                     "id": proposal["id"],
                                                     "decision": "approve"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["proposal"]["status"], "approved")
        self.assertEqual(res["proposal"]["decidedBy"], "user")
        self.assertTrue(os.path.exists(anchor_file))
        with open(anchor_file, "r", encoding="utf-8") as f:
            self.assertIn("桥测前言", f.read())

        res = self._call("anchor_proposals_decide", {"scope": "project", "storeId": pid,
                                                     "id": proposal["id"],
                                                     "decision": "approve"})
        self.assertFalse(res["ok"])
        self.assertIn("已处理过", res["error"])

        res = self._call("anchor_proposals_decide", {"scope": "project", "storeId": pid,
                                                     "id": "prop-none",
                                                     "decision": "reject"})
        self.assertFalse(res["ok"])
        self.assertIn("没有这个提案", res["error"])

    def test_persona_scope_by_persona_id(self):
        self._persona_store()
        # 按名称解析，仅在唯一匹配时使用
        res = self._call("record", {"scope": "persona", "persona_id": "小七",
                                    "tool": "note", "text": "人格库手写",
                                    "date": "2026-12-16", "slot": "晚上"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["store"]["name"], "小七")
        # 名称不存在时报错
        res = self._call("record", {"scope": "persona", "persona_id": "不存在",
                                    "tool": "note", "text": "x"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "找不到人格记忆库：不存在")


if __name__ == "__main__":
    unittest.main()
