# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""人格层测试：占位符渲染、缺字段回退、识别正则随人格换词、数据根目录开关、三个出口已接线、
前端编辑接口（列出 / 读取 / 校验 / 保存 / 运行中切换）。

运行：python -m unittest discover -s tests
"""
import ast
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class _Stub(types.ModuleType):
    """可选的外部依赖不在仓库里（bili / lark_gateway），测试用空壳顶替。"""

    def __getattr__(self, name):
        return lambda *a, **kw: None


for _name in ("bili", "lark_gateway"):
    sys.modules.setdefault(_name, _Stub(_name))

from runtime import persona  # noqa: E402
from core import lexicon  # noqa: E402

try:  # 接线检查要导入参考运行时；它依赖 requests/websockets 等第三方包，没装时这些用例跳过
    from runtime import guards, tiered  # noqa: E402
    RUNTIME_DEPS = True
except ImportError:
    RUNTIME_DEPS = False


class RenderTests(unittest.TestCase):
    def test_double_and_single_brace_forms(self):
        name = persona._VALUES["AGENT_NAME"]
        self.assertEqual(persona.render("你是{{AGENT_NAME}}，{AGENT_NAME}在吗"), "你是%s，%s在吗" % (name, name))

    def test_survives_str_format(self):
        # 提示词模板经过 .format() 后双花括号会折成单花括号，渲染仍要认得
        self.assertEqual(persona.render("记进{{NOTEBOOK_NAME}}".format()), "记进笔记")

    def test_unknown_token_and_non_string_left_alone(self):
        self.assertEqual(persona.render("a {{NOPE}} b {NOPE} c {name} d"), "a {{NOPE}} b {NOPE} c {name} d")
        self.assertIsNone(persona.render(None))
        self.assertEqual(persona.render(5), 5)

    def test_render_obj_walks_containers(self):
        out = persona.render_obj({"m": ["记进{{NOTEBOOK_NAME}}"], "n": 1, "b": True})
        self.assertEqual(out, {"m": ["记进笔记"], "n": 1, "b": True})
        self.assertNotIn("{{", json.dumps(out, ensure_ascii=False))

    def test_topic_values_follow_table(self):
        self.assertEqual(persona.render("{{TOPIC_SLASH}}"), "/".join(persona.TOPIC_ORDER))
        self.assertEqual(persona.render("{{TOPIC_SAMPLE}}"), "/".join(persona.TOPIC_ORDER[:3]))
        self.assertEqual(persona.render("{{TOPIC_COUNT_CN}}词 {{TOPIC_CHOICE}}"), "八词 八选一")

    def test_known_facts_block_empty_when_unconfigured(self):
        self.assertEqual(persona._DEFAULTS["known_facts"], [])
        self.assertEqual(persona._VALUES["KNOWN_FACTS"], "")

    def test_known_facts_block_numbered(self):
        saved = persona.PERSONA["known_facts"]
        persona.PERSONA["known_facts"] = ["事实甲", "事实乙"]
        try:
            block = persona._facts_block()
        finally:
            persona.PERSONA["known_facts"] = saved
        self.assertIn("1. 事实甲\n2. 事实乙", block)
        self.assertIn(persona._VALUES["OWNER_PRONOUN"], block)


class PersonaFileTests(unittest.TestCase):
    """换人格：缺字段用代码默认值补，写了的字段整体替换。"""

    def _load(self, data):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "persona.json"), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.environ["PERSONA_DIR"] = td
            try:
                return importlib.reload(persona)
            finally:
                del os.environ["PERSONA_DIR"]

    def tearDown(self):
        importlib.reload(persona)

    def test_missing_fields_fall_back_to_defaults(self):
        self._load({"agent_name": "小北"})
        self.assertEqual(persona.PERSONA["agent_name"], "小北")
        self.assertEqual(persona.PERSONA["notebook_name"], persona._DEFAULTS["notebook_name"])
        self.assertEqual(len(persona.TOPIC_ORDER), len(persona._DEFAULT_TOPICS))

    def test_custom_topics_replace_table(self):
        self._load({"topics": [{"code": "工作", "long": "工作记录", "hints": ["任务"]},
                               {"code": "生活", "long": "生活琐事", "hints": ["买菜"]}]})
        self.assertEqual(persona.TOPIC_ORDER, ("工作", "生活"))
        self.assertEqual(persona.TOPIC_LONG_TO_CODE, {"工作记录": "工作", "生活琐事": "生活"})
        self.assertEqual(persona.render("{{TOPIC_SLASH}} / {{TOPIC_CHOICE}}"), "工作/生活 / 二选一")

    def test_unknown_persona_dir_falls_back_to_default(self):
        os.environ["PERSONA_DIR"] = os.path.join(tempfile.gettempdir(), "no_such_persona_dir_xyz")
        try:
            importlib.reload(persona)
            self.assertEqual(persona.PERSONA["agent_name"], persona._DEFAULTS["agent_name"])
        finally:
            del os.environ["PERSONA_DIR"]
            importlib.reload(persona)


class NotebookPatternTests(unittest.TestCase):
    def test_default_carrier_words(self):
        pat = persona.notebook_pattern()
        for text in ("记在笔记里", "写进笔记簿", "翻一下笔记本", "抄到笔记本"):
            self.assertRegex(text, pat, text)
        for text in ("记在日记里", "写进文档", "记在手册里"):
            self.assertNotRegex(text, pat, text)

    def test_pattern_follows_persona(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "persona.json"), "w", encoding="utf-8") as f:
                json.dump({"notebook_name": "手账", "notebook_aliases": ["账本"]}, f, ensure_ascii=False)
            os.environ["PERSONA_DIR"] = td
            try:
                importlib.reload(persona)
                self.assertRegex("记在手账里", persona.notebook_pattern())
                self.assertNotRegex("记在手册里", persona.notebook_pattern())
            finally:
                del os.environ["PERSONA_DIR"]
                importlib.reload(persona)


class PersonaApiTests(unittest.TestCase):
    """前端编辑接口：在临时人格目录上列出 / 读取 / 校验 / 保存 / 运行中切换。"""

    TOPICS = [{"code": "工作", "long": "工作记录", "hints": ["任务"]},
              {"code": "生活", "long": "生活琐事", "hints": ["买菜"]}]
    WORK = {"agent_name": "W", "topics": TOPICS, "people_topic": "生活"}

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="pc_persona_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.saved_root, self.saved_active = persona.PERSONAS_ROOT, dict(persona._ACTIVE)
        persona.PERSONAS_ROOT = self.root
        if os.path.dirname(persona._ACTIVE["dir"]) == self.saved_root:   # 当前人格来自人格根目录：跟着挪到临时目录
            persona._ACTIVE["dir"] = os.path.join(self.root, persona._ACTIVE["name"])
        if RUNTIME_DEPS:
            # 前面的用例 reload 过 persona，切换通知的登记随之清空；按运行时导入时的顺序重新登记
            for refresher in (tiered._refresh_persona, guards._refresh_carrier_words):
                persona.on_change(refresher)

    def tearDown(self):
        persona.PERSONAS_ROOT = self.saved_root
        persona._apply(self.saved_active["name"], self.saved_active["dir"])

    def _read(self, name):
        with open(persona.persona_file(name), encoding="utf-8") as f:
            return json.load(f)

    def test_list_and_get_before_any_file_exists(self):
        self.assertEqual(persona.list_personas(), [{"name": "default", "active": True, "exists": False}])
        got = persona.describe()
        self.assertEqual((got["name"], got["active"], got["exists"]), ("default", True, False))
        self.assertEqual(got["data"], persona.default_config())

    def test_validate_reports_each_problem(self):
        errs = persona.validate({"agent_name": 5, "topics": []})
        self.assertEqual(len(errs), 2, errs)
        self.assertIn("agent_name", errs[0])
        self.assertIn("topics", errs[1])
        self.assertIn("未知字段：nope", persona.validate({"nope": 1}))
        self.assertTrue(any("agent_name 超长" in e for e in persona.validate({"agent_name": "x" * 65})))
        self.assertIn("topics 里的code重复：a", persona.validate(
            {"topics": [{"code": "a", "long": "甲"}, {"code": "a", "long": "乙"}]}))
        self.assertTrue(any("people_topic" in e for e in persona.validate({"topics": self.TOPICS})))
        self.assertEqual(persona.validate({"topics": self.TOPICS, "people_topic": "生活"}), [])
        self.assertEqual(persona.validate(["not", "a", "dict"]), ["配置必须是 JSON 对象"])

    def test_save_rejects_invalid_and_writes_valid(self):
        with self.assertRaises(persona.PersonaError) as cm:
            persona.save("work", {"agent_name": ""})
        self.assertTrue(cm.exception.errors)
        self.assertFalse(os.path.exists(persona.persona_file("work")), "校验不过不落盘")
        with self.assertRaises(persona.PersonaError):
            persona.save("../escape", {"agent_name": "X"})

        got = persona.save("work", self.WORK, activate=False)
        self.assertEqual((got["exists"], got["active"]), (True, False))
        self.assertEqual(self._read("work"), self.WORK)
        self.assertEqual(persona.active_name(), "default")
        self.assertEqual(persona.PERSONA["agent_name"], persona._DEFAULTS["agent_name"])
        self.assertEqual(persona.list_personas()[1], {"name": "work", "active": False, "exists": True})

    def test_saving_active_persona_applies_and_null_resets(self):
        persona.save("default", {"agent_name": "小北"})
        self.assertEqual((persona.PERSONA["agent_name"], persona.render("{{AGENT_NAME}}")), ("小北", "小北"))

        persona.save("default", {"agent_name": None})
        self.assertEqual(self._read("default"), {}, "值为 null = 删掉该字段，回到缺省值")
        self.assertEqual(persona.PERSONA["agent_name"], persona._DEFAULTS["agent_name"])

        persona.save("default", {"agent_name": "只存不生效"}, activate=False)
        self.assertEqual(self._read("default"), {"agent_name": "只存不生效"})
        self.assertEqual(persona.PERSONA["agent_name"], persona._DEFAULTS["agent_name"])

    @unittest.skipUnless(RUNTIME_DEPS, "参考运行时的第三方依赖未安装")
    def test_activate_switches_in_place_and_refreshes_snapshots(self):
        from runtime import tools
        persona.on_change(tools._refresh_note_hints)
        persona.save("default", {})   # 临时目录里还没有 default 的配置文件：先建一份（内容全走缺省值）
        persona.save("work", dict(self.WORK, notebook_name="手账"))
        held, held_values = persona.PERSONA, persona._VALUES

        persona.activate("work")
        self.assertIs(persona.PERSONA, held)            # 原地换：持有这个 dict 的模块不用重新导入
        self.assertIs(persona._VALUES, held_values)
        self.assertEqual(persona.render("{{AGENT_NAME}}：{{TOPIC_SLASH}} {{TOPIC_CHOICE}}"), "W：工作/生活 二选一")
        self.assertEqual(persona.TOPIC_LONG_TO_CODE, {"工作记录": "工作", "生活琐事": "生活"})
        # 导入时取过词表快照的模块，经切换通知重新取值
        self.assertEqual((tiered.TOPIC_ORDER, tiered.L3_TOPIC_CODES), (("工作", "生活"), persona.TOPIC_LONG_TO_CODE))
        self.assertEqual((tiered._L3_TOPIC_HINTS["工作"], tiered.L3_CORE_DEFAULT["identity"]), (("任务",), "W"))
        self.assertIn("手账", guards._CLAIM_WRITE_RE.pattern)
        self.assertIn("手账", guards._CLAIM_READ_RE.pattern)
        self.assertIn("手账", guards._QUOTE_ATTRIB_RE.pattern)
        self.assertEqual(tools._NOTE_REQUEST_HINTS[:2], ("手账", "笔记本"))

        persona.activate("default")
        self.assertEqual((tiered.TOPIC_ORDER, persona.PERSONA["agent_name"]),
                         (persona.TOPIC_ORDER, persona._DEFAULTS["agent_name"]))

    @unittest.skipUnless(RUNTIME_DEPS, "参考运行时的第三方依赖未安装")
    def test_activate_unknown_persona_rejected(self):
        with self.assertRaises(persona.PersonaNotFound):
            persona.activate("no_such_persona")

    def test_broken_file_falls_back_field_by_field(self):
        os.makedirs(os.path.join(self.root, "default"))
        with open(persona.persona_file("default"), "w", encoding="utf-8") as f:
            json.dump({"agent_name": 5, "topics": "abc", "notebook_aliases": "笔记",
                       "agent_brief": "简介"}, f, ensure_ascii=False)
        persona.activate("default")
        self.assertEqual(persona.PERSONA["agent_brief"], "简介")
        self.assertEqual(persona.PERSONA["agent_name"], persona._DEFAULTS["agent_name"])
        self.assertEqual(persona.PERSONA["notebook_aliases"], persona._DEFAULTS["notebook_aliases"])
        self.assertEqual(persona.TOPIC_ORDER, tuple(t[0] for t in persona._DEFAULT_TOPICS))

        with open(persona.persona_file("default"), "w", encoding="utf-8") as f:
            f.write("{not json")
        persona.activate("default")
        self.assertEqual(persona.PERSONA, persona.default_config())

    def test_handle_request_maps_status_codes(self):
        code, payload, reason = persona.handle_request({"op": "list"})
        self.assertEqual((code, reason), (200, ""))
        self.assertEqual(payload, {"active": "default", "personas": [{"name": "default", "active": True, "exists": False}]})
        self.assertEqual(persona.handle_request({"op": "get", "name": "work"})[0], 200)
        self.assertFalse(persona.handle_request({"op": "get", "name": "work"})[1]["exists"])

        code, payload, reason = persona.handle_request({"op": "save", "name": "work", "data": {"agent_name": ""}})
        self.assertEqual((code, reason), (400, "bad_persona"))
        self.assertTrue(payload["errors"])
        self.assertEqual(persona.handle_request({"op": "save", "name": "work"})[0], 400, "缺 data")
        self.assertEqual(persona.handle_request({"op": "save", "data": {}})[0], 400, "缺 name")
        res = persona.handle_request({"op": "activate", "name": "work"})
        self.assertEqual((res[0], res[2]), (404, "persona_not_found"))
        self.assertEqual(persona.handle_request({"op": "nope"})[0], 400)

        code, payload, _ = persona.handle_request(
            {"op": "save", "name": "work", "data": {"agent_name": "W"}, "activate": False})
        self.assertEqual((code, payload["data"]["agent_name"], payload["active"]), (200, "W", False))
        code, payload, _ = persona.handle_request({"op": "activate", "name": "work"})
        self.assertEqual((code, payload["active"], persona.PERSONA["agent_name"]), (200, True, "W"))

    def test_init_data_creates_default_persona_placeholder(self):
        import init_data
        td = tempfile.mkdtemp(prefix="pc_init_")
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        init_data.init(td)
        with open(os.path.join(td, "personas", "default", "persona.json"), encoding="utf-8") as f:
            shipped = json.load(f)
        self.assertEqual(shipped, persona.default_config())
        self.assertEqual(persona.validate(shipped), [])
        self.assertEqual(persona._build(shipped), persona._build({}), "占位文件与代码缺省值是同一份生效配置")


class WiringTests(unittest.TestCase):
    """静态核对：三个出口都过渲染；落盘的数据值不留占位符；HTTP 命令接口接到人格接口。"""

    def _tree(self, rel):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            return ast.parse(f.read())

    def _func(self, tree, name):
        return next(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)

    def _calls(self, fn):
        out = set()
        for n in ast.walk(fn):
            if isinstance(n, ast.Call):
                f = n.func
                out.add(f.id if isinstance(f, ast.Name) else getattr(f, "attr", ""))
        return out

    def test_three_exits_render(self):
        calls = self._calls
        self.assertIn("render_obj", calls(self._func(self._tree("runtime/llm.py"), "llm_post")))
        self.assertIn("render_obj", calls(self._func(self._tree("runtime/onebot.py"), "_send_checked")))
        self.assertIn("render", calls(self._func(self._tree("runtime/logging_sec.py"), "log_msg")))

    @unittest.skipUnless(RUNTIME_DEPS, "参考运行时的第三方依赖未安装")
    def test_topic_tables_come_from_persona(self):
        from runtime import tiered
        # 用相等比较：前面的用例 reload 过 persona，模块级快照仍指向旧对象，值必须一致
        self.assertEqual(tiered.TOPIC_ORDER, persona.TOPIC_ORDER)
        self.assertEqual(tiered.L3_TOPIC_CODES, persona.TOPIC_LONG_TO_CODE)
        self.assertEqual(tiered.persona.PERSONA["people_topic"], persona.PERSONA["people_topic"])
        self.assertEqual(tiered.L3_CORE_DEFAULT["identity"], persona.PERSONA["agent_name"])
        self.assertNotIn("{{", json.dumps(tiered.L3_CORE_DEFAULT, ensure_ascii=False))
        self.assertIn(persona.PERSONA["notebook_name"], guards._CLAIM_WRITE_RE.pattern)

    def test_http_route_uses_persona_handler(self):
        do_post = self._func(self._tree("coc_pc_napcat.py"), "do_POST")
        self.assertIn("handle_request", self._calls(do_post))
        strings = [n.value for n in ast.walk(do_post) if isinstance(n, ast.Constant)]
        self.assertIn("/persona", strings)

    def test_default_topics_match_core_seeds(self):
        seeds = [tuple(x) for x in lexicon.SEED_BLOCKS]
        self.assertEqual([(long, code) for code, long, _ in persona._DEFAULT_TOPICS], seeds)

    @unittest.skipUnless(RUNTIME_DEPS, "参考运行时的第三方依赖未安装")
    def test_data_root_env_moves_data_files(self):
        with tempfile.TemporaryDirectory() as td:
            code = ("import sys;sys.path.insert(0,%r);import os;os.environ['AGENT_DATA_DIR']=%r;"
                    "from runtime import config,notes,degeneration,persona;print(config.LOG_FILE);print(notes.NOTES_FILE);"
                    "print(degeneration.LOG_DIR);print(persona.PERSONAS_ROOT)") % (ROOT, td)
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace")
            lines = [x for x in out.stdout.splitlines() if x.strip()]
            self.assertEqual(len(lines), 4, out.stderr[-600:])
            for line in lines:
                self.assertTrue(os.path.abspath(line).startswith(os.path.abspath(td)), line)


if __name__ == "__main__":
    unittest.main()
