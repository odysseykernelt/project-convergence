# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""严格模式开关的生效路径测试：约束配置里最后一次 slider 值必须同时驱动
tuning.get / memory_service._candidate_mode / tiered._admission_candidate_mode。

缓存说明：runtime/tuning._snapshot 按 (mtime_ns, size) 缓存约束配置快照。同一
进程里两次 slider 写入如果落盘后 size 相同、文件系统 mtime 粒度又粗（如
FAT32 的 2s），stamp 可能不变，从而读到旧快照。本测试每次写入后显式清空
tuning._cache 强制重读，不依赖文件系统的 mtime 精度。生产路径不受影响：
真实写入之间 mtime_ns 必然推进，下一次读取自然拿到新快照。

运行：python -m unittest tests.test_strict_mode_wiring -v   （工作目录为项目根）
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


class TestStrictModeWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 用独立临时目录作为 AGENT_DATA_DIR：约束账（constraints.jsonl）落在其中，
        # 不影响真实数据根，也不受仓库根 .env 或环境变量遗留值影响。
        cls._tmp = tempfile.TemporaryDirectory(prefix="pc_strict_wiring_")
        cls.base = cls._tmp.name
        cls._old_env = os.environ.get("AGENT_DATA_DIR")
        os.environ["AGENT_DATA_DIR"] = cls.base
        from core.constraints import ConstraintLayer
        from runtime import memory_service, tiered, tuning
        # 同进程运行全套测试时，runtime 可能已先被其他用例导入（DATA_ROOT 已在导入时确定）；
        # 此处把约束记录路径固定到本用例的临时目录，不依赖首次导入时机（与 tests/test_tuning.py 做法一致）。
        cls._old_constraints_path = tuning.CONSTRAINTS_PATH
        tuning.CONSTRAINTS_PATH = os.path.join(cls.base, "constraints.jsonl")
        cls.tuning = tuning
        cls.ConstraintLayer = ConstraintLayer
        cls.memory_service = memory_service
        cls.tiered = tiered

    @classmethod
    def tearDownClass(cls):
        cls._reset_cache()
        cls.tuning.CONSTRAINTS_PATH = cls._old_constraints_path
        if cls._old_env is None:
            os.environ.pop("AGENT_DATA_DIR", None)
        else:
            os.environ["AGENT_DATA_DIR"] = cls._old_env
        cls._tmp.cleanup()

    @staticmethod
    def _reset_cache():
        TestStrictModeWiring.tuning._cache["stamp"] = None
        TestStrictModeWiring.tuning._cache["snap"] = {}

    def setUp(self):
        self.path = self.tuning.CONSTRAINTS_PATH
        if os.path.exists(self.path):
            os.remove(self.path)
        self._reset_cache()
        self.layer = self.ConstraintLayer(self.path)

    def tearDown(self):
        self._reset_cache()

    def test_slider_on_flips_all_three_readers(self):
        """约束账写 slider=1 后：tuning.get / _candidate_mode /
        _admission_candidate_mode 三者必须一致返回 1/True/True（D-1 假接线回归）。"""
        self.layer.slider("MEMORY_CANDIDATE_MODE", 1, actor="user", reason="test")
        self._reset_cache()
        self.assertEqual(self.tuning.get("MEMORY_CANDIDATE_MODE"), 1)
        self.assertIs(self.memory_service._candidate_mode(), True)
        self.assertIs(self.tiered._admission_candidate_mode(), True)

    def test_slider_back_to_0_restores_all_three(self):
        """写回 0 后三者必须回到 0/False/False；两次写入文件大小可能相同，
        所以每次写后都显式清缓存（见模块 docstring 的缓存说明）。"""
        self.layer.slider("MEMORY_CANDIDATE_MODE", 1, actor="user", reason="on")
        self._reset_cache()
        self.assertEqual(self.tuning.get("MEMORY_CANDIDATE_MODE"), 1)
        self.assertIs(self.memory_service._candidate_mode(), True)
        self.layer.slider("MEMORY_CANDIDATE_MODE", 0, actor="user", reason="off")
        self._reset_cache()
        self.assertEqual(self.tuning.get("MEMORY_CANDIDATE_MODE"), 0)
        self.assertIs(self.memory_service._candidate_mode(), False)
        self.assertIs(self.tiered._admission_candidate_mode(), False)

    def test_empty_ledger_follows_default(self):
        """空账本 → 三个读口都跟随默认值（默认值来自 .env/环境变量，
        测试环境里是什么就断言什么，不做绝对 0 假设）。"""
        default = self.tuning.KNOBS["MEMORY_CANDIDATE_MODE"]["default"]
        self.assertEqual(self.tuning.get("MEMORY_CANDIDATE_MODE"), default)
        self.assertIs(self.memory_service._candidate_mode(), default == 1)
        self.assertIs(self.tiered._admission_candidate_mode(), default == 1)
        self.assertEqual(self.tuning.source("MEMORY_CANDIDATE_MODE"), "default")

    def test_invalid_ledger_value_falls_back_to_default(self):
        """账本里写了越界值（消费侧 fail-soft 回退默认值）→ 不允许把开关拨开。"""
        self.layer.slider("MEMORY_CANDIDATE_MODE", 5, actor="user", reason="bad")
        self._reset_cache()
        default = self.tuning.KNOBS["MEMORY_CANDIDATE_MODE"]["default"]
        self.assertEqual(self.tuning.get("MEMORY_CANDIDATE_MODE"), default)
        self.assertIs(self.memory_service._candidate_mode(), default == 1)
        self.assertIs(self.tiered._admission_candidate_mode(), default == 1)

    def test_tuning_unavailable_falls_back_to_env(self):
        """tuning.get 抛异常（如账本 IO 故障）→ 回退环境变量解析分支，
        与 bridge._strict_mode 口径一致；签名与返回类型保持不变。"""
        self._reset_cache()
        try:
            with mock.patch.object(self.tuning, "get", side_effect=OSError("boom")):
                os.environ["MEMORY_CANDIDATE_MODE"] = "1"
                self.assertIs(self.memory_service._candidate_mode(), True)
                self.assertIs(self.tiered._admission_candidate_mode(), True)
                os.environ["MEMORY_CANDIDATE_MODE"] = "0"
                self.assertIs(self.memory_service._candidate_mode(), False)
                self.assertIs(self.tiered._admission_candidate_mode(), False)
        finally:
            os.environ.pop("MEMORY_CANDIDATE_MODE", None)
            self._reset_cache()


if __name__ == "__main__":
    unittest.main()
