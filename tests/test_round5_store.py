# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""存储层测试：L0/L1 一致性、registry schema、坏行隔离、UTC、L0 索引、性能。

运行：python -m pytest tests/test_round5_store.py -q   （工作目录为项目根）
"""
import json
import os
import re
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

from runtime import memory_stores as ms  # noqa: E402

def _l0_rows(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _chain_ok(rows):
    prev = ""
    for row in rows:
        if row.get("prev_hash") != prev or row.get("hash") != ms._chain_hash(row):
            return False
        prev = row["hash"]
    return True


class Round5StoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 独占的 tempfile 目录，不写入仓库根
        cls.base = tempfile.mkdtemp(prefix="conv-round5-store-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self.root = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(self.root, ignore_errors=True)
        self.store = ms.MemoryStore(self.root)
        self.proj_cwd = os.path.join(self.root, "work", "alpha")
        os.makedirs(self.proj_cwd, exist_ok=True)
        self.session = self.store.ensure_session("s1", cwd=self.proj_cwd)["session"]
        self.sdir = self.store._store_dir(self.session)
        self.l0 = os.path.join(self.sdir, "L0_events.jsonl")
        self.l1 = os.path.join(self.sdir, "L1_working.json")

    # L0 写入成功、L1 写入失败后，重试补齐 L1
    def test_l0_write_with_l1_failure_then_retry_repairs(self):
        self.store.record_message("s1", "user", "第一条", source_seq=1)
        real_write = ms._atomic_write_json
        fail_paths = []

        def flaky(path, data):
            if str(path).endswith("L1_working.json"):
                fail_paths.append(str(path))
                raise OSError("模拟 L1 落盘失败")
            return real_write(path, data)

        with mock.patch.object(ms, "_atomic_write_json", flaky):
            with self.assertRaises(OSError):
                self.store.record_message("s1", "assistant", "第二条", source_seq=2)
        # L0 已写入两条事件（append-only 先落盘），L1 仍停留在只有一条的旧状态
        self.assertEqual(len(_l0_rows(self.l0)), 2)
        state = self.store.session_state("s1")
        self.assertEqual(len(state["messages"]), 1)

        # 重试同一事件（同 source_seq/type/role）：命中 L0 后补齐 L1，返回 duplicate
        out = self.store.record_message("s1", "assistant", "第二条", source_seq=2)
        self.assertTrue(out.get("duplicate"))
        self.assertTrue(out.get("l1Repaired"), out)
        state = self.store.session_state("s1")
        self.assertEqual(len(state["messages"]), 2)
        self.assertEqual(state["messages"][-1]["text"], "第二条")
        # 重试未重复写入 L0
        self.assertEqual(len(_l0_rows(self.l0)), 2)
        self.assertTrue(_chain_ok(_l0_rows(self.l0)))
        self.assertFalse(fail_paths[1:] if len(fail_paths) > 1 else [])

    # L0 已有重复事件但 L1 缺消息时，重试补齐（直接构造缺口）
    def test_duplicate_event_backfills_missing_l1_message(self):
        self.store.record_message("s1", "user", "A", source_seq=1)
        self.store.record_message("s1", "user", "B", source_seq=2)
        with open(self.l1, encoding="utf-8") as fh:
            l1 = json.load(fh)
        l1["messages"] = [m for m in l1["messages"] if m["seq"] != 2]
        with open(self.l1, "w", encoding="utf-8") as fh:
            json.dump(l1, fh, ensure_ascii=False)
        out = self.store.record_message("s1", "user", "B", source_seq=2)
        self.assertTrue(out.get("duplicate"))
        self.assertTrue(out.get("l1Repaired"))
        state = self.store.session_state("s1")
        self.assertEqual([m["text"] for m in state["messages"]], ["A", "B"])
        self.assertEqual(len(_l0_rows(self.l0)), 2)

    # 损坏的 JSONL 行：recover 隔离并上报，不静默跳过
    def test_recover_quarantines_bad_jsonl_line_and_reports(self):
        for i in range(3):
            self.store.record_message("s1", "user", "m%d" % i, source_seq=i)
        # 模拟崩溃残尾：末尾追加半行
        with open(self.l0, "a", encoding="utf-8") as fh:
            fh.write('{"id": "ev-trun", "seq": 4, "type": "mess')
        out = self.store.recover()
        self.assertTrue(out["ok"], out)
        entry = next(r for r in out["report"] if r["file"].endswith("L0_events.jsonl"))
        self.assertEqual(entry["status"], "quarantined_trailing")
        self.assertTrue(entry.get("quarantined"))
        self.assertEqual(entry["bad_lines"][0]["line"], 4)
        self.assertTrue(os.path.exists(entry["quarantined"]))
        rows = _l0_rows(self.l0)
        self.assertEqual(len(rows), 3)
        self.assertTrue(_chain_ok(rows))

        # 链中间出现坏行：保留 .corrupt- 副本、不动原文件、报告坏行位置
        rows = _l0_rows(self.l0)
        lines = open(self.l0, encoding="utf-8").read().splitlines(keepends=True)
        lines.insert(2, "not-json-garbage\n")
        with open(self.l0, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
        out2 = self.store.recover()
        self.assertFalse(out2["ok"])
        entry2 = next(r for r in out2["report"] if r["file"].endswith("L0_events.jsonl"))
        self.assertEqual(entry2["status"], "corrupt_mid_chain")
        self.assertEqual(entry2["bad_lines"][0]["line"], 3)
        self.assertTrue(os.path.exists(entry2["copy_kept"]))
        # 原文件未被改写（坏行还在，等人工处理）
        self.assertIn("not-json-garbage", open(self.l0, encoding="utf-8").read())
        # L1 仍可由有效前缀重建（本轮已全量投影，无需重建）
        self.assertEqual(out2["l1"][self.session["id"]]["l1"], "ok")

    # registry schema 不兼容（999）：可读、拒绝写入、recover 不升级
    def test_registry_schema_mismatch_readable_but_writes_rejected(self):
        with open(self.store.registry_path, "w", encoding="utf-8") as fh:
            json.dump({"schema": 999, "stores": {}}, fh)
        self.assertEqual(ms.read_registry_schema(self.root), 999)
        # 不存在的根返回 None（默认根取决于本机 ~/.dsh 真实数据，这里不对其取值做断言）
        self.assertIsNone(ms.read_registry_schema(os.path.join(self.root, "no-such-root")))
        with self.assertRaises(ValueError) as cm:
            self.store.ensure_session("s-new", cwd=self.proj_cwd)
        self.assertIn("schema 不兼容", str(cm.exception))
        with self.assertRaises(ValueError):
            self.store.remember_project("whatever", "不该写进去", author="user")
        # recover 允许运行：只恢复 .bak，不改 schema、不升级
        out = self.store.recover()
        self.assertTrue(out["ok"], out)
        with open(self.store.registry_path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["schema"], 999)
        self.assertEqual(ms.read_registry_schema(self.root), 999)

    def test_registry_schema_missing_legacy_migrates_once_with_audit(self):
        with open(self.store.registry_path, "w", encoding="utf-8") as fh:
            json.dump({"stores": {}}, fh)
        self.assertIsNone(ms.read_registry_schema(self.root))
        self.store.ensure_session("s-legacy", cwd=self.proj_cwd)
        with open(self.store.registry_path, encoding="utf-8") as fh:
            reg = json.load(fh)
        self.assertEqual(reg["schema"], ms.SCHEMA_VERSION)
        self.assertEqual(reg["schema_migration"]["from"], "missing")
        self.assertTrue(reg["schema_migration"]["migrated_at"].endswith("Z"))

    # persona 目录含指向外部 .md 的符号链接时，不读取其内容并上报
    def test_persona_import_skips_symlink_pointing_outside(self):
        outside = os.path.join(self.base, "outside-secret.md")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("这是目录外的机密人格，不该被导入")
        folder = os.path.join(self.root, "persona-src")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "real.md"), "w", encoding="utf-8") as fh:
            fh.write("真实人格内容")
        link = os.path.join(folder, "evil.md")
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境不允许创建符号链接（Windows 需开发者模式/特权）")
        out = self.store.import_persona_dir(folder)
        self.assertEqual(out["files"], ["real.md"])
        skipped = {s["file"]: s["reason"] for s in out.get("skipped", [])}
        self.assertIn("evil.md", skipped)
        self.assertIn("之外", skipped["evil.md"])
        content = self.store.read_persona()["content"]
        self.assertIn("真实人格内容", content)
        self.assertNotIn("机密人格", content)

    # 新事件 ts 以 Z 结尾；旧格式（+08:00）仍可读
    def test_new_events_use_utc_z_and_old_format_still_readable(self):
        self.store.record_message("s1", "user", "新的时间戳", source_seq=1)
        rows = _l0_rows(self.l0)
        self.assertRegex(rows[0]["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        state = self.store.session_state("s1")
        self.assertTrue(state["messages"][-1]["ts"].endswith("Z"))
        # 手工把旧格式事件（带 +08:00）写入 L0（链保持有效），读取路径不受影响
        old_rec = {
            "id": "ev-legacy0001", "seq": 2, "ts": "2026-01-01T12:00:00+08:00",
            "type": "message", "role": "user", "text": "旧格式的用户消息",
            "source_seq": 100, "prev_hash": rows[-1]["hash"],
        }
        old_rec["hash"] = ms._chain_hash(old_rec)
        with open(self.l0, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(old_rec, ensure_ascii=False) + "\n")
        found = self.store.find_user_quote_event("s1", "旧格式的用户消息")
        self.assertIsNotNone(found)
        self.assertEqual(found["ts"], "2026-01-01T12:00:00+08:00")
        out = self.store.recover("s1")
        self.assertTrue(out["ok"], out)  # 链完整：旧格式不被判为坏行，也不被重写

    # L0 索引删除或损坏后自动重建，去重结果与全量扫描等价
    def test_l0_index_rebuild_keeps_dedupe_and_chain_equivalent(self):
        for i in range(5):
            self.store.record_message("s1", "user", "n%d" % i, source_seq=i)
        idx_path = os.path.join(self.sdir, "L0_index.json")
        self.assertTrue(os.path.exists(idx_path))
        # 索引损坏时，下一次追加自动全量重建
        with open(idx_path, "w", encoding="utf-8") as fh:
            fh.write("{corrupt")
        out = self.store.record_message("s1", "user", "n2", source_seq=2)
        self.assertTrue(out.get("duplicate"))          # 重建后去重结果与全量扫描等价
        out2 = self.store.record_message("s1", "user", "n5", source_seq=5)
        self.assertEqual(out2["seq"], 6)               # seq 连续不重复写
        self.assertTrue(out2.get("hash"))
        # 索引文件被删除时同样重建
        os.remove(idx_path)
        out3 = self.store.record_message("s1", "user", "n5", source_seq=5)
        self.assertTrue(out3.get("duplicate"))
        self.assertEqual(out3["seq"], 6)
        rows = _l0_rows(self.l0)
        self.assertEqual(len(rows), 6)
        self.assertTrue(_chain_ok(rows))

    def test_l0_index_stale_after_external_append_rebuilds(self):
        for i in range(3):
            self.store.record_message("s1", "user", "x%d" % i, source_seq=i)
        # 模拟 L0 落盘后、索引更新前崩溃：直接向 L0 追加一行，使索引落后
        rec = {
            "id": "ev-crash00001", "seq": 4, "ts": ms.utc_now_iso(), "type": "message",
            "role": "assistant", "text": "崩溃前进来一半的事件",
            "source_seq": 3 + 100, "prev_hash": _l0_rows(self.l0)[-1]["hash"],
        }
        rec["hash"] = ms._chain_hash(rec)
        with open(self.l0, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out = self.store.record_message("s1", "assistant", "新事件", source_seq=200)
        self.assertEqual(out["seq"], 5)
        self.assertEqual(rec["hash"], _l0_rows(self.l0)[3]["hash"])
        rows = _l0_rows(self.l0)
        self.assertEqual(len(rows), 5)
        self.assertTrue(_chain_ok(rows))          # 哈希链连续
        # 崩溃事件本身没被重复写
        self.assertEqual(sum(1 for r in rows if r["id"] == "ev-crash00001"), 1)

    # 性能基准：轻量断言防回归
    def test_append_2000_events_benchmark(self):
        n = 2000
        t0 = time.perf_counter()
        for i in range(n):
            self.store.record_message("s1", "user" if i % 2 == 0 else "assistant",
                                      "bench-%d" % i, source_seq=i)
        dt = time.perf_counter() - t0
        rows = _l0_rows(self.l0)
        self.assertEqual(len(rows), n)
        self.assertTrue(_chain_ok(rows))
        dup = self.store.record_message("s1", "user", "bench-0", source_seq=0)
        self.assertTrue(dup.get("duplicate"))
        print("L0 append benchmark: N=%d total=%.2fs avg=%.3fms/event" % (n, dt, dt * 1000.0 / n))
        self.assertLess(dt, 120.0, "2000 条追加明显回退（>120s，全量套件并发下也可能通过；数字看报告）")


if __name__ == "__main__":
    unittest.main()
