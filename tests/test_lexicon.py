# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""词块自治测试：对应 spec/06-lexicon-autonomy.md 各节。

运行：python -m unittest discover -s tests -v   （工作目录为项目根）
注意：词块名一律用角色起的长名（SEED_BLOCKS 第一列），短码只是 code 字段。
"""
import json
import os
import shutil
import tempfile
import unittest

from core import EventLog
from core.constraints import ConstraintLayer
from core.ids import parse_ts
from core.lexicon import (COOLDOWN_MIN_INTERVAL_S, DRIFT_THRESHOLD,
                          LEXICON_SCHEMA_VERSION, MAX_BLOCKS, SEED_BLOCKS,
                          LexiconAutonomy, LexiconError, LexiconTable)
from core.proposals import (STATUS_EXECUTED, STATUS_PENDING, STATUS_REJECTED,
                            ProposalError, ProposalStore)

REN = "认识的人与称呼"   # 现役长名，用于改名测试
JUD = "自己的判断"       # 现役长名，常用作合并目标
JOKE = "玩笑与逗趣"       # 短码为「玩笑」的词块


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pc_lex_")
        self.log = EventLog(os.path.join(self.tmp, "lexicon.jsonl"), "lexicon")
        self.table = LexiconTable(os.path.join(self.tmp, "lexicon_state.json"),
                                  self.log)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def autonomy(self, metrics=None):
        store = ProposalStore(os.path.join(self.tmp, "proposals.jsonl"))
        layer = ConstraintLayer(os.path.join(self.tmp, "constraints.jsonl"),
                                proposals=store)
        return LexiconAutonomy(self.table, store, metrics), store, layer

    def table_ts(self):
        return parse_ts(self.table.updated_at).timestamp()


class TestTable(Base):
    def test_seed_is_her_eight(self):
        names = self.table.names()
        self.assertEqual(names, [n for n, _ in SEED_BLOCKS])
        self.assertEqual(len(names), MAX_BLOCKS)
        for b in self.table.blocks():
            self.assertTrue(b["seed"])
        self.assertEqual(self.table.version, 1)
        self.assertEqual(self.table._data["schema_version"], LEXICON_SCHEMA_VERSION)

    def test_resolve_direct_alias_merged_unknown(self):
        self.assertEqual(self.table.resolve("约定与边界"), "约定与边界")
        self.assertIsNone(self.table.resolve("不存在"))
        self.table.rename(REN, "识人")
        self.assertEqual(self.table.resolve(REN), "识人", "旧名经别名链折到现名")
        self.table.merge("识人", JUD)
        self.assertEqual(self.table.resolve(REN), JUD,
                         "别名链可跨改名+合并续接（人物块→识人→判断）")
        self.assertIsNone(self.table.resolve("边界守则"))

    def test_create_over_cap_requires_merge_target(self):
        with self.assertRaises(LexiconError):
            self.table.create("第九块")
        self.table.create("第九块", merge_target=JUD)
        self.assertEqual(len(self.table.names()), MAX_BLOCKS, "净块数不涨")
        self.assertEqual(self.table.resolve(JUD), "第九块",
                         "受害者经映射折到新块，条目零改写")
        self.assertIn(JUD, self.table.merged_map())

    def test_create_under_cap_rejects_merge_target(self):
        self.table._data["blocks"] = self.table._data["blocks"][:3]
        with self.assertRaises(LexiconError):
            self.table.create("新块", merge_target="约定与边界")

    def test_name_shape_and_collisions(self):
        with self.assertRaises(LexiconError):
            self.table.create("   ")
        with self.assertRaises(LexiconError):
            self.table.create("字" * 17)
        with self.assertRaises(LexiconError):
            self.table.create(REN)               # 撞现名
        self.table.rename(REN, "识人")
        with self.assertRaises(LexiconError):
            self.table.create("识人")            # 撞别名
        with self.assertRaises(LexiconError):
            self.table.rename("识人", JUD)       # 撞另一现名

    def test_rename_merge_need_active_names(self):
        with self.assertRaises(LexiconError):
            self.table.rename("不存在", "随便")
        with self.assertRaises(LexiconError):
            self.table.merge(JUD, JUD)
        with self.assertRaises(LexiconError):
            self.table.merge("已合并", JUD)

    def test_every_change_accounted_and_versioned(self):
        v0 = self.table.version
        self.table.rename(REN, "识人")
        self.table.merge(JOKE, JUD)
        self.assertEqual(self.table.version, v0 + 2)
        kinds = [r["kind"] for r in self.log.read_all()]
        self.assertEqual(kinds, ["block_rename", "block_merge"])
        meta = self.log.read_all()[0]["meta"]
        self.assertEqual(meta, {"from": REN, "to": "识人"})

    def test_persistence_across_reopen(self):
        self.table.rename(REN, "识人")
        again = LexiconTable(self.table.path, self.log, seed=False)
        self.assertEqual(again.resolve(REN), "识人")
        self.assertEqual(again.version, self.table.version)


class TestAutonomy(Base):
    def test_validate_rejects_hallucinated_names(self):
        auto, store, _ = self.autonomy()
        ok, why = auto.validate("block_rename", {"old": REN, "new": "幻觉块"})
        self.assertTrue(ok)  # 新名未被占用，校验通过
        ok, why = auto.validate("block_rename", {"old": "没这个名字", "new": "新名"})
        self.assertFalse(ok)
        self.assertIn("闭世界", why)
        ok, why = auto.validate("block_merge", {"src": JOKE, "dst": "编出来的"})
        self.assertFalse(ok)
        ok, why = auto.validate("block_destroy", {})
        self.assertFalse(ok, "算子白名单外拒绝")

    def test_validate_edge_cases(self):
        """spec/06 §2：rename 缺 old 必须拒；带首尾空白的撞车名 strip 后仍要拒。"""
        auto, _, _ = self.autonomy()
        ok, why = auto.validate("block_rename", {"new": "新名"})   # 缺 old
        self.assertFalse(ok, "缺 old 的 rename 不许静默通过")
        self.assertIn("非空", why)
        ok, why = auto.validate("block_create", {"name": " " + REN + " "})
        self.assertFalse(ok, "带空白的撞车名 strip 后必须被认出来")
        self.assertIn("已占用", why)

    def test_validate_cap_rule(self):
        auto, _, _ = self.autonomy()
        ok, why = auto.validate("block_create", {"name": "第九块"})
        self.assertFalse(ok)
        self.assertIn("merge_target", why)
        ok, why = auto.validate("block_create",
                                {"name": "第九块", "merge_target": "没这块"})
        self.assertFalse(ok)
        ok, _ = auto.validate("block_create",
                              {"name": "第九块", "merge_target": JUD})
        self.assertTrue(ok)

    def test_full_skeleton_create(self):
        auto, store, layer = self.autonomy()
        st = auto.submit("block_create", {"name": "第九块", "merge_target": JUD},
                         reason="内容长出了新簇", actor="llm")
        self.assertEqual(st["status"], STATUS_PENDING)
        self.assertEqual(len(store.pending()), 1)

        layer.decide(st["id"], True, actor="developer", reason="同意")
        final = auto.execute(st["id"], actor="developer")
        self.assertEqual(final["status"], STATUS_EXECUTED)
        self.assertEqual(len(self.table.names()), MAX_BLOCKS)
        self.assertIn("第九块", self.table.names())
        self.assertEqual(self.table.resolve(JUD), "第九块")
        # 两处记录：词块事件记录与提案执行记录
        ev = [r for r in self.log.read_all() if r["kind"] == "block_create"]
        self.assertEqual(len(ev), 1)
        self.assertIn(st["id"], ev[0]["refs"])

    def test_invalid_proposal_rejected_with_account(self):
        auto, store, _ = self.autonomy()
        st = auto.submit("block_create", {"name": REN}, reason="撞名")
        self.assertEqual(st["status"], STATUS_REJECTED)
        self.assertEqual(store.pending(), [])

    def test_execute_requires_constraint_approval(self):
        auto, store, _ = self.autonomy()
        st = auto.submit("block_rename", {"old": REN, "new": "识人"})
        with self.assertRaises(ProposalError):
            auto.execute(st["id"])

    def test_execute_revalidates_changed_world(self):
        auto, store, layer = self.autonomy()
        st1 = auto.submit("block_rename", {"old": REN, "new": "识人"})
        layer.decide(st1["id"], True, actor="developer")
        # 表状态已变化：REN 先被合并
        st2 = auto.submit("block_merge", {"src": REN, "dst": JUD}, reason="整理")
        layer.decide(st2["id"], True, actor="developer")
        auto.execute(st2["id"])
        with self.assertRaises(LexiconError):
            # 批准后旧名已不是现役名，执行前复验必须拦下
            auto.execute(st1["id"])

    def test_metrics_counters(self):
        """spec/05/06 规定计数：proposed / proposal_rejected / executed / guard_runs。"""
        from core.ports import Metrics
        metrics = Metrics()
        auto, store, layer = self.autonomy(metrics=metrics)
        st = auto.submit("block_create", {"name": "第九块", "merge_target": JUD})
        self.assertEqual(metrics.snapshot().get("lexicon_proposed"), 1)
        auto.submit("block_create", {"name": REN}, reason="撞名")
        self.assertEqual(metrics.snapshot().get("lexicon_proposal_rejected"), 1)
        layer.decide(st["id"], True, actor="developer")
        auto.execute(st["id"])
        self.assertEqual(metrics.snapshot().get("lexicon_executed"), 1)
        auto.degradation_guard({REN: 6})   # ≥5 样本且 recall_hits 空 → recall_cold
        snap = metrics.snapshot()
        self.assertEqual(snap.get("lexicon_guard_runs"), 1)
        self.assertGreaterEqual(snap.get("lexicon_alert", 0), 1,
                                "6 条全在 REN 且零召回命中应出 alert")

    def test_entropy_ignores_unresolved_bucket(self):
        """未归档桶不是词块：不进熵与非零块统计（否则统计被未归档拖歪）。"""
        auto, _, _ = self.autonomy()
        counts = {"_未归档": 100, REN: 1, JUD: 1}
        alerts = auto.degradation_guard(counts)
        self.assertNotIn("entropy_low", [a["code"] for a in alerts],
                         "词块非零块只有 2 个，不满足 ≥3 前提，不许因未归档桶误报")

    def test_rename_via_skeleton_keeps_labels(self):
        auto, store, layer = self.autonomy()
        labels = [REN, REN, JUD]
        st = auto.submit("block_rename", {"old": REN, "new": "识人"})
        layer.decide(st["id"], True, actor="developer")
        auto.execute(st["id"])
        self.assertEqual(labels, [REN, REN, JUD], "旧条目零改写")
        counts = auto.count_blocks(labels)
        self.assertEqual(counts, {"识人": 2, JUD: 1}, "账按解析折现名")

    def test_count_blocks_unresolved_bucket(self):
        auto, _, _ = self.autonomy()
        counts = auto.count_blocks([REN, "来历不明", ""])
        self.assertEqual(counts.get(REN), 1)
        self.assertEqual(counts.get("_未归档"), 2)


class TestCooldownAndMath(Base):
    def test_drift_distribution_entropy(self):
        self.assertAlmostEqual(LexiconAutonomy.drift({"a": 1.0}, {"a": 1.0}), 0.0)
        self.assertAlmostEqual(LexiconAutonomy.drift({"a": 1.0}, {"b": 1.0}), 1.0)
        self.assertAlmostEqual(
            LexiconAutonomy.drift({"a": 0.5, "b": 0.5}, {"a": 1.0}), 0.5)
        self.assertEqual(LexiconAutonomy.distribution({}), {})
        self.assertAlmostEqual(
            LexiconAutonomy.distribution({"a": 3, "b": 1})["a"], 0.75)
        self.assertEqual(LexiconAutonomy.entropy({"a": 1.0}), 0.0)
        self.assertAlmostEqual(LexiconAutonomy.entropy({"a": 0.5, "b": 0.5}), 1.0)
        self.assertLess(LexiconAutonomy.entropy({"a": 0.9, "b": 0.1}), 0.5)

    def test_should_propose_interval_gate(self):
        auto, _, _ = self.autonomy()
        dist = {REN: 0.5, JUD: 0.5}
        ok, why = auto.should_propose(dist, {REN: 0.1, JUD: 0.9},
                                      now=self.table_ts() + 60)
        self.assertFalse(ok)
        self.assertIn("冷却", why)

    def test_should_propose_drift_gate(self):
        auto, _, _ = self.autonomy()
        dist = {REN: 0.5, JUD: 0.5}
        later = self.table_ts() + COOLDOWN_MIN_INTERVAL_S + 10
        ok, why = auto.should_propose(dist, {REN: 0.48, JUD: 0.52}, now=later)
        self.assertFalse(ok)
        self.assertIn("漂移", why)
        ok, _ = auto.should_propose(dist, {REN: 0.1, JUD: 0.9}, now=later)
        self.assertTrue(ok)
        self.assertGreaterEqual(
            LexiconAutonomy.drift(dist, {REN: 0.1, JUD: 0.9}), DRIFT_THRESHOLD)

    def test_interval_default_is_six_hours(self):
        self.assertEqual(COOLDOWN_MIN_INTERVAL_S, 6 * 3600)


class TestDegradationGuard(Base):
    def _aged_block_table(self):
        """造一个建块时刻早于宽限期的表：先正常建块，再改盘上 created_at 重开。
        合并目标故意用 JOKE（计数里不碰它），保证临时块自己零条目。"""
        self.table.create("临时块", merge_target=JOKE)
        path = self.table.path
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        for b in data["blocks"]:
            if b["name"] == "临时块":
                b["created_at"] = "2020-01-01T00:00:00+08:00"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return LexiconTable(path, self.log, seed=False)

    def test_starved_only_after_grace(self):
        auto, _, _ = self.autonomy()
        fresh = LexiconTable(os.path.join(self.tmp, "fresh.json"), self.log)
        auto.table = fresh
        fresh.create("新块", merge_target=JUD)
        alerts = auto.degradation_guard({REN: 3, "新块": 1, JUD: 3})
        self.assertNotIn("block_starved", [a["code"] for a in alerts],
                         "宽限期内的新块不许误报空转")

        auto.table = self._aged_block_table()
        counts = auto.count_blocks([REN, JUD, JUD])  # 临时块零条目
        alerts = auto.degradation_guard(counts)
        starved = [a for a in alerts if a["code"] == "block_starved"]
        self.assertEqual(len(starved), 1)
        self.assertEqual(starved[0]["block"], "临时块")

    def test_monopoly_and_entropy(self):
        auto, _, _ = self.autonomy()
        counts = {n: 1 for n in self.table.names()}
        counts[JUD] = 60
        alerts = auto.degradation_guard(counts)
        codes = [a["code"] for a in alerts]
        self.assertIn("block_monopoly", codes)
        self.assertIn("entropy_low", codes)

    def test_recall_cold_needs_samples(self):
        auto, _, _ = self.autonomy()
        alerts = auto.degradation_guard({REN: 6, JOKE: 6}, recall_hits={JOKE: 2})
        cold = [a for a in alerts if a["code"] == "recall_cold"]
        self.assertEqual([a["block"] for a in cold], [REN])
        # 条目数不足下限 5 时不判定 recall_cold
        alerts = auto.degradation_guard({REN: 3}, recall_hits={})
        self.assertNotIn("recall_cold", [a["code"] for a in alerts])

    def test_unresolved_bucket_not_a_block(self):
        auto, _, _ = self.autonomy()
        alerts = auto.degradation_guard(auto.count_blocks([REN, "没归档的"]))
        for a in alerts:
            self.assertNotEqual(a["block"], "_未归档", "未归档桶不是词块，不许进告警主语")


if __name__ == "__main__":
    unittest.main(verbosity=2)
