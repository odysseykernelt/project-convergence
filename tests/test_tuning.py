# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""约束配置消费面测试：runtime.tuning 读取 ConstraintPort 写入的值。

运行：python -m unittest discover -s tests -v   （工作目录为项目根）
"""
import ast
import os
import shutil
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _tiered_constants():
    """读 tiered.py 的模块级常量（不 import tiered，免得触到初始化副作用）。"""
    out = {}
    with open(os.path.join(ROOT, "runtime", "tiered.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    try:
                        out[target.id] = ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        pass
    return out


class TestTuning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="pc_tuning_")
        os.environ["AGENT_DATA_DIR"] = cls.base
        if ROOT not in __import__("sys").path:
            __import__("sys").path.insert(0, ROOT)
        from core.constraints import ConstraintLayer
        from runtime import tuning
        # 同进程运行整套测试时，runtime 可能已先被其他用例导入；此处把约束记录路径固定到本用例的
        # 临时目录，不依赖模块首次导入时的 DATA_ROOT 快照。
        tuning.CONSTRAINTS_PATH = os.path.join(cls.base, "constraints.jsonl")
        cls.tuning = tuning
        cls.ConstraintLayer = ConstraintLayer

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self.path = os.path.join(self.base, "constraints.jsonl")
        if os.path.exists(self.path):
            os.remove(self.path)
        self.tuning._cache["stamp"] = None
        self.tuning._cache["snap"] = {}
        self.layer = self.ConstraintLayer(self.path)

    def test_knob_defaults_match_tiered_constants(self):
        consts = _tiered_constants()
        for key, meta in self.tuning.KNOBS.items():
            self.assertIn(key, consts, "KNOBS 里的 key 在 tiered.py 找不到同名常量")
            self.assertEqual(consts[key], meta["default"], key)

    def test_empty_ledger_uses_defaults(self):
        self.assertEqual(self.tuning.get("MEM_TOKEN_TRIGGER"),
                         self.tuning.KNOBS["MEM_TOKEN_TRIGGER"]["default"])
        self.assertEqual(self.tuning.source("MEM_TOKEN_TRIGGER"), "default")

    def test_slider_flows_into_tuning_and_refresh(self):
        self.layer.slider("MEM_TOKEN_TRIGGER", 15000, actor="developer",
                          reason="test", old_value=self.tuning.get("MEM_TOKEN_TRIGGER"))
        self.assertEqual(self.tuning.get("MEM_TOKEN_TRIGGER"), 15000)
        self.assertEqual(self.tuning.get_int("MEM_TOKEN_TRIGGER"), 15000)
        self.assertEqual(self.tuning.source("MEM_TOKEN_TRIGGER"), "ledger")
        ns = {}
        self.tuning.refresh(ns)
        self.assertEqual(ns["MEM_TOKEN_TRIGGER"], 15000)

    def test_float_knob(self):
        self.layer.slider("DECAY_TIME_W", 0.55, actor="developer",
                          reason="test", old_value=self.tuning.get("DECAY_TIME_W"))
        self.assertEqual(self.tuning.get("DECAY_TIME_W"), 0.55)
        self.assertEqual(self.tuning.get_float("DECAY_TIME_W"), 0.55)

    def test_invalid_ledger_value_falls_back_to_default(self):
        # 约束层不做范围校验，非法值可能已写入约束记录；消费侧必须回退默认值。
        self.layer.slider("MEM_TOKEN_TRIGGER", 999999999, actor="developer", reason="test")
        self.assertEqual(self.tuning.get("MEM_TOKEN_TRIGGER"),
                         self.tuning.KNOBS["MEM_TOKEN_TRIGGER"]["default"])
        self.assertEqual(self.tuning.source("MEM_TOKEN_TRIGGER"), "default")


if __name__ == "__main__":
    unittest.main()
