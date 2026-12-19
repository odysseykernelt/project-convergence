# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""整理层测试：tidy 的 L2/L3 事务——L2 落盘失败时
L3 不保留新值、L1 折叠消息不提前移除、事务可恢复、重试行为一致。

运行：python -m pytest tests/test_round5_tidy.py -q   （工作目录为项目根）
"""
import asyncio
import copy
import json
import os
import shutil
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

_tmp_paths.install_data_root()  # noqa: E402  须在导入 runtime 前执行：重定向数据根

from runtime import tiered  # noqa: E402

EVIDENCE = "我每周三要交论文初稿"
N_MSGS = 46   # > MEM_KEEP_RECENT(40)，保证每轮都有可折叠块

TIDY_REPLY = json.dumps({
    "长期记忆": [{
        "内容": "用户在准备每周三的论文初稿汇报",
        "关键词": ["论文", "汇报"],
        "话题": "",
        "重要性": 0.6,
        "证据": EVIDENCE,
    }],
    "核心新增": [{"内容": "用户每周三要交论文初稿", "证据": EVIDENCE}],
    "判断": "用户处于论文冲刺期",
    "想法": "下次汇报前主动问进度",
}, ensure_ascii=False)


def _fake_llm_post(payload, timeout=180):
    return {
        "choices": [{"message": {"content": TIDY_REPLY}}],
        "usage": {"total_tokens": 120},
    }


def _make_qa(n=N_MSGS):
    qa = []
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        if role == "user" and i < 12:
            content = EVIDENCE + "，这是第%d条用户消息，请帮我记住这件事，另外补充一些上下文让这段话足够长，方便触发折叠预算。" % i
        else:
            content = "第%d条对话内容，用来撑起折叠预算的填充文本，写长一点保证能凑足额度。" % i
        qa.append({
            "role": role,
            "content": content,
            "ts": time.time() - (n - i) * 30,   # 同一天内
            "event_id": "l0_t%02d" % i,
        })
    return qa


class Round5TidyTxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 独占的 tempfile 目录，不写入仓库根
        cls.base = tempfile.mkdtemp(prefix="conv-round5-tidy-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self.dir = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(self.dir, ignore_errors=True)
        self.mem = tiered.AsyncTieredMemory(self.dir)
        self.qa = _make_qa()
        self.l2_path = os.path.join(self.dir, "L2_long_term.json")
        self.l3_path = os.path.join(self.dir, "L3_core.json")
        self.tx_path = os.path.join(self.dir, "tidy_tx.json")

        patches = [
            mock.patch.object(tiered, "get_qa_memory", lambda: self.qa),
            mock.patch.object(tiered, "llm_post", _fake_llm_post),
            mock.patch.object(tiered, "log_msg", lambda *a, **k: None),
            mock.patch.object(tiered, "_append_sessions_jsonl", lambda chunk: "sess-round5"),
            mock.patch.object(tiered, "_upsert_qa_rolling", lambda *a, **k: None),
            mock.patch.object(tiered.ledger_anchor, "build_chunk_anchor",
                              lambda *a, **k: None),
            mock.patch.object(tiered.degeneration, "observe", lambda *a, **k: None),
            # 本机约束账可能把候选模式滑杆置为 1（L3 严格拒绝新条目）；测试固定为关闭
            mock.patch.object(tiered.tuning, "MEMORY_CANDIDATE_MODE", 0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _disk(self, path, default=None):
        if not os.path.exists(path):
            return default
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)

    # L2 落盘失败时整批回滚：L3 磁盘不保留新值、内存副本回退、L1 不折叠、tx 清理
    def test_l2_save_failure_rolls_back_l3_and_keeps_l1(self):
        mem = self.mem
        real_save_l2 = mem._save_l2
        state = {"fail": True}

        def flaky_save_l2():
            if state["fail"]:
                return False
            return real_save_l2()

        mem._save_l2 = flaky_save_l2
        try:
            ok = asyncio.run(mem.tidy_once("round5-test"))
            self.assertFalse(ok)
            # L3 磁盘未保留本批新值（回写生效；本批若因严格模式被拒，同样无新值）
            l3_disk = self._disk(self.l3_path, {"facts": []})
            self.assertNotIn("每周三", json.dumps(l3_disk, ensure_ascii=False))
            # L2 磁盘没有新条目（flaky 从未真正落盘，文件可以不存在）
            self.assertEqual(self._disk(self.l2_path, []), [])
            # 内存副本已退回事务前状态（与磁盘一致）
            self.assertEqual(mem.l2_long_term, [])
            self.assertNotIn("每周三", json.dumps(mem.l3_core, ensure_ascii=False))
            # L1 折叠消息没有被提前移除（chunk 仍在 qa_memory）
            self.assertEqual(len(self.qa), N_MSGS)
            # 事务产生的三个文件均已清理，无残留中间状态
            self.assertFalse(os.path.exists(self.tx_path))
            self.assertFalse(os.path.exists(os.path.join(self.dir, "tidy_tx_l3_before.json")))
        finally:
            mem._save_l2 = real_save_l2
    # 失败后重试：同一批 chunk 重新整理成功，L2/L3/L1 终态一致且不重复
    def test_retry_after_failure_is_consistent(self):
        mem = self.mem
        real_save_l2 = mem._save_l2
        state = {"fail": True}

        def flaky_save_l2():
            if state["fail"]:
                return False
            return real_save_l2()

        mem._save_l2 = flaky_save_l2
        asyncio.run(mem.tidy_once("round5-test"))
        state["fail"] = False
        mem._save_l2 = real_save_l2
        ok = asyncio.run(mem.tidy_once("round5-test"))
        self.assertTrue(ok)
        l2_disk = self._disk(self.l2_path, [])
        l3_disk = self._disk(self.l3_path, {"facts": []})
        # L2 只有一批（1 条长期记忆），无重复
        self.assertEqual(len([e for e in l2_disk if e.get("type") == "tidy"]), 1)
        # L3 磁盘有本批新事实，且能指到带 id 的真实用户消息
        facts = l3_disk.get("facts", [])
        self.assertEqual(len(facts), 1)
        self.assertIn("每周三", facts[0]["content"])
        self.assertIn("l0_t00", facts[0].get("evidence_refs", []))
        # L1 折叠：成功后 chunk 移除，剩余 = MEM_KEEP_RECENT
        self.assertEqual(len(self.qa), tiered.MEM_KEEP_RECENT)
        # 事务产生的文件全部清理
        self.assertFalse(os.path.exists(self.tx_path))

    # 启动自检：上次进程遗留的未完成事务在 init 时撤销回旧值
    def test_incomplete_tx_rolled_back_on_init(self):
        # 先构造一次实例取得默认 L3（旧值），同时使 L3_core.json 落盘
        mem2 = tiered.AsyncTieredMemory(self.dir)
        l3_old = copy.deepcopy(mem2.l3_core)
        # 构造崩溃现场：L3 磁盘已是新值，tx 与备份文件均存在
        l3_new = {"facts": [{"id": "f_new", "date": "2026-12-16", "source": "tidy",
                             "topic": "", "bind": "", "claim_type": "概括",
                             "content": "崩溃前已写入的半成品事实", "superseded": False,
                             "expires": "", "created_at": "2026-12-16T00:00:00Z"}]}
        with open(self.l3_path, "w", encoding="utf-8") as fh:
            json.dump(l3_new, fh, ensure_ascii=False)
        with open(os.path.join(self.dir, "tidy_tx_l3_before.json"), "w", encoding="utf-8") as fh:
            json.dump(l3_old, fh, ensure_ascii=False)
        with open(self.tx_path, "w", encoding="utf-8") as fh:
            json.dump({"tx_id": "deadbeef", "stage": "l3_saved", "ts": time.time()}, fh)

        mem3 = tiered.AsyncTieredMemory(self.dir)   # 启动时应撤销该事务
        l3_disk = self._disk(self.l3_path)
        self.assertNotIn("半成品", json.dumps(l3_disk, ensure_ascii=False))
        self.assertEqual(mem3.l3_core, l3_old)
        self.assertFalse(os.path.exists(self.tx_path))

    # 全部成功时不留事务文件，内存与磁盘一致
    def test_success_leaves_no_tx_files(self):
        ok = asyncio.run(self.mem.tidy_once("round5-test"))
        self.assertTrue(ok)
        for name in ("tidy_tx.json", "tidy_tx_l2_before.json", "tidy_tx_l3_before.json"):
            self.assertFalse(os.path.exists(os.path.join(self.dir, name)))
        self.assertEqual(self._disk(self.l2_path), self.mem.l2_long_term)
        self.assertEqual(self._disk(self.l3_path), self.mem.l3_core)


if __name__ == "__main__":
    unittest.main()
