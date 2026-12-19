# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""五接点测试：对应 spec/05-ports.md 各节。

运行：python -m unittest discover -s tests -v   （工作目录为项目根）
"""
import shutil
import tempfile
import threading
import time
import unittest

from core import EventLog, SummaryStore, CoreSlot
from core.constraints import ConstraintLayer, ConstraintError
from core.ports import (PORTS_SCHEMA_VERSION, EventsPort, Metrics,
                        MetricsPort, Ports, StatePort)
from core.proposals import (STATUS_APPROVED, STATUS_EXECUTED, STATUS_PENDING,
                            STATUS_REJECTED, ProposalError, ProposalStore)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pc_ports_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def log(self, name="persona"):
        return EventLog(self.p(name + ".jsonl"), name)

    def p(self, name):
        import os
        return os.path.join(self.tmp, name)


class TestEventsPort(Base):
    def test_cursor_advances_past_filtered(self):
        log = self.log()
        log.append("message", "闲聊")
        log.append("note", "要记的事", actor="agent")
        log.append("message", "又一句")
        port = EventsPort(log)
        page = port.since(0, kinds=["note"], limit=2)
        self.assertEqual([e["content"] for e in page["events"]], ["要记的事"])
        self.assertEqual(page["cursor"], 2, "被滤掉的事件同样推进游标，不积压")
        self.assertEqual(page["total"], 3)
        page2 = port.since(page["cursor"])
        self.assertEqual([e["content"] for e in page2["events"]], ["又一句"])

    def test_schema_version_and_head(self):
        log = self.log()
        log.append("message", "一")
        page = EventsPort(log).since(0)
        self.assertEqual(page["schema_version"], PORTS_SCHEMA_VERSION)
        self.assertEqual(page["head"], log.read_all()[-1]["hash"])
        empty = EventsPort(self.log("fresh")).since(0)
        self.assertIsNone(empty["head"])

    def test_tags_and_actor_filters(self):
        log = self.log()
        log.append("message", "a", tags=["判断"])
        log.append("message", "b", actor="agent")
        log.append("message", "c", tags=["教训"])
        port = EventsPort(log)
        self.assertEqual(len(port.since(0, tags=["判断", "教训"])["events"]), 2)
        self.assertEqual(len(port.since(0, actor="agent")["events"]), 1)

    def test_subscription_fires_on_append(self):
        log = self.log()
        port = EventsPort(log)
        got = []
        done = threading.Event()

        def cb(events, cursor):
            got.extend(events)
            if len(got) >= 2:
                done.set()

        sub = port.subscribe(cb, poll_seconds=0.2)
        try:
            log.append("message", "第一")
            log.append("message", "第二")
            self.assertTrue(done.wait(timeout=5.0), "订阅未在超时内收到新事件")
        finally:
            sub.stop()

    def test_subscription_survives_bad_callback(self):
        log = self.log()
        metrics = Metrics()
        port = EventsPort(log, metrics)
        done = threading.Event()

        def bad(events, cursor):
            raise RuntimeError("回调炸了")

        def good(events, cursor):
            done.set()

        log.append("message", "先来一条：坏回调必须真被调用过")
        sub = port.subscribe(bad, poll_seconds=0.2)
        deadline = time.time() + 5
        while (metrics.snapshot().get("ports_subscription_error", 0) < 1
               and time.time() < deadline):
            time.sleep(0.05)
        sub.callback = good  # 回调抛出异常后替换为正常回调，订阅线程必须仍然存活
        try:
            log.append("message", "再来")
            self.assertTrue(done.wait(timeout=5.0), "异常回调杀死了订阅线程")
        finally:
            sub.stop()
        self.assertGreaterEqual(
            metrics.snapshot().get("ports_subscription_error", 0), 1,
            "回调异常必须计数 ports_subscription_error（spec/05 §1）")


class TestStatePort(Base):
    def test_view_counts_layers(self):
        log = self.log()
        rid = log.append("note", "一条", tags=["教训"])["id"]
        store = SummaryStore(self.p("l1.jsonl"), log)
        store.upsert("2026-11-10", "晚", "摘要", [rid])
        slot = CoreSlot(self.p("slots"), "persona.preface", capacity_chars=100)
        slot.write("锚正文", actor="agent", reason="v1")
        view = StatePort(log, summaries=store, slots={"persona.preface": slot}).view()
        self.assertEqual(view["schema_version"], PORTS_SCHEMA_VERSION)
        self.assertEqual(view["l0"]["total"], 1)
        self.assertEqual(view["l1"]["total"], 1)
        self.assertEqual(view["l3"]["persona.preface"]["version"], 1)
        self.assertEqual(view["l3"]["persona.preface"]["length"], len("锚正文"))

    def test_l1_window_is_projection_only(self):
        import datetime
        log = self.log()
        rid = log.append("message", "来源")["id"]
        store = SummaryStore(self.p("l1.jsonl"), log)
        store.upsert(datetime.date.today().isoformat(), "晚", "会被注入的摘要", [rid])
        port = StatePort(log, summaries=store)
        page = port.l1_window(max_chars=3600)
        self.assertEqual(page["schema_version"], PORTS_SCHEMA_VERSION)
        self.assertEqual(len(page["items"]), 1)
        self.assertEqual(len(store.all()), 1, "投影不得改变存储")

    def test_core_missing_returns_none(self):
        port = StatePort(self.log())
        self.assertIsNone(port.core("不存在"))

    def test_core_projection_has_schema_version(self):
        slot = CoreSlot(self.p("slots"), "persona.preface", capacity_chars=50)
        slot.write("正文", actor="agent", reason="v1")
        out = StatePort(self.log(),
                        slots={"persona.preface": slot}).core("persona.preface")
        self.assertEqual(out["schema_version"], PORTS_SCHEMA_VERSION)
        self.assertEqual(out["content"], "正文")


class TestProposalConstraint(Base):
    def setUp(self):
        super().setUp()
        self.store = ProposalStore(self.p("proposals.jsonl"))
        self.layer = ConstraintLayer(self.p("constraints.jsonl"), proposals=self.store)

    def test_proposal_lifecycle(self):
        self.store.submit("block_rename", {"old": "人物", "new": "识人"},
                          reason="合并两个近义块", actor="llm")
        pid = self.store.all()[0]["id"]
        self.assertEqual(self.store.get(pid)["status"], STATUS_PENDING)
        self.assertEqual(len(self.store.pending()), 1)

        self.layer.decide(pid, True, actor="developer", reason="行")
        st = self.store.get(pid)
        self.assertEqual(st["status"], STATUS_APPROVED)
        self.assertEqual(st["decided_by"], "developer")

        self.store.mark_executed(pid, {"from": "人物", "to": "识人"})
        self.assertEqual(self.store.get(pid)["status"], STATUS_EXECUTED)
        self.assertEqual(self.store.pending(), [])

    def test_invalid_proposal_still_accounted(self):
        self.store.submit("block_rename", {"old": "人物"}, reason="缺 new")
        self.store.mark_rejected(self.store.all()[0]["id"], "new 缺失")
        st = self.store.all()[0]
        self.assertEqual(st["status"], STATUS_REJECTED)
        self.assertEqual(st["decision_reason"], "new 缺失")

    def test_decide_twice_rejected_by_state_machine(self):
        self.store.submit("block_merge", {"src": "a", "dst": "b"})
        pid = self.store.all()[0]["id"]
        self.layer.decide(pid, True, actor="developer")
        with self.assertRaises(ProposalError):
            self.layer.decide(pid, False, actor="developer")

    def test_closed_world_proposal_id(self):
        with self.assertRaises(ProposalError):
            self.store.apply_decision("prop_不存在", True, by="developer")
        with self.assertRaises(ProposalError):
            self.store.get("prop_不存在"), "get 查无此 id 必须响亮报错（spec/05 §3）"
        self.assertIsNone(self.store.find("prop_不存在"),
                          "可选查找用 find()，返回 None 不报错")

    def test_execute_requires_approval(self):
        self.store.submit("block_rename", {"old": "a", "new": "b"})
        pid = self.store.all()[0]["id"]
        with self.assertRaises(ProposalError):
            self.store.mark_executed(pid, {})

    def test_constraint_ledger_hash_chain(self):
        self.layer.pin("人物", actor="developer", reason="永久保留")
        self.layer.slider("L3_BUDGET", 9000, actor="developer", old_value=8000)
        self.assertIsNone(self.layer.verify(), "约束账哈希链完整")
        kinds = [r["kind"] for r in self.layer.entries()]
        self.assertEqual(kinds, ["pin", "slider"])
        self.assertEqual(self.layer.policy_snapshot()["L3_BUDGET"]["value"], 9000)

    def test_slider_rejects_non_numeric(self):
        with self.assertRaises(ConstraintError):
            self.layer.slider("预算", "很多", actor="developer")

    def test_decide_without_store_loud(self):
        bare = ConstraintLayer(self.p("bare.jsonl"))
        with self.assertRaises(ConstraintError):
            bare.decide("prop_x", True, actor="developer")

    def test_tamper_detected(self):
        self.layer.pin("人物", actor="developer")
        path = self.layer.eventlog.path
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        lines[0] = lines[0].replace("人物", "别人")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.writelines(lines)
        self.assertIsNotNone(self.layer.verify())


class TestMetricsPort(Base):
    def test_counters_and_integrity(self):
        log = self.log()
        log.append("message", "一")
        metrics = Metrics()
        metrics.incr("cache_hit", 3)
        port = MetricsPort(metrics, logs={"l0": log})
        snap = port.snapshot()
        self.assertEqual(snap["schema_version"], PORTS_SCHEMA_VERSION)
        self.assertEqual(snap["counters"]["cache_hit"], 3)
        self.assertTrue(snap["integrity"]["l0"]["ok"])

    def test_integrity_catches_tamper(self):
        log = self.log()
        log.append("message", "一")
        port = MetricsPort(Metrics(), logs={"l0": log})
        with open(log.path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        lines[0] = lines[0].replace("一", "二")
        with open(log.path, "w", encoding="utf-8", newline="\n") as f:
            f.writelines(lines)
        snap = port.snapshot()
        self.assertFalse(snap["integrity"]["l0"]["ok"])
        self.assertIsNotNone(snap["integrity"]["l0"]["broken_at"])


class TestPortsFacade(Base):
    def test_assembly_and_versions(self):
        log = self.log()
        store = ProposalStore(self.p("proposals.jsonl"))
        layer = ConstraintLayer(self.p("constraints.jsonl"), proposals=store)
        ports = Ports(log, proposals=store, constraints=layer)
        versions = ports.schema_versions()
        self.assertEqual(versions["schema_version"], PORTS_SCHEMA_VERSION)
        self.assertEqual(set(versions["ports"].values()), {PORTS_SCHEMA_VERSION})
        ports.metrics.incr("boot")
        snap = ports.metrics_port.snapshot()
        self.assertEqual(snap["counters"]["boot"], 1)
        self.assertIn("constraints", snap["integrity"])

    def test_constraint_port_delegates(self):
        ports = Ports(self.log(),
                      constraints=ConstraintLayer(self.p("c.jsonl")))
        rec = ports.constraints.pin("识人", actor="developer", reason="测")
        self.assertEqual(rec["kind"], "pin")
        snap = ports.constraints.policy_snapshot()
        self.assertEqual(snap["schema_version"], PORTS_SCHEMA_VERSION)
        self.assertEqual(snap["policies"], {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
