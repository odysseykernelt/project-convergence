# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""工具提示模板与锚提案（上下文版）测试。

运行：python -m unittest tests.test_tool_prompts -v   （工作目录为项目根）
"""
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

from runtime import persona  # noqa: E402
from runtime import tiered  # noqa: E402
from runtime import tool_prompts as tp  # noqa: E402


class TestToolPrompts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 独占的 tempfile 目录，不写入父目录的 .conv-glm1-tests/
        cls.base = tempfile.mkdtemp(prefix="conv-tool-prompts-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self.dir = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir, exist_ok=True)

    # ---------- 默认模板 ----------

    def test_default_templates_cover_all_tools_and_render_clean(self):
        for t in tp.TOOL_IDS:
            md = tp.default_md(t)
            self.assertTrue(md.strip(), t)
            clean, warn = tp.validate_md(md)
            self.assertIsNone(warn, t)
            rendered = tp.render_md(clean)
            self.assertNotIn("{{", rendered, "%s 渲染后不应残留占位符" % t)

    def test_default_md_unknown_tool_rejected(self):
        with self.assertRaises(ValueError):
            tp.default_md("nope")

    def test_validate_md_empty_rejected(self):
        for bad in ("", "   ", None):
            with self.assertRaises(ValueError) as cm:
                tp.validate_md(bad)
            self.assertEqual(str(cm.exception), "模板不能为空")

    def test_validate_md_unknown_placeholder_rejected(self):
        with self.assertRaises(ValueError) as cm:
            tp.validate_md("你好 {{NOPE_X}}")
        self.assertEqual(str(cm.exception), "未知占位符：{{NOPE_X}}")

    def test_validate_md_warns_over_4000_but_accepts(self):
        md = "好" * 4001
        clean, warn = tp.validate_md(md)
        self.assertEqual(clean, md)
        self.assertTrue(warn)

    def test_validate_md_accepts_persona_placeholders(self):
        md = "写给 {{OWNER_NAME}}：{{NOTEBOOK_NAME}}"
        clean, warn = tp.validate_md(md)
        self.assertIsNone(warn)
        self.assertEqual(tp.render_md(clean),
                         persona.render("写给 {{OWNER_NAME}}：{{NOTEBOOK_NAME}}"))

    def test_render_md_falls_back_to_raw_on_error(self):
        self.assertEqual(tp.render_md("abc {{UNKNOWN_TT}}"), "abc {{UNKNOWN_TT}}")

    # ---------- 模板 CRUD ----------

    def test_list_defaults_then_save_restore_history(self):
        tools = tp.list_tool_prompts(self.dir)
        self.assertEqual([t["id"] for t in tools], list(tp.TOOL_IDS))
        note = tools[0]
        self.assertTrue(note["isDefault"])
        self.assertTrue(note["enabled"])
        self.assertEqual(note["title"], tp.TOOL_TITLES["note"])

        custom = "随手记自定义模板 {{OWNER_NAME}}"
        res = tp.save_tool_prompt(self.dir, "note", md=custom)
        self.assertIsNone(res["warning"])
        note2 = res["tool"]
        self.assertFalse(note2["isDefault"])
        self.assertEqual(note2["md"], custom)
        self.assertNotIn("{{", note2["rendered"])
        self.assertTrue(note2["updatedAt"])

        res = tp.save_tool_prompt(self.dir, "note", title="随手记改", enabled=False)
        self.assertEqual(res["tool"]["title"], "随手记改")
        self.assertFalse(res["tool"]["enabled"])

        # 首次保存时没有旧版本可覆盖，历史为空；再次保存后出现归档版本
        self.assertEqual(tp.tool_prompt_history(self.dir, "note")["versions"], [])
        tp.save_tool_prompt(self.dir, "note", md="第二版 {{OWNER_NAME}}")
        versions = tp.tool_prompt_history(self.dir, "note")["versions"]
        self.assertEqual([v["md"] for v in versions],
                         ["随手记自定义模板 {{OWNER_NAME}}", ])   # 归档的是被替换的旧版

        res = tp.restore_tool_prompt(self.dir, "note")
        self.assertTrue(res["tool"]["isDefault"])
        # restore 后历史版本仍可查询（覆盖版先归档再移除）
        versions = tp.tool_prompt_history(self.dir, "note")["versions"]
        self.assertEqual([v["md"] for v in versions],
                         ["第二版 {{OWNER_NAME}}", "随手记自定义模板 {{OWNER_NAME}}"])

    def test_save_md_warn_over_4000(self):
        _, warn = tp.save_tool_prompt(self.dir, "summary", md="长" * 4001)
        self.assertTrue(warn)

    def test_save_unknown_tool_rejected(self):
        with self.assertRaises(ValueError):
            tp.save_tool_prompt(self.dir, "nope", md="x {{OWNER_NAME}}")

    def test_save_title_limit_30(self):
        with self.assertRaises(ValueError):
            tp.save_tool_prompt(self.dir, "note", title="标" * 31)

    def test_save_bad_md_rejected_leaves_default(self):
        with self.assertRaises(ValueError):
            tp.save_tool_prompt(self.dir, "note", md="")
        with self.assertRaises(ValueError):
            tp.save_tool_prompt(self.dir, "note", md="坏模板 {{NOT_A_THING}}")
        self.assertTrue(tp.list_tool_prompts(self.dir)[0]["isDefault"])

    # ---------- 锚提案 ----------

    def test_anchor_proposal_flow(self):
        self.assertEqual(tp.list_anchor_proposals(self.dir), [])
        p = tp.add_anchor_proposal(self.dir, "preface", "我是谁（新前言）",
                                   scope="persona", reason="想更正一句")
        self.assertEqual(p["status"], "pending")
        self.assertTrue(p["id"].startswith("prop-"))
        self.assertEqual(p["scope"], "persona")
        self.assertEqual(p["createdBy"], "agent")
        # 未裁决不写锚文件
        self.assertFalse(os.path.exists(tp.anchor_path(self.dir, "preface")))

        with self.assertRaises(ValueError):
            tp.decide_anchor_proposal(self.dir, "prop-none", "approve")

        p2 = tp.decide_anchor_proposal(self.dir, p["id"], "reject")
        self.assertEqual(p2["status"], "rejected")
        self.assertEqual(p2["decidedBy"], "user")
        with self.assertRaises(ValueError):
            tp.decide_anchor_proposal(self.dir, p["id"], "approve")

        p3 = tp.add_anchor_proposal(self.dir, "rules", "规矩一\n规矩二", scope="persona")
        p3 = tp.decide_anchor_proposal(self.dir, p3["id"], "approve")
        self.assertEqual(p3["status"], "approved")
        with open(tp.anchor_path(self.dir, "rules"), "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("规矩一", content)

        # 列表按时间从新到旧，并支持 status 过滤
        self.assertEqual([x["id"] for x in tp.list_anchor_proposals(self.dir)],
                         [p3["id"], p["id"]])
        self.assertEqual([x["id"] for x in tp.list_anchor_proposals(self.dir, status="pending")], [])
        self.assertEqual([x["id"] for x in tp.list_anchor_proposals(self.dir, status="approved")],
                         [p3["id"]])

        # 超限 approve 报错且不落盘
        p4 = tp.add_anchor_proposal(self.dir, "preface", "x" * (tiered.PREFACE_MAX_CHARS + 1),
                                    scope="persona")
        with self.assertRaises(ValueError):
            tp.decide_anchor_proposal(self.dir, p4["id"], "approve")
        self.assertFalse(os.path.exists(tp.anchor_path(self.dir, "preface")))

        # 二次 approve：旧锚归档
        p5 = tp.add_anchor_proposal(self.dir, "rules", "规矩三", scope="persona")
        tp.decide_anchor_proposal(self.dir, p5["id"], "approve")
        arc = os.path.join(self.dir, "anchors", "archive", "rules")
        self.assertEqual(len(os.listdir(arc)), 1)

        # decision 值非法时报错
        p6 = tp.add_anchor_proposal(self.dir, "profile", "新人设 {{OWNER_NAME}}", scope="persona")
        with self.assertRaises(ValueError):
            tp.decide_anchor_proposal(self.dir, p6["id"], "maybe")

    def test_add_proposal_unknown_kind_rejected(self):
        with self.assertRaises(ValueError):
            tp.add_anchor_proposal(self.dir, "diary", "x", scope="persona")

    # ---------- validate_anchor（tiered 侧） ----------

    def test_validate_anchor_limits(self):
        self.assertEqual(tiered.validate_anchor("preface", "a" * tiered.PREFACE_MAX_CHARS),
                         (True, ""))
        ok, err = tiered.validate_anchor("preface", "a" * (tiered.PREFACE_MAX_CHARS + 1))
        self.assertFalse(ok)
        self.assertTrue(err)

        self.assertEqual(tiered.validate_anchor("profile", "a" * tiered.PROFILE_MAX_CHARS),
                         (True, ""))
        ok, _ = tiered.validate_anchor("profile", "a" * (tiered.PROFILE_MAX_CHARS + 1))
        self.assertFalse(ok)

        ok, _ = tiered.validate_anchor("rules", "\n".join(["l"] * tiered.RULES_MAX_LINES))
        self.assertTrue(ok)
        ok, err = tiered.validate_anchor("rules", "\n".join(["l"] * (tiered.RULES_MAX_LINES + 1)))
        self.assertFalse(ok)
        self.assertIn("行", err)

        ok, _ = tiered.validate_anchor("rules", "a" * (tiered.RULES_MAX_CHARS + 1))
        self.assertFalse(ok)

        ok, err = tiered.validate_anchor("nope", "x")
        self.assertFalse(ok)
        self.assertIn("未知锚类型", err)

        ok, err = tiered.validate_anchor("preface", "  ")
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
