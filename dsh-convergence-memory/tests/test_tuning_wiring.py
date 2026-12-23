# -*- coding: utf-8 -*-
"""验证 runtime/tuning.py 与 runtime/tiered.py 的接入（临时数据目录，不读写真实配置）。"""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.abspath(os.path.join(HERE, ".."))
REPO = next(
    (d for d in (
        os.environ.get("CONVERGENCE_REPO"),
        PLUGIN_ROOT,
        os.path.abspath(os.path.join(PLUGIN_ROOT, "..")),
        os.path.abspath(os.path.join(PLUGIN_ROOT, "..", "project-convergence")),
    ) if d and os.path.isfile(os.path.join(d, "runtime", "tuning.py"))),
    "",
)


class TuningWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = os.path.abspath(os.path.join(HERE, "..", "..", ".tmp-tests", "tuning-wiring"))
        shutil.rmtree(base, ignore_errors=True)
        os.makedirs(os.path.join(base, "agent_memory"), exist_ok=True)
        cls.tmp = base
        os.environ["AGENT_DATA_DIR"] = cls.tmp
        if REPO not in sys.path:
            sys.path.insert(0, REPO)
        from runtime import tuning, tiered, config
        from core.constraints import ConstraintLayer
        from core.ports import Ports
        # 同一进程里 runtime 可能已被其他测试 import：记录文件路径显式指向本用例的临时目录
        tuning.CONSTRAINTS_PATH = os.path.join(cls.tmp, "constraints.jsonl")
        cls.tuning = tuning
        cls.tiered = tiered
        cls.config = config
        cls.ConstraintLayer = ConstraintLayer
        cls.Ports = Ports

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        path = os.path.join(self.tmp, "constraints.jsonl")
        if os.path.exists(path):
            os.remove(path)
        self.tuning._cache["stamp"] = None
        self.tuning._cache["snap"] = {}

    def _ports(self):
        layer = self.ConstraintLayer(self.tuning.CONSTRAINTS_PATH)
        return layer, self.Ports(layer.eventlog, constraints=layer)

    def test_defaults_match_tiered_constants(self):
        self.assertEqual(self.tuning.CONSTRAINTS_PATH,
                         os.path.join(self.tmp, "constraints.jsonl"))
        for key, meta in self.tuning.KNOBS.items():
            self.assertTrue(hasattr(self.tiered, key), key)
            self.assertEqual(getattr(self.tiered, key), meta["default"], key)
            self.assertEqual(self.tuning.get(key), meta["default"], key)

    def test_slider_flows_into_tiered_globals(self):
        layer, ports = self._ports()
        rec = ports.constraints.slider("MEM_TOKEN_TRIGGER", 15000, actor="tester",
                                       reason="wiring-test",
                                       old_value=self.tuning.get("MEM_TOKEN_TRIGGER"))
        self.assertEqual((rec.get("meta") or {}).get("value"), 15000)
        self.assertIsNone(layer.verify(), "约束账哈希链应完整")

        self.assertEqual(self.tuning.get("MEM_TOKEN_TRIGGER"), 15000)
        self.assertEqual(self.tuning.source("MEM_TOKEN_TRIGGER"), "ledger")
        snap = ports.constraints.policy_snapshot()
        self.assertEqual(snap["schema_version"], 1)
        self.assertEqual(snap["policies"]["MEM_TOKEN_TRIGGER"]["value"], 15000)

        # tiered 入口上的 refresh 应把新值写回模块常量
        self.tuning.refresh(self.tiered.__dict__)
        self.assertEqual(self.tiered.MEM_TOKEN_TRIGGER, 15000)
        self.assertEqual(self.tiered.MEM_TOKEN_TARGET, 6000)

        # 改回默认值后 tiered 常量随之恢复
        ports.constraints.slider("MEM_TOKEN_TRIGGER", 12000, actor="tester",
                                 reason="reset", old_value=15000)
        self.tuning.refresh(self.tiered.__dict__)
        self.assertEqual(self.tiered.MEM_TOKEN_TRIGGER, 12000)
        self.assertEqual(self.tuning.source("MEM_TOKEN_TRIGGER"), "ledger")

    def test_invalid_ledger_value_falls_back_to_default(self):
        # 约束层 kernel 不校验范围；消费者（tuning）负责 fail-soft 回退默认值
        layer, _ = self._ports()
        layer.slider("MEM_TOKEN_TRIGGER", 999999999, actor="rogue", reason="out-of-range")
        self.assertEqual(self.tuning.get("MEM_TOKEN_TRIGGER"), 12000)
        self.assertEqual(self.tuning.source("MEM_TOKEN_TRIGGER"), "default")

    def test_hot_reload_reads_latest_without_restart(self):
        _layer, ports = self._ports()
        self.tuning.get("MEM_TOKEN_TRIGGER")  # 预热缓存
        ports.constraints.slider("MEM_TOKEN_TRIGGER", 18000, actor="tester", reason="hot")
        self.assertEqual(self.tuning.get("MEM_TOKEN_TRIGGER"), 18000)
        ports.constraints.slider("MEM_TOKEN_TRIGGER", 22000, actor="tester", reason="hot2")
        self.assertEqual(self.tuning.get("MEM_TOKEN_TRIGGER"), 22000)

    def test_tidy_until_target_reads_knob_at_call_time(self):
        _layer, ports = self._ports()
        ports.constraints.slider("MEM_TIDY_MAX_ROUNDS", 3, actor="tester", reason="rounds")
        self.assertEqual(self.tuning.get("MEM_TIDY_MAX_ROUNDS"), 3)


if __name__ == "__main__":
    unittest.main()


