# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""内核机制验收：逐条对应 spec/ 里的 AC 编号。

运行：python -m unittest discover -s tests -v   （工作目录为项目根）
"""
import datetime
import json
import os
import shutil
import tempfile
import unittest

from core import (CoreSlot, EventLog, SummaryStore, compaction_trigger,
                  compute_salience, normalize_text, reflow_if_required,
                  should_reflow)
from core.core_slot import CoreSlotError
from core.ids import new_id
from core.l0 import GENESIS, hash_record
from core.l1 import P0_TOKEN, P1_EVENT, P2_COUNT, TOKEN_THRESHOLD_WINDOW_RATIO


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pc_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def log(self, instance="persona"):
        return EventLog(os.path.join(self.tmp, instance + ".jsonl"), instance)


# ============ L0 ============

class TestL0(Base):
    def test_ac_l0_1_stable_ids_after_restart(self):
        log = self.log()
        ids = [log.append("message", "第%d条" % i)["id"] for i in range(3)]
        # 重新实例化，模拟进程重启
        again = EventLog(log.path, "persona")
        self.assertEqual([r["id"] for r in again.read_all()], ids)
        self.assertIsNone(again.verify())

    def test_ac_l0_2_tamper_detected(self):
        log = self.log()
        for i in range(3):
            log.append("message", "内容%d" % i)
        path = log.path
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        lines[1] = lines[1].replace("内容1", "被改过")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.writelines(lines)
        bad = EventLog(path, "persona").verify()
        self.assertIsNotNone(bad, "篡改后必须报断链")
        self.assertEqual(bad, json.loads(lines[1])["id"])

    def test_ac_l0_3_hash_is_deterministic_across_key_order(self):
        a = {"id": "l0_x", "ts": "2026-11-10T23:15:00+08:00", "instance": "persona",
             "actor": "user", "kind": "message", "content": "中文内容",
             "salience": 0.2, "visibility": "private", "portability": "full",
             "tags": [], "refs": [], "meta": {}, "prev_hash": GENESIS,
             "schema_version": 1}
        b = dict(reversed(list(a.items())))  # 键顺序完全颠倒
        self.assertEqual(hash_record(a), hash_record(b))

    def test_ac_l0_4_order_and_ids_survive(self):
        log = self.log()
        ids = [log.append("message", "m%d" % i)["id"] for i in range(5)]
        recs = log.read_all()
        self.assertEqual([r["id"] for r in recs], ids)
        # 追加新记录不改变旧记录身份
        log.append("message", "m5")
        self.assertEqual([r["id"] for r in log.read_all()][:5], ids)

    def test_ac_l0_4b_middle_insert_breaks_chain(self):
        """模拟中间被插入/重排：verify() 必须报断链，不许静默通过。"""
        log = self.log()
        for i in range(4):
            log.append("message", "m%d" % i)
        path = log.path
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        forged = dict(json.loads(lines[1]))       # 复制第 2 条，改内容做成"插入记录"
        forged["content"] = "凭空插进来的一条"
        del forged["hash"]
        forged["hash"] = hash_record(forged)
        lines.insert(2, json.dumps(forged, ensure_ascii=False) + "\n")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.writelines(lines)
        self.assertIsNotNone(EventLog(path, "persona").verify(),
                             "中间插入必须报断链")

    def test_ac_l0_6b_torn_tail_detected(self):
        """模拟 kill 留下残缺半行：重启后不得静默当正常数据读。"""
        log = self.log()
        log.append("message", "完整的")
        with open(log.path, "a", encoding="utf-8") as f:
            f.write('{"schema_version":1,"id":"l0_x","content":"半')
        again = EventLog(log.path, "persona")
        with self.assertRaises(ValueError):
            again.read_all()   # 半行必须响亮报错，不许静默丢或静默收

    def test_enum_validation(self):
        """spec/01 §2 三枚举：账本写入侧必须校验。"""
        log = self.log()
        with self.assertRaises(ValueError):
            log.append("转账", "不在白名单的 kind")
        with self.assertRaises(ValueError):
            log.append("message", "x", visibility="secret")
        with self.assertRaises(ValueError):
            log.append("message", "x", portability="none")

    def test_time_range_filter(self):
        log = self.log()
        a = log.append("message", "早", ts="2026-11-01T08:00:00+08:00")
        b = log.append("message", "中", ts="2026-11-05T08:00:00+08:00")
        c = log.append("message", "晚", ts="2026-11-10T08:00:00+08:00")
        got = log.filter(ts_from="2026-11-02T00:00:00+08:00",
                         ts_to="2026-11-09T00:00:00+08:00")
        self.assertEqual([r["id"] for r in got], [b["id"]])
        got = log.filter(ts_from="2026-11-05T08:00:00+08:00")   # 含边界
        self.assertEqual([r["id"] for r in got], [b["id"], c["id"]])

    def test_referenced_message_salience(self):
        """spec/04 §2.1：message 被后续记录引用 → 0.5。"""
        log = self.log()
        src = log.append("message", "被谈论的话")
        self.assertEqual(src["salience"], 0.2)
        self.assertEqual(compute_salience("message", referenced=True), 0.5)

    def test_ac_l0_5_reference_uses_id_only(self):
        log = self.log()
        first = log.append("message", "原始")
        second = log.append("message", "回应", refs=[first["id"]])
        self.assertEqual(second["refs"], [first["id"]])
        self.assertNotIn("line", json.dumps(second, ensure_ascii=False))

    def test_ac_l0_6_no_partial_lines(self):
        log = self.log()
        for i in range(20):
            log.append("event", "事件%d" % i)
        with open(log.path, "r", encoding="utf-8") as f:
            raw = f.read()
        self.assertTrue(raw.endswith("\n"))
        lines = [ln for ln in raw.split("\n") if ln.strip()]
        self.assertEqual(len(lines), 20)
        for ln in lines:
            json.loads(ln)  # 任何一行不完整都会抛异常

    def test_ac_l0_7_typed_anchors(self):
        log = self.log()
        src = log.append("message", "角色说：先问范围，不要猜")
        rec = log.append("note", "记下这句", refs=[
            src["id"],
            {"kind": "quote", "value": "先问范围", "target": src["id"]},
            {"kind": "numeric", "value": "112 次被拒"},
            {"kind": "path", "value": "runtime/config.py:12"},
        ])
        self.assertEqual(rec["refs"][0], src["id"], "纯 ID 写法保留兼容")
        self.assertEqual(rec["refs"][1],
                         {"kind": "quote", "value": "先问范围", "target": src["id"]})
        self.assertIsNone(log.verify(), "带嵌套锚的链仍可校验")
        with self.assertRaises(ValueError):
            log.append("note", "坏锚", refs=[{"kind": "地址", "value": "x"}])

    def test_salience_default_applied_on_append(self):
        log = self.log()
        self.assertEqual(log.append("message", "闲聊")["salience"], 0.2)
        self.assertEqual(log.append("note", "一条判断", tags=["判断"])["salience"], 0.8)


# ============ L1 ============

class TestL1(Base):
    def setUp(self):
        super().setUp()
        self.log = self.log()
        self.store = SummaryStore(os.path.join(self.tmp, "l1.jsonl"), self.log)

    def _src(self, content="来源", kind="message", tags=None):
        return self.log.append(kind, content, tags=tags)["id"]

    def test_ac_l1_1_hard_truncate(self):
        long_text = "字" * 400
        with self.assertLogs("convergence.l1", level="WARNING"):
            entry = self.store.upsert("2026-11-10", "晚", long_text, [self._src()])
        self.assertEqual(len(entry["text"]), 150)
        self.assertTrue(entry["truncated"], "截断必须记日志（spec/02 §5）")

    def test_ac_l1_2_same_slot_supersedes(self):
        src = self._src()
        first = self.store.upsert("2026-11-10", "晚", "第一版", [src])
        second = self.store.upsert("2026-11-10", "晚", "第二版", [src])
        items = self.store.all()
        self.assertEqual(len(items), 1, "同日同段只保留一条")
        self.assertEqual(items[0]["text"], "第二版")
        self.assertEqual(items[0]["supersedes"], first["id"])
        self.assertNotEqual(first["id"], second["id"])

    def test_ac_l1_3_derived_from_must_exist(self):
        with self.assertRaises(ValueError):
            self.store.upsert("2026-11-10", "晚", "无来源", [])
        with self.assertRaises(ValueError):
            self.store.upsert("2026-11-10", "晚", "假来源", ["l0_不存在"])

    def test_ac_l1_4_drop_whole_entry_on_budget(self):
        for i in range(3):
            src = self._src("d%d" % i)
            self.store.upsert("2026-11-0%d" % (i + 1), "晚", "内容" * 40, [src])
        kept = self.store.select_for_injection(max_chars=250)
        self.assertLessEqual(len(kept), 2)
        for it in kept:
            self.assertEqual(len(it["text"]), 80, "必须整条保留，不得行内截断")

    def test_ac_l1_5_recall_falls_back_to_l0(self):
        src = self._src("角色说了眼睛是琥珀色")
        self.store.upsert("2026-11-10", "晚", "聊了些私事", [src])
        res = self.store.recall("琥珀色")
        self.assertEqual(res["hits"], [], "摘要里没有就查不到")
        self.assertIn("L0", res["hint"], "无命中必须给「细节请查 L0」提示，不是裸空")
        rec = self.log.get(src)
        self.assertIn("琥珀色", rec["content"], "但能顺着 derived_from 回到原文")

    def test_recall_hits_with_time_range(self):
        src = self._src("来源一")
        self.store.upsert("2026-11-01", "早", "提到琥珀色", [src])
        self.store.upsert("2026-11-20", "晚", "又提到琥珀色", [src])
        res = self.store.recall("琥珀色")
        self.assertEqual([h["date"] for h in res["hits"]], ["2026-11-20", "2026-11-01"])
        res = self.store.recall("琥珀色", date_from="2026-11-10")
        self.assertEqual([h["date"] for h in res["hits"]], ["2026-11-20"])
        self.assertIn("derived_from", res["hits"][0])

    def test_open_items_survive_tight_budget(self):
        """spec/02 §3.2：预算不足时含 open_items 的条目优先于普通摘要保留。"""
        today = datetime.date.today().isoformat()
        src = self._src()
        withtodo = self.store.upsert(today, "早", "带待办的旧摘要", [src],
                                     open_items=[{"text": "还没做完的事", "refs": [src]}])
        big = self.store.upsert(today, "晚", "普" * 80, [src])
        kept = self.store.select_for_injection(max_chars=120)
        texts = [i["text"] for i in kept]
        self.assertIn("带待办的旧摘要", texts, "open_items 条目必须优先占预算")
        self.assertNotIn(big["text"], texts)

    def test_ac_l1_6_no_partial_write_on_error(self):
        src = self._src()
        self.store.upsert("2026-11-10", "晚", "正常", [src])
        with open(self.store.path, encoding="utf-8") as f:
            before = f.read()
        with self.assertRaises(ValueError):
            self.store.upsert("2026-11-11", "早", "坏来源", ["l0_假"])
        with open(self.store.path, encoding="utf-8") as f:
            after = f.read()
        self.assertEqual(before, after)

    def test_ac_l1_7_trigger_priority(self):
        self.assertEqual(compaction_trigger(10 ** 6, 999, True), P0_TOKEN)
        self.assertEqual(compaction_trigger(0, 999, True), P1_EVENT)
        self.assertEqual(compaction_trigger(0, 999, False), P2_COUNT)
        self.assertIsNone(compaction_trigger(0, 0, False))

    def test_trigger_token_threshold_window_ratio(self):
        """spec/02 §4：token_threshold 缺省 = 0.6 × 上下文窗口。"""
        win = 100000
        self.assertAlmostEqual(TOKEN_THRESHOLD_WINDOW_RATIO, 0.6)
        self.assertEqual(
            compaction_trigger(int(win * 0.6) + 1, 0, False,
                               context_window_chars=win), P0_TOKEN)
        self.assertIsNone(
            compaction_trigger(int(win * 0.6), 0, False,
                               context_window_chars=win))
        self.assertEqual(
            compaction_trigger(61, 0, False, token_threshold=60), P0_TOKEN,
            "显式阈值优先于窗口比例")

    def test_ac_l1_8_quote_must_be_verbatim(self):
        src = self._src("角色说：先问范围，不要猜。")
        entry = self.store.upsert("2026-11-10", "晚", "定下先问范围", [src],
                                  quotes=["先问范围，不要猜"])
        self.assertEqual(entry["quotes"][0]["value"], "先问范围，不要猜")
        self.assertEqual(entry["quotes"][0]["kind"], "quote")
        with self.assertRaises(ValueError):
            self.store.upsert("2026-11-11", "早", "转述版", [src],
                              quotes=["角色说不要随便猜"])

    def test_ac_l1_9_open_items_need_ref(self):
        # 日期用"当天"：select_for_injection 有 14 天时间窗，硬编码日期会随日历漂移失效
        today = datetime.date.today().isoformat()
        src = self._src("用户要求把眼睛颜色写进人设锚，还没做")
        entry = self.store.upsert(today, "晚", "记下一个待办", [src],
                                  open_items=[{"text": "把眼睛颜色写进人设锚",
                                               "refs": [src]}])
        self.assertEqual(entry["open_items"][0]["refs"], [src])
        kept = self.store.select_for_injection(max_chars=3600)
        self.assertEqual(kept[0]["open_items"][0]["text"], "把眼睛颜色写进人设锚",
                         "未完成事项随摘要一起注入")
        with self.assertRaises(ValueError):
            self.store.upsert(today, "早", "缺 ref", [src],
                              open_items=[{"text": "没写来源的待办", "refs": []}])

    def test_ac_l1_10_replaced_summary_is_archived(self):
        src = self._src()
        first = self.store.upsert("2026-11-10", "晚", "第一版摘要", [src])
        self.store.upsert("2026-11-10", "晚", "第二版摘要", [src])
        self.assertEqual([i["text"] for i in self.store.all()], ["第二版摘要"])
        hist = self.store.history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["id"], first["id"])
        self.assertEqual(hist[0]["text"], "第一版摘要")

    def test_ac_l1_11_expand_returns_originals(self):
        a = self._src("角色说了眼睛是琥珀色")
        b = self._src("角色要求以后先说范围")
        entry = self.store.upsert("2026-11-10", "晚", "两件事", [a, b])
        recs = self.store.expand(entry["id"])
        self.assertEqual([r["id"] for r in recs], [a, b], "按 derived_from 顺序回原文")
        self.assertIn("琥珀色", recs[0]["content"])
        with self.assertRaises(ValueError):
            self.store.expand("l1_不存在")

    def test_max_three_per_day(self):
        srcs = [self._src("s%d" % i) for i in range(4)]
        self.store.upsert("2026-11-10", "早", "一", [srcs[0]])
        self.store.upsert("2026-11-10", "午", "二", [srcs[1]])
        self.store.upsert("2026-11-10", "晚", "三", [srcs[2]])
        self.store.upsert("2026-11-10", "深夜", "四", [srcs[3]])
        self.assertEqual(len([i for i in self.store.all() if i["date"] == "2026-11-10"]), 3)

    def test_window_excludes_old(self):
        today = datetime.date(2026, 11, 10)
        src = self._src()
        self.store.upsert("2026-10-01", "", "很久以前", [src])
        src2 = self._src()
        self.store.upsert("2026-11-09", "", "昨天", [src2])
        kept = self.store.select_for_injection(3600, days=14, today=today)
        self.assertEqual([i["text"] for i in kept], ["昨天"])


# ============ CoreSlot ============

class TestCoreSlot(Base):
    def setUp(self):
        super().setUp()
        self.slot = CoreSlot(os.path.join(self.tmp, "slots"), "persona.preface",
                             capacity_chars=200)

    def test_ac_l3_1_over_capacity_rejected(self):
        with self.assertRaises(CoreSlotError) as ctx:
            self.slot.write("字" * 201, actor="agent", reason="初次")
        self.assertIn("上限 200", str(ctx.exception))
        self.assertEqual(self.slot.read()["version"], 0, "拒绝后不得产生版本")

    def test_ac_l3_2_prefix_append_rejected(self):
        self.slot.write("我是 {{AGENT_NAME}}。", actor="agent", reason="v1")
        with self.assertRaises(CoreSlotError) as ctx:
            self.slot.write("我是 {{AGENT_NAME}}。我说话很短。", actor="agent", reason="追加")
        self.assertIn("碎片追加", str(ctx.exception))

    def test_ac_l3_3_same_content_rejected(self):
        self.slot.write("正文", actor="agent", reason="v1")
        with self.assertRaises(CoreSlotError) as ctx:
            self.slot.write("正文", actor="agent", reason="再来一次")
        self.assertIn("无变化", str(ctx.exception))

    def test_ac_l3_4_rewrite_archives_old(self):
        self.slot.write("第一版", actor="agent", reason="v1")
        r = self.slot.write("第二版（整篇重写）", actor="agent", reason="v2")
        self.assertEqual(r["version"], 2)
        self.assertIsNotNone(r["archived"])
        archived = os.path.join(self.slot.dir, r["archived"])
        self.assertTrue(os.path.exists(archived))
        with open(archived, encoding="utf-8") as f:
            self.assertEqual(f.read(), "第一版")

    def test_ac_l3_5_read_is_full(self):
        body = "段落一。\n段落二。\n段落三。"
        self.slot.write(body, actor="agent", reason="v1")
        self.assertEqual(self.slot.read()["content"], body)

    def test_ac_l3_6_meta_consistent_with_content(self):
        self.slot.write("一致性检查", actor="agent", reason="v1")
        cur = self.slot.read()
        import hashlib
        expect = hashlib.sha256(cur["content"].encode("utf-8")).hexdigest()
        self.assertEqual(cur["sha256"], expect)
        self.assertEqual(cur["version"], 1)

    def test_ac_l3_7_history_without_reading_body(self):
        self.slot.write("a", actor="agent", reason="v1")
        self.slot.write("b", actor="agent", reason="v2")
        hist = self.slot.history(5)
        self.assertGreaterEqual(len(hist), 2)
        self.assertEqual(hist[0]["version"], 2)
        self.assertIn("length", hist[0])

    def test_version_conflict(self):
        self.slot.write("v1", actor="agent", reason="v1")
        with self.assertRaises(CoreSlotError):
            self.slot.write("v2", actor="agent", reason="旧版本", base_version=99)

    def test_capacity_items(self):
        """spec/03 §2：capacity 支持 {chars?, items?}。items=非空行数。"""
        slot = CoreSlot(os.path.join(self.tmp, "slots2"), "task.goals",
                        capacity={"items": 3})
        with self.assertRaises(CoreSlotError):
            slot.write("一\n二\n三\n四", actor="agent")
        slot.write("一\n二\n三", actor="agent")
        self.assertEqual(slot.read()["capacity"], {"items": 3})

    def test_ac_l3_7b_history_without_body_file(self):
        """spec/03 §6：history 不读正文——current.txt 删了历史仍完整。"""
        self.slot.write("a", actor="agent", reason="v1")
        self.slot.write("b", actor="agent", reason="v2")
        os.remove(self.slot.current_path)
        hist = self.slot.history(10)
        self.assertEqual([h["version"] for h in hist], [2, 1])
        self.assertEqual(hist[0]["actor"], "agent")
        self.assertEqual(hist[0]["reason"], "v2")
        self.assertEqual(hist[1]["reason"], "v1")
        self.assertIn("archive", hist[1]["archived"])

    def test_ac_l3_6b_meta_written_last(self):
        """spec/03 §4：写序必须是 归档 → current → meta（meta 最后，防 meta 领先正文）。"""
        from unittest import mock
        order = []
        orig = CoreSlot._atomic_write

        def spy(self_, path, text):
            order.append(os.path.basename(path))
            return orig(self_, path, text)

        with mock.patch.object(CoreSlot, "_atomic_write", spy):
            self.slot.write("第一版", actor="agent", reason="v1")
        self.assertEqual(order, ["current.txt", "meta.json"])


# ============ salience ============

class TestSalience(Base):
    def test_ac_s_1_explicit_wins(self):
        self.assertEqual(compute_salience("message", explicit=1.0), 1.0)
        self.assertEqual(compute_salience("tool_result", ["教训"], explicit=1.0), 1.0)

    def test_ac_s_2_lesson_note(self):
        self.assertEqual(compute_salience("note", ["教训"]), 0.8)

    def test_ac_s_3_chat_default(self):
        self.assertEqual(compute_salience("message"), 0.2)

    def test_ac_s_4_and_5_reflow_gate(self):
        self.assertTrue(should_reflow(0.8))
        self.assertTrue(should_reflow(0.6))
        self.assertFalse(should_reflow(0.4))
        self.assertFalse(should_reflow(0.1))

    def test_ac_s_4_and_5_reflow_writes_persona_l0(self):
        """spec/04 §3：≥0.6 必须真实写入人格 L0（actor=原 actor，refs 带来源）；
        <0.4 禁止回流——人格 L0 不出新记录。"""
        task = self.log("task")
        persona = self.log("persona")
        hi = task.append("note", "任务侧的教训", tags=["教训"])   # 0.8
        lo = task.append("event", "过程性事件")                    # 0.1
        out = reflow_if_required(hi, persona)
        self.assertIsNotNone(out, "0.8 必须回流")
        self.assertEqual(out["actor"], hi["actor"])
        self.assertIn(hi["id"], out["refs"])
        self.assertEqual(persona.read_all()[0]["content"], "任务侧的教训")
        self.assertIsNone(reflow_if_required(lo, persona), "0.1 禁止回流")
        self.assertEqual(len(persona.read_all()), 1, "低 salience 不得写进人格 L0")

    def test_ac_s_6b_fill_floor_and_abundant(self):
        """spec/04 §4：0.4–0.8 按预算填充；<0.4 只在预算充裕时保留。"""
        log = self.log()
        store = SummaryStore(os.path.join(self.tmp, "l1b.jsonl"), log)
        hi = log.append("note", "hi", tags=["教训"])["id"]            # 0.8
        mid = log.append("message", "mid", salience=0.5)["id"]        # 0.5
        lo = log.append("message", "lo", salience=0.2)["id"]          # 0.2
        store.upsert("2026-11-01", "早", "认知" * 2, [hi])
        store.upsert("2026-11-02", "午", "中段" * 9, [mid])           # 18 字
        store.upsert("2026-11-03", "晚", "低段" * 9, [lo])            # 18 字
        tight = store.select_for_compaction(max_chars=38)             # 4+18=22，+18=40>38 丢低段
        texts = [i["text"] for i in tight]
        self.assertIn("认知认知", texts)
        self.assertIn("中段" * 9, texts)
        self.assertNotIn("低段" * 9, texts, "紧预算时 <0.4 丢弃")
        rich = store.select_for_compaction(max_chars=1000)
        self.assertIn("低段" * 9, [i["text"] for i in rich], "预算充裕时 <0.4 保留")

    def test_ac_s_6_compaction_keeps_cognitive(self):
        log = self.log()
        store = SummaryStore(os.path.join(self.tmp, "l1.jsonl"), log)
        hi = log.append("note", "一条教训", tags=["教训"])["id"]
        for i in range(3):
            lo = log.append("message", "闲聊%d" % i)["id"]
            store.upsert("2026-11-0%d" % (i + 1), "晚", "闲聊内容" * 10, [lo])
        store.upsert("2026-11-05", "晚", "重要教训", [hi])
        kept = store.select_for_compaction(max_chars=200)
        texts = [i["text"] for i in kept]
        self.assertIn("重要教训", texts)
        self.assertLessEqual(sum(len(t) for t in texts), 200 + 80)

    def test_ac_s_7_constants_are_documented(self):
        from core import salience
        for name in ("REFLOW_MUST", "REFLOW_MAY", "L1_KEEP_ALWAYS", "L1_FILL_FLOOR"):
            self.assertTrue(hasattr(salience, name))

    def test_ac_s_7_custom_weights_probe(self):
        """spec/04 §6：权重表可按实例配置覆盖，未覆盖档位保持缺省。"""
        self.assertEqual(compute_salience("message", weights={"chat": 0.5}), 0.5)
        self.assertEqual(compute_salience("note", weights={"chat": 0.5}), 0.6)
        self.assertEqual(compute_salience("message", explicit=1.0,
                                          weights={"chat": 0.5}), 1.0,
                         "主动标记不受权重表影响")
        log = EventLog(os.path.join(self.tmp, "w.jsonl"), "w",
                       salience_weights={"chat": 0.5})
        self.assertEqual(log.append("message", "x")["salience"], 0.5)
        # 认知标签作用域：判断/约定 只对 note 生效（spec/04 §2.1）
        self.assertEqual(compute_salience("message", ["判断"]), 0.2)
        self.assertEqual(compute_salience("tool_result", ["纠正"]), 0.8)


# ============ 集成：一条经历走完四级 ============

class TestIntegration(Base):
    def test_experience_walks_all_levels(self):
        log = self.log()
        # L0：原始经历
        raw = log.append("note", "角色发现自己把眼睛颜色说错了，要求以后先说范围。",
                         tags=["教训"])
        self.assertEqual(raw["salience"], 0.8)

        # L1：压缩成摘要，回指原文
        store = SummaryStore(os.path.join(self.tmp, "l1.jsonl"), log)
        entry = store.upsert("2026-11-10", "晚", "角色正视了一次说错颜色的教训，并定下先问范围。",
                             [raw["id"]])
        self.assertIn(raw["id"], entry["derived_from"])

        # L3：整篇重写人格锚，引用这条教训
        slot = CoreSlot(os.path.join(self.tmp, "slots"), "persona.preface",
                        capacity_chars=300)
        slot.write("我是 {{AGENT_NAME}}。说话短。", actor="agent", reason="初始")
        # 整篇重写（不是把新句子接在旧内容后面），教训被吸收进正文
        slot.write("我是 {{AGENT_NAME}}。不确定的事先问范围。说话短。",
                   actor="agent", reason="吸收教训")

        # 全程可追：L1 → L0，L3 有版本与归档
        self.assertIsNotNone(log.get(entry["derived_from"][0]))
        self.assertEqual(slot.read()["version"], 2)
        self.assertTrue(os.listdir(slot.archive_dir))
        self.assertIsNone(log.verify(), "全链无断点")

    def test_instances_are_isolated(self):
        persona = self.log("persona")
        task = self.log("task")
        persona.append("message", "人格侧对话")
        task.append("event", "任务侧事件")
        self.assertEqual(len(persona.read_all()), 1)
        self.assertEqual(len(task.read_all()), 1)
        self.assertEqual(persona.read_all()[0]["instance"], "persona")
        self.assertEqual(task.read_all()[0]["instance"], "task")


if __name__ == "__main__":
    unittest.main(verbosity=2)
